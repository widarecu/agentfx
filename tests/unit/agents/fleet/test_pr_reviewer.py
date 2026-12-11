"""Independent PR reviewer: use real persisted state with fake external APIs."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import anthropic
import httpx2
import pytest
import requests
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from agentfx.agents.fleet import llm, pr_reviewer as reviewer
from agentfx.agents.fleet.llm import structured_call
from agentfx.api.models import AgentWorkspaceRun, PRReviewRun
from agentfx.integrations import pipeline_paths, pipeline_review

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
HEAD = "1" * 40
NEW = "2" * 40
BASE = "3" * 40
BOT = "agentfx-reviewer[bot]"
CI_PATH = ".github/workflows/ci.yml"
DIFF = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+test change"


class FakeGitHub:
    def __init__(self):
        self.pulls = {}
        self.paths = {}
        self.pr_reviews = {}
        self.statuses = []
        self.posts = []
        self.rules = []
        # path -> {sha: text}; a path absent at a sha reads as missing there.
        self.rule_texts = {}
        self.diff = Mock(return_value=DIFF)
        self.changes_since = Mock(return_value={})

    def add(self, number=7, **changes):
        self.pulls[number] = {
            "number": number,
            "state": "open",
            "draft": False,
            "title": f"AFX-{number}: CI",
            "base": {"ref": "main", "sha": BASE},
            "head": {
                "ref": f"agent/AFX-{number}-change",
                "sha": HEAD,
                "repo": {"full_name": f"{reviewer.OWNER}/{reviewer.REPO}"},
            },
            "user": {"login": "author[bot]", "type": "Bot"},
            "changed_files": 1,
            **changes,
        }
        self.paths[number] = [{"filename": ".github/workflows/ci.yml"}]
        self.pr_reviews[number] = []

    def open_pulls(self):
        return iter(self.pulls.values())

    def pull(self, number):
        return self.pulls[number]

    def files(self, number):
        return self.paths[number]

    def reviews(self, number):
        return self.pr_reviews[number]

    def rule(self, path, sha):
        self.rules.append((path, sha))
        if path in self.rule_texts:
            text = self.rule_texts[path].get(sha)
            if text is None:
                raise reviewer.GitHubNotFound("missing")
            return text
        return f"rules for {sha}"

    def rule_names(self, directory, sha):
        assert directory == reviewer.RULES_DIR
        return [path for path, texts in self.rule_texts.items() if sha in texts]

    def status(self, sha, state, message):
        self.statuses.append((sha, state, message))

    def post_review(self, number, sha, event, body):
        self.posts.append((number, sha, event, body))
        self.pr_reviews[number].append(
            {
                "id": len(self.posts),
                "commit_id": sha,
                "state": {
                    "APPROVE": "APPROVED",
                    "REQUEST_CHANGES": "CHANGES_REQUESTED",
                    "COMMENT": "COMMENTED",
                }[event],
                "user": {"login": BOT, "type": "Bot"},
                "body": body,
            }
        )

    def update_review(self, number, review_id, body):
        for review in self.pr_reviews[number]:
            if review.get("id") == review_id:
                review["body"] = body
                return
        raise AssertionError("No such review")


def _result(output=None, *, cost=0.2, reason=None):
    return llm.LLMCallResult(output, "", "claude-haiku-4-5", 100, 200, 0, cost, reason)


def _review(
    *,
    verdict="approve",
    summary="Looks good.",
    findings=(),
    dispositions=(),
    reviewed_files=(CI_PATH,),
    done_when=(),
    wilson_brief=None,
):
    return reviewer.Review(
        verdict=verdict,
        summary=summary,
        findings=list(findings),
        dispositions=list(dispositions),
        reviewed_files=list(reviewed_files),
        done_when=list(done_when),
        wilson_brief=wilson_brief,
    )


def _finding(
    *,
    severity="medium",
    problem="Missing check",
    file="ci.yml",
    line=10,
    fix="Require check",
    verification="verified",
    fix_file=None,
):
    return reviewer.Finding(
        file=file,
        line=line,
        severity=severity,
        problem=problem,
        fix=fix,
        verification=verification,
        fix_file=fix_file,
    )


@pytest.fixture
def sweep(monkeypatch):
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_ENABLED", True)
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MODEL", "claude-haiku-4-5")
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_GITHUB_LOGIN", BOT)
    gh = FakeGitHub()
    gh.add()
    monkeypatch.setattr(reviewer, "GitHub", Mock(return_value=gh))
    mint = Mock(return_value=reviewer.github_app.MintResult(token="fake"))
    monkeypatch.setattr(reviewer.github_app, "mint_installation_token", mint)
    call = Mock(return_value=_result(_review()))
    monkeypatch.setattr(llm, "structured_call", call)
    comment = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "post_ticket_comment", comment)
    monkeypatch.setattr(
        reviewer,
        "get_ticket_summary",
        Mock(
            return_value={
                "id": "AFX-7",
                "title": "CI hardening",
                "state": "In Review",
                "labels": ["Normal"],
                "description": "Keep CI gate intact.",
            }
        ),
    )
    engine = create_engine("sqlite://")
    AgentWorkspaceRun.__table__.create(engine)
    PRReviewRun.__table__.create(engine)
    with Session(engine) as db:
        yield db, gh, mint, call, comment
    engine.dispose()


def _rows(db):
    return db.scalars(select(PRReviewRun).order_by(PRReviewRun.pr_number)).all()


def _visible_posts(gh):
    return [
        (number, sha, event, reviewer._visible_review(body))
        for number, sha, event, body in gh.posts
    ]


def _disposition(*, assessment=None, **kwargs):
    return reviewer.Disposition(assessment=assessment, **kwargs)


def _opus_stream(request, *, thinking_tokens=12_000, partial_json=False):
    body = json.loads(request.content)
    assert body["model"] == "claude-opus-5"
    assert body["output_config"]["format"]["type"] == "json_schema"
    max_tokens = body["max_tokens"]
    review_tokens = 100
    complete = max_tokens >= thinking_tokens + review_tokens
    events = [
        (
            "message_start",
            {
                "message": {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [],
                    "usage": {"input_tokens": 100, "output_tokens": 0},
                }
            },
        ),
        (
            "content_block_start",
            {
                "index": 0,
                "content_block": {
                    "type": "thinking",
                    "thinking": "",
                    "signature": "",
                },
            },
        ),
        ("content_block_stop", {"index": 0}),
    ]
    if complete or partial_json:
        events += [
            (
                "content_block_start",
                {"index": 1, "content_block": {"type": "text", "text": ""}},
            ),
            (
                "content_block_delta",
                {
                    "index": 1,
                    "delta": {
                        "type": "text_delta",
                        "text": (
                            '{"verdict": "approve", "summary": "Looks'
                            if not complete
                            else json.dumps(
                                {
                                    "verdict": "approve",
                                    "summary": "Looks good.",
                                    "findings": [],
                                    "dispositions": [],
                                    "reviewed_files": [CI_PATH],
                                    "done_when": [],
                                    "wilson_brief": None,
                                }
                            )
                        ),
                    },
                },
            ),
            ("content_block_stop", {"index": 1}),
        ]
    events += [
        (
            "message_delta",
            {
                "delta": {
                    "stop_reason": "end_turn" if complete else "max_tokens",
                    "stop_sequence": None,
                },
                "usage": {
                    "output_tokens": thinking_tokens + review_tokens
                    if complete
                    else max_tokens
                },
            },
        ),
        ("message_stop", {}),
    ]
    return httpx2.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        text="".join(
            f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n"
            for event, data in events
        ),
    )


def test_opus_reviewer_has_budget_for_thinking_and_structured_review(
    sweep, monkeypatch, caplog
):
    db, gh, _, _, _ = sweep
    gh.diff.return_value = (
        DIFF
        + "\n"
        + "".join(
            f"+# Add a medium PR's worth of workflow changes: {i:03}\n"
            for i in range(800)
        )
    )
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MODEL", "claude-opus-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    http_client = httpx2.Client(transport=httpx2.MockTransport(_opus_stream))
    with anthropic.Anthropic(api_key="fake-key", http_client=http_client) as client:
        monkeypatch.setattr(llm.anthropic, "Anthropic", Mock(return_value=client))
        monkeypatch.setattr(llm, "structured_call", structured_call)
        reviewer.poll_pipeline_reviews(db, now=NOW)

    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    (row,) = _rows(db)
    assert (row.status, row.attempts) == ("approved", 1)
    assert "could not extract Review" not in caplog.text


@pytest.mark.parametrize("partial_json", [False, True])
def test_opus_reviewer_stops_and_charges_for_cut_off_review(
    sweep, monkeypatch, caplog, partial_json
):
    db, gh, _, _, comment = sweep
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MODEL", "claude-opus-5")
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 1.10)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    handler = Mock(
        side_effect=lambda request: _opus_stream(
            request, thinking_tokens=40_000, partial_json=partial_json
        )
    )
    with anthropic.Anthropic(
        api_key="fake-key",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    ) as client:
        monkeypatch.setattr(llm.anthropic, "Anthropic", Mock(return_value=client))
        monkeypatch.setattr(llm, "structured_call", structured_call)
        reviewer.poll_pipeline_reviews(db, now=NOW)
        reviewer.poll_pipeline_reviews(db, now=NOW)
        handler.assert_called_once()
        (row,) = _rows(db)
        assert (row.status, row.attempts, row.daily_attempts) == ("error", 1, 1)
        assert (
            row.cost_usd
            == row.daily_cost_usd
            == pytest.approx((100 * 5 + 32_768 * 25) / 1_000_000)
        )
        [(number, sha, event, body)] = gh.posts
        assert (number, sha, event) == (7, HEAD, "COMMENT")
        assert "gave up" in body
        assert "32,768-token limit" in body
        comment.assert_called_once_with("AFX-7", body)
        blocks = "['thinking', 'text']" if partial_json else "['thinking']"
        assert (
            f"stop_reason=max_tokens output_tokens=32768 block_types={blocks}"
            in caplog.text
        )

        gh.add(8)
        reviewer.poll_pipeline_reviews(db, now=NOW)
        handler.assert_called_once()
        assert _rows(db)[1].status == "paused"
        assert "insufficient remaining review budget" in gh.posts[-1][3]


def test_approval_is_pinned_and_idempotent(sweep):
    db, gh, mint, call, comment = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    assert not gh.statuses
    assert set(gh.rules) == {
        (p, sha) for sha in (BASE, HEAD) for p in reviewer.RULES
    } | {(reviewer.CODEOWNERS_PATH, BASE)}
    call.assert_called_once()
    assert "untrusted" in call.call_args.kwargs["system"]
    assert DIFF.splitlines()[0] in call.call_args.kwargs["user"]
    assert mint.call_args.kwargs["permissions"] == {
        "pull_requests": "write",
        "contents": "read",
        "metadata": "read",
    }
    comment.assert_not_called()
    (row,) = _rows(db)
    assert (row.status, row.cost_usd, row.attempts) == ("approved", 0.2, 1)


def test_preexisting_verdict_draft_and_self_prs_skip_model(sweep):
    db, gh, _, call, _ = sweep
    gh.post_review(7, HEAD, "APPROVE", "before restart")
    gh.add(8, draft=True)
    gh.add(9, user={"login": BOT.upper()})
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert len(gh.posts) == 1
    assert [r.pr_number for r in _rows(db)] == [7]


def test_changes_request_reaches_ticket_and_author_session_once(sweep, monkeypatch):
    db, gh, _, call, comment = sweep
    pe = AgentWorkspaceRun(
        pr_number=7,
        adapter="managed_agents",
        provider_run_id="originating-session",
        pe_proposal_decision_key="AFX-7",
    )
    db.add(pe)
    db.commit()
    resume = Mock(return_value=(True, ""))
    monkeypatch.setattr(reviewer, "resume_managed_session", resume)
    call.return_value = _result(
        _review(
            verdict="request_changes",
            summary="Gate is weakened.",
            findings=[
                _finding(
                    file="ci.yml",
                    line=10,
                    severity="high",
                    problem="Missing check",
                    fix="Require check",
                )
            ],
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[0][:3] == (7, HEAD, "REQUEST_CHANGES")
    assert "Require check" in gh.posts[0][3]
    comment.assert_called_once()
    assert comment.call_args.args[0] == "AFX-7"
    assert "Missing check" in comment.call_args.args[1]
    resume.assert_called_once()
    assert resume.call_args.kwargs["row"].provider_run_id == "originating-session"


def _request_changes(call):
    call.return_value = _result(
        _review(
            verdict="request_changes", summary="Fix the gate.", findings=[_finding()]
        )
    )


@pytest.mark.parametrize("recover", [True, False])
def test_feedback_retries_branch_session_without_reposting(sweep, monkeypatch, recover):
    db, gh, _, call, comment = sweep
    head = gh.pulls[7]["head"]
    head["repo"] = {"full_name": "widarecu/agentfx"}
    db.add(
        AgentWorkspaceRun(
            agent_branch=head["ref"],
            adapter="managed_agents",
            provider_run_id="branch-session",
            pe_proposal_decision_key="AFX-7",
        )
    )
    db.commit()
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_ATTEMPTS", 2)
    resume = Mock(
        side_effect=[
            (False, "timed out"),
            (recover, "resumed" if recover else "timeout"),
        ]
    )
    monkeypatch.setattr(reviewer, "resume_managed_session", resume)
    _request_changes(call)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    row = _rows(db)[0]
    assert row.feedback_linear_sent and not row.feedback_notified
    for _ in range(3):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert len(gh.posts) == 1
    assert row.feedback_attempts == resume.call_count == 2
    assert row.feedback_notified is recover
    assert resume.call_args.kwargs["row"].provider_run_id == "branch-session"
    comment.assert_called_once()
    call.assert_called_once()


@pytest.mark.parametrize("unavailable", ["archived", "gone", "no_pe_run"])
def test_feedback_ends_when_there_is_no_resumable_session(
    sweep, monkeypatch, unavailable
):
    db, gh, _, call, comment = sweep
    client = Mock()
    if unavailable != "no_pe_run":
        db.add(
            AgentWorkspaceRun(
                pr_number=7,
                adapter="managed_agents",
                provider_run_id="old-session",
                pe_proposal_decision_key="AFX-7",
            )
        )
        db.commit()
    if unavailable == "gone":

        class SessionNotFound(Exception):
            status_code = 404

        client.beta.sessions.retrieve.side_effect = SessionNotFound()
    else:
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            archived_at=NOW, status="idle"
        )
    resume = reviewer.resume_managed_session
    monkeypatch.setattr(
        reviewer,
        "resume_managed_session",
        lambda *a, **kw: resume(*a, **kw, client=client),
    )
    _request_changes(call)
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[0][2] == "REQUEST_CHANGES"
    assert len(gh.posts) == 1
    assert _rows(db)[0].feedback_notified
    assert _rows(db)[0].feedback_attempts == 1
    assert client.beta.sessions.retrieve.call_count == (unavailable != "no_pe_run")
    client.beta.sessions.events.send.assert_not_called()
    comment.assert_called_once()


def test_feedback_retries_linear_without_resuming_twice(sweep, monkeypatch):
    db, _, _, call, comment = sweep
    db.add(
        AgentWorkspaceRun(
            pr_number=7,
            adapter="managed_agents",
            provider_run_id="active-session",
            pe_proposal_decision_key="AFX-7",
        )
    )
    db.commit()
    resume = Mock(return_value=(True, "resumed"))
    monkeypatch.setattr(reviewer, "resume_managed_session", resume)
    comment.side_effect = [False, True]
    _request_changes(call)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert not _rows(db)[0].feedback_notified
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _rows(db)[0].feedback_notified
    assert comment.call_count == 2
    resume.assert_called_once()


def test_pause_notice_does_not_suppress_findings_after_recovery(sweep, monkeypatch):
    db, gh, _, call, comment = sweep
    db.add(
        AgentWorkspaceRun(
            pr_number=7,
            adapter="managed_agents",
            provider_run_id="active-session",
            pe_proposal_decision_key="AFX-7",
        )
    )
    db.commit()
    resume = Mock(return_value=(True, "resumed"))
    monkeypatch.setattr(reviewer, "resume_managed_session", resume)
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 0)
    reviewer.poll_pipeline_reviews(db, now=NOW)

    (row,) = _rows(db)
    assert row.pause_notified and not row.feedback_notified
    assert "review budget is 0" in comment.call_args.args[1]
    assert "review budget is 0" in gh.posts[-1][3]
    resume.assert_not_called()

    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 2)
    _request_changes(call)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert row.pause_notified and row.feedback_notified
    assert _visible_posts(gh)[1:] == [
        (
            7,
            HEAD,
            "REQUEST_CHANGES",
            "Fix the gate.\n\n- [medium] `ci.yml:10`: Missing check Suggested fix: Require check",
        )
    ]
    assert comment.call_count == 2
    assert "Fix the gate." in comment.call_args.args[1]
    resume.assert_called_once()
    assert "Fix the gate." in resume.call_args.kwargs["message"]


def test_billing_pause_survives_sweep_and_marks_new_heads(sweep):
    db, gh, _, call, comment = sweep
    gh.add(8)
    call.return_value = _result(reason="billing_error", cost=0)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.add(9)
    reviewer.poll_pipeline_reviews(db, now=NOW + timedelta(hours=1))
    assert all(row.status == "paused" and row.attempts == 0 for row in _rows(db))
    assert "2026-11-30 00:00 UTC" in comment.call_args.args[1]
    call.assert_called_once()
    comment.assert_called_once()
    assert "Wilson can approve" in comment.call_args.args[1]
    assert [(number, event) for number, _, event, _ in gh.posts] == [
        (7, "COMMENT"),
        (8, "COMMENT"),
        (9, "COMMENT"),
    ]
    assert all(body.startswith(reviewer.PAUSE_PREFIX) for *_, body in gh.posts)
    call.return_value = _result(_review(summary="Okay"))
    reviewer.poll_pipeline_reviews(db, now=NOW + timedelta(days=1))
    assert [event for _, _, event, _ in gh.posts[3:]] == ["APPROVE"] * 3


@pytest.mark.parametrize(
    "limit", ["AGENT_REVIEWER_MAX_REVIEWS_PER_DAY", "AGENT_REVIEWER_MAX_USD_PER_DAY"]
)
def test_daily_caps_pause_before_next_model_call(sweep, monkeypatch, limit):
    db, gh, _, call, comment = sweep
    gh.add(8)
    monkeypatch.setattr(
        reviewer.settings, limit, 1 if limit.endswith("REVIEWS_PER_DAY") else 0.2
    )
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(return_value=0.1))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.add(9)
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [r.status for r in _rows(db)] == ["approved", "paused", "paused"]
    assert _rows(db)[1].pause_day == NOW.date()
    call.assert_called_once()
    comment.assert_called_once()
    assert "daily cap" in comment.call_args.args[1]
    cap = "review count limit" if limit.endswith("REVIEWS_PER_DAY") else "review budget"
    assert [(number, event) for number, _, event, _ in gh.posts] == [
        (7, "APPROVE"),
        (8, "COMMENT"),
        (9, "COMMENT"),
    ]
    for _, _, _, body in gh.posts[1:]:
        assert cap in body
        assert "2026-11-30 00:00 UTC" in body
        assert "Wilson can approve" in body


@pytest.mark.parametrize(
    ("reason", "budget", "count", "raised_budget", "raised_count"),
    [
        (reviewer.DAILY_BUDGET, 0.2, 3, 0.4, 3),
        (reviewer.DAILY_REVIEW_CAP, 1.0, 1, 1.0, 2),
        (reviewer.DAILY_BUDGET, 0.2, 1, 0.4, 2),
    ],
)
def test_daily_cap_recovers_only_with_room_for_review(
    sweep, monkeypatch, reason, budget, count, raised_budget, raised_count
):
    db, gh, _, call, comment = sweep
    gh.add(8)
    usd_setting = "AGENT_REVIEWER_MAX_USD_PER_DAY"
    count_setting = "AGENT_REVIEWER_MAX_REVIEWS_PER_DAY"
    monkeypatch.setattr(reviewer.settings, usd_setting, budget)
    monkeypatch.setattr(reviewer.settings, count_setting, count)
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(return_value=0.1))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    _, paused = _rows(db)
    assert paused.last_error == reason
    assert paused.pause_notified

    # Positive remaining spend is not enough; an unchanged count cap also holds.
    if raised_budget > budget:
        monkeypatch.setattr(reviewer.settings, usd_setting, 0.25)
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert paused.pause_day == NOW.date()
    assert paused.pause_notified
    assert [post[2] for post in gh.posts] == ["APPROVE", "COMMENT"]
    call.assert_called_once()
    comment.assert_called_once()

    monkeypatch.setattr(reviewer.settings, usd_setting, raised_budget)
    monkeypatch.setattr(reviewer.settings, count_setting, raised_count)
    gh.add(9)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert paused.status == "approved"
    assert paused.pause_day is None
    assert paused.pause_notified
    assert [post[2] for post in gh.posts] == [
        "APPROVE",
        "COMMENT",
        "APPROVE",
        "COMMENT",
    ]
    assert [review["state"] for review in gh.pr_reviews[8]] == ["COMMENTED", "APPROVED"]
    assert "paused" not in gh.pr_reviews[8][0]["body"]
    assert call.call_count == 2
    assert _rows(db)[2].pause_day == NOW.date()
    assert comment.call_count == 2
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert len(gh.posts) == 4
    assert call.call_count == comment.call_count == 2


def test_daily_budget_recheck_finds_a_review_that_fits(sweep, monkeypatch):
    db, gh, _, call, comment = sweep
    gh.add(8)
    gh.add(9)
    budget_setting = "AGENT_REVIEWER_MAX_USD_PER_DAY"
    monkeypatch.setattr(reviewer.settings, budget_setting, 0.2)
    estimate = Mock(side_effect=[0.1, 0.3, 0.1])
    monkeypatch.setattr(llm, "estimate_max_call_cost", estimate)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [row.status for row in _rows(db)] == ["approved", "paused", "paused"]

    monkeypatch.setattr(reviewer.settings, budget_setting, 0.35)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [row.status for row in _rows(db)] == ["approved", "paused", "approved"]
    assert [row.pause_day for row in _rows(db)] == [None, None, None]
    assert [(number, event) for number, _, event, _ in gh.posts] == [
        (7, "APPROVE"),
        (8, "COMMENT"),
        (9, "COMMENT"),
        (9, "APPROVE"),
    ]
    assert call.call_count == 2
    comment.assert_called_once()


@pytest.mark.parametrize(
    ("new_estimate", "new_status"),
    [(0.3, "paused"), (0.4, "skipped_too_large")],
)
def test_daily_budget_recheck_continues_past_new_unaffordable_pr(
    sweep, monkeypatch, new_estimate, new_status
):
    db, gh, _, call, comment = sweep
    gh.add(8)
    budget_setting = "AGENT_REVIEWER_MAX_USD_PER_DAY"
    monkeypatch.setattr(reviewer.settings, budget_setting, 0.2)
    monkeypatch.setattr(
        llm, "estimate_max_call_cost", Mock(side_effect=[0.1, new_estimate, 0.1])
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    _, paused = _rows(db)
    assert paused.pause_day == NOW.date()

    gh.add(9)
    monkeypatch.setattr(gh, "open_pulls", lambda: iter([gh.pulls[9], gh.pulls[8]]))
    monkeypatch.setattr(reviewer.settings, budget_setting, 0.35)
    reviewer.poll_pipeline_reviews(db, now=NOW)

    _, resumed, new = _rows(db)
    assert resumed.status == "approved"
    assert resumed.pause_day is new.pause_day is None
    assert new.status == new_status
    _, _, new_event, new_body = gh.posts[2]
    assert gh.posts[2][0] == 9
    assert new_event == "COMMENT"
    if new_status == "skipped_too_large":
        assert new_body == reviewer.COST_NOTICE
    else:
        assert reviewer.DAILY_BUDGET in new_body
    assert gh.posts[3][:3] == (8, HEAD, "APPROVE")
    assert call.call_count == 2
    comment.assert_called_once()


def test_skipping_daily_pause_origin_does_not_leave_a_stale_pause(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    gh.add(8)
    count_setting = "AGENT_REVIEWER_MAX_REVIEWS_PER_DAY"
    monkeypatch.setattr(reviewer.settings, count_setting, 1)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    _, paused = _rows(db)
    assert paused.pause_day == NOW.date()

    monkeypatch.setattr(reviewer.settings, count_setting, 3)
    gh.diff.side_effect = [reviewer.ReviewTooLarge, DIFF]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert paused.status == "skipped_too_large"
    assert paused.pause_day is None

    gh.add(9)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _rows(db)[2].status == "approved"
    assert call.call_count == 2


@pytest.mark.parametrize("diff_too_large", [False, True])
def test_daily_pause_origin_moving_during_recheck_does_not_pause_queue(
    sweep, monkeypatch, diff_too_large
):
    db, gh, _, call, comment = sweep
    gh.add(8)
    count_setting = "AGENT_REVIEWER_MAX_REVIEWS_PER_DAY"
    monkeypatch.setattr(reviewer.settings, count_setting, 1)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    _, paused = _rows(db)
    assert paused.pause_day == NOW.date()
    assert paused.last_error == reviewer.DAILY_REVIEW_CAP

    def move_head(number, _limit):
        gh.pulls[number] = {
            **gh.pulls[number],
            "head": {**gh.pulls[number]["head"], "sha": NEW},
        }
        if diff_too_large:
            raise reviewer.ReviewTooLarge
        return DIFF

    monkeypatch.setattr(reviewer.settings, count_setting, 3)
    gh.diff.side_effect = move_head
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert paused.status == "pending"
    assert paused.last_error == "PR changed during review"

    gh.diff.side_effect = None
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][:3] == (8, NEW, "APPROVE")
    assert paused.pause_day is None
    assert paused.pause_notified
    assert call.call_count == 2
    comment.assert_called_once()


@pytest.mark.parametrize(
    ("setting", "restored"),
    [
        ("AGENT_REVIEWER_MAX_USD_PER_DAY", 2.0),
        ("AGENT_REVIEWER_MAX_REVIEWS_PER_DAY", 3),
    ],
)
@pytest.mark.parametrize("disabled", [0, -1])
def test_disabled_budget_pauses_then_reviews_same_head(
    sweep, monkeypatch, setting, restored, disabled
):
    db, gh, _, call, comment = sweep
    monkeypatch.setattr(reviewer.settings, setting, disabled)
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    (row,) = _rows(db)
    assert (row.status, row.last_error, row.attempts) == (
        "paused",
        "review budget is 0",
        0,
    )
    assert "until the budget is raised" in comment.call_args.args[1]
    assert len(gh.posts) == 1
    assert "review budget is 0" in gh.posts[0][3]
    call.assert_not_called()
    comment.assert_called_once()

    monkeypatch.setattr(reviewer.settings, setting, restored)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert row.pause_day is None
    assert _visible_posts(gh)[1:] == [(7, HEAD, "APPROVE", "Looks good.")]


def test_unaffordable_review_gets_comment_without_pausing_queue(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    gh.add(8, head={"ref": "agent/AFX-8-change", "sha": NEW})
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 0.2)
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(side_effect=[0.3, 0.1]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert _visible_posts(gh) == [
        (7, HEAD, "COMMENT", reviewer.COST_NOTICE),
        (8, NEW, "APPROVE", "Looks good."),
    ]
    skipped, approved = _rows(db)
    assert skipped.status == "skipped_too_large"
    assert skipped.daily_attempts == skipped.cost_usd == 0
    assert skipped.pause_day is None
    assert approved.status == "approved"


@pytest.mark.parametrize("reason", ["api_failure", "malformed", "timeout"])
def test_failed_model_attempts_exhaust_without_approval(sweep, reason):
    db, gh, _, call, comment = sweep
    if reason == "timeout":
        call.side_effect = requests.Timeout()
    else:
        call.return_value = _result(
            reason="api_failure" if reason == "api_failure" else None
        )
    for _ in range(4):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    [(number, sha, event, body)] = gh.posts
    assert (number, sha, event) == (7, HEAD, "COMMENT")
    assert "gave up" in body and "Wilson can approve this commit" in body
    assert call.call_count == 3
    assert _rows(db)[0].status == "error"
    comment.assert_called_once()


class ReviewInterrupted(BaseException):
    pass


def test_three_interrupted_reviews_then_approve(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(return_value=0.1))
    call.side_effect = [ReviewInterrupted()] * 3 + [_result(_review(), cost=0.05)]
    for _ in range(3):
        with pytest.raises(ReviewInterrupted):
            with Session(db.get_bind()) as worker_db:
                reviewer.poll_pipeline_reviews(worker_db, now=NOW)

    reviewer.poll_pipeline_reviews(db, now=NOW)

    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    (row,) = _rows(db)
    assert (row.status, row.attempts, row.interruptions) == ("approved", 1, 3)
    assert row.daily_attempts == 4
    assert row.daily_cost_usd == row.cost_usd == pytest.approx(0.35)


def test_interruption_cap_is_separate_and_per_head(sweep, monkeypatch):
    db, gh, _, call, comment = sweep
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(return_value=0.1))
    call.side_effect = ReviewInterrupted()
    for _ in range(6):
        with pytest.raises(ReviewInterrupted):
            reviewer.poll_pipeline_reviews(db, now=NOW)
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)

    call_count = call.call_count
    assert call_count == 6
    comment.assert_called_once()
    [(number, sha, event, body)] = gh.posts
    assert (number, sha, event) == (7, HEAD, "COMMENT")
    assert "interrupted 6 times by deploys" in body
    (row,) = _rows(db)
    assert (row.status, row.attempts, row.interruptions) == ("error", 0, 6)
    assert row.daily_cost_usd == pytest.approx(0.6)

    gh.pulls[7]["head"]["sha"] = NEW
    call.side_effect = None
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _visible_posts(gh)[-1] == (7, NEW, "APPROVE", "Looks good.")


def test_interrupted_call_reservation_can_pause_retries(sweep, monkeypatch):
    db, _, _, call, _ = sweep
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(return_value=0.1))
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 0.15)
    call.side_effect = ReviewInterrupted()
    with pytest.raises(ReviewInterrupted):
        reviewer.poll_pipeline_reviews(db, now=NOW)

    reviewer.poll_pipeline_reviews(db, now=NOW)

    call.assert_called_once()
    (row,) = _rows(db)
    assert (row.status, row.last_error) == ("paused", reviewer.DAILY_BUDGET)
    assert (row.attempts, row.interruptions) == (0, 1)
    assert row.daily_attempts == 1
    assert row.daily_cost_usd == pytest.approx(0.1)


def test_interruption_refunds_only_the_in_flight_attempt(sweep, monkeypatch, caplog):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_ATTEMPTS", 3)
    call.side_effect = [
        _result(reason="api_failure"),
        ReviewInterrupted(),
        _result(),
        RuntimeError(),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    with pytest.raises(ReviewInterrupted):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    for _ in range(3):
        reviewer.poll_pipeline_reviews(db, now=NOW)

    assert call.call_count == 4
    assert gh.posts[0][:3] == (7, HEAD, "COMMENT")
    (row,) = _rows(db)
    assert (row.status, row.attempts, row.interruptions) == ("error", 3, 1)
    assert row.last_error == "RuntimeError"
    assert any(
        record.exc_info and record.exc_info[0] is RuntimeError
        for record in caplog.records
        if record.name == reviewer.__name__
    )


@pytest.mark.parametrize("posted", [False, True])
def test_interrupted_publication_reuses_the_saved_review(sweep, monkeypatch, posted):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_ATTEMPTS", 1)
    post = gh.post_review

    def interrupt_post(*args):
        if posted:
            post(*args)
        raise ReviewInterrupted()

    monkeypatch.setattr(gh, "post_review", interrupt_post)
    with pytest.raises(ReviewInterrupted):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    monkeypatch.setattr(gh, "post_review", post)
    reviewer.poll_pipeline_reviews(db, now=NOW)

    call.assert_called_once()
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]


@pytest.mark.parametrize("republish_fails", [False, True])
def test_interruption_cap_still_publishes_saved_review(
    sweep, monkeypatch, republish_fails
):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_ATTEMPTS", 3)
    db.add(
        PRReviewRun(
            pr_number=7, head_sha=HEAD, model="claude-haiku-4-5", interruptions=5
        )
    )
    db.commit()
    post = gh.post_review
    interrupted_post = Mock(side_effect=ReviewInterrupted())
    monkeypatch.setattr(gh, "post_review", interrupted_post)
    with pytest.raises(ReviewInterrupted):
        reviewer.poll_pipeline_reviews(db, now=NOW)

    if republish_fails:
        interrupted_post.side_effect = requests.Timeout()
        reviewer.poll_pipeline_reviews(db, now=NOW)
        (row,) = _rows(db)
        assert (row.status, row.attempts) == ("pending", 1)
    monkeypatch.setattr(gh, "post_review", post)
    reviewer.poll_pipeline_reviews(db, now=NOW)

    call.assert_called_once()
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    (row,) = _rows(db)
    assert (row.status, row.interruptions) == ("approved", 6)


def test_shutdown_finishes_the_current_review_without_starting_the_next(sweep):
    db, gh, _, call, _ = sweep
    gh.add(8, head={"ref": "agent/AFX-8-change", "sha": NEW})
    stop = Event()

    def request_shutdown(**_):
        stop.set()
        return _result(_review())

    call.side_effect = request_shutdown
    reviewer.poll_pipeline_reviews(db, now=NOW, should_stop=stop.is_set)

    call.assert_called_once()
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    assert [row.pr_number for row in _rows(db)] == [7]


def test_existing_give_up_backfills_pr_notice_without_repeating_ticket_notice(
    sweep, monkeypatch
):
    db, gh, _, call, comment = sweep
    db.add(
        PRReviewRun(
            pr_number=7,
            head_sha=HEAD,
            model="claude-opus-5",
            status="error",
            last_error="invalid model review",
            feedback_notified=True,
        )
    )
    db.commit()
    post = gh.post_review

    def lost_response(*args):
        post(*args)
        raise requests.Timeout()

    monkeypatch.setattr(gh, "post_review", lost_response)
    for _ in range(3):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    comment.assert_not_called()
    [(number, sha, event, body)] = gh.posts
    assert (number, sha, event) == (7, HEAD, "COMMENT")
    assert "gave up" in body and "invalid model review" in body
    (row,) = _rows(db)
    assert row.feedback_notified and row.feedback_linear_sent


@pytest.mark.parametrize(
    "failure", ["truncated-list", "oversize-diff", "truncated-diff"]
)
def test_unreviewable_diff_only_gets_comment(sweep, failure):
    db, gh, _, call, _ = sweep
    if failure == "truncated-list":
        gh.pulls[7]["changed_files"] = 3001
    elif failure == "oversize-diff":
        gh.diff.side_effect = reviewer.ReviewTooLarge()
    else:
        gh.diff.return_value = ""
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts == [(7, HEAD, "COMMENT", reviewer.DIFF_NOTICE)]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert gh.posts == [(7, HEAD, "COMMENT", reviewer.DIFF_NOTICE)]
    assert _rows(db)[0].status == "skipped_too_large"


def test_reviews_diff_the_size_of_pr_244_and_scales_timeout(sweep):
    db, gh, _, call, _ = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    small_call = call.call_args
    gh.add(8)
    gh.diff.return_value = (
        f"diff --git a/{CI_PATH} b/{CI_PATH}\n"
        f"--- a/{CI_PATH}\n+++ b/{CI_PATH}\n@@ -1,0 +1,1147 @@\n"
        + ("+" + "x" * 91 + "\n")
        * 1147
    )
    assert 106_000 < len(gh.diff.return_value) < 108_000

    reviewer.poll_pipeline_reviews(db, now=NOW)

    assert _visible_posts(gh)[-1] == (8, HEAD, "APPROVE", "Looks good.")
    assert json.loads(call.call_args.kwargs["user"])["diff"] == gh.diff.return_value
    assert 90 <= small_call.kwargs["timeout"] < call.call_args.kwargs["timeout"] < 300

    gh.add(9, body="more context " * 12_000)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert call.call_args.kwargs["timeout"] == 300
    assert _visible_posts(gh)[-1] == (9, HEAD, "APPROVE", "Looks good.")


def test_full_prompt_cap_counts_instructions_and_history_and_rechecks_edits(
    sweep, monkeypatch
):
    db, gh, _, call, _ = sweep
    gh.post_review(7, NEW, "APPROVE", "x" * 2000)
    gh.posts.clear()
    gh.pulls[7]["body"] = "review context " * 2000
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload_length = len(call.call_args.kwargs["user"])
    assert payload_length > len(DIFF) + len(reviewer.SYSTEM_PROMPT)

    gh.add(8, body=gh.pulls[7]["body"])
    gh.post_review(8, NEW, "APPROVE", "x" * 2000)
    gh.posts.clear()
    monkeypatch.setattr(
        reviewer.settings, "AGENT_REVIEWER_MAX_PROMPT_CHARS", payload_length
    )
    call.reset_mock()
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)

    call.assert_not_called()
    assert gh.posts == [(8, HEAD, "COMMENT", reviewer.PROMPT_NOTICE)]
    row = _rows(db)[1]
    assert row.attempts == row.daily_attempts == 0

    gh.pulls[8]["body"] = "Shortened description."
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert _visible_posts(gh) == [
        (8, HEAD, "COMMENT", reviewer.PROMPT_NOTICE),
        (8, HEAD, "APPROVE", "Looks good."),
    ]
    assert row.status == "approved"


def test_moved_head_discards_model_result_and_reviews_new_head(sweep):
    db, gh, _, call, _ = sweep

    def advance(**_):
        gh.pulls[7]["head"]["sha"] = NEW
        return _result(_review())

    call.side_effect = advance
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert not gh.posts
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [post[1] for post in gh.posts] == [NEW]


def test_lost_review_post_response_does_not_double_post(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    post = gh.post_review

    def lost_response(*args):
        post(*args)
        raise requests.Timeout()

    monkeypatch.setattr(gh, "post_review", lost_response)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert len(gh.posts) == 1
    call.assert_called_once()
    assert _rows(db)[0].status == "approved"


def test_legacy_pending_approval_is_not_published_without_reviewed_files(sweep):
    db, gh, _, call, _ = sweep
    db.add(
        PRReviewRun(
            pr_number=7,
            head_sha=HEAD,
            model="claude-haiku-4-5",
            verdict="APPROVE",
            review_body="Old result without coverage.",
            status="running",
            attempts=1,
        )
    )
    db.commit()
    call.return_value = _result(_review(reviewed_files=[]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert [post[2] for post in gh.posts] == ["COMMENT"]


@pytest.mark.parametrize("severity", [None, "critical"])
def test_missing_reviewed_file_never_approves_or_hides_a_blocker(
    sweep, monkeypatch, severity
):
    db, gh, _, call, _ = sweep
    gh.pulls[7]["changed_files"] = 2
    gh.paths[7].append({"filename": "other.py"})
    gh.diff.return_value = DIFF + "\ndiff --git a/other.py b/other.py\n+other change"
    if severity:
        call.return_value = _result(_review(findings=[_finding(severity=severity)]))
    post = gh.post_review

    def lost_response(*args):
        post(*args)
        raise requests.Timeout()

    monkeypatch.setattr(gh, "post_review", lost_response)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    if severity:
        ((_, _, event, body),) = gh.posts
        assert event == "REQUEST_CHANGES"
        assert "[critical] `ci.yml:10`: Missing check" in body
        history = reviewer._last_history([{"commit": HEAD, "body": body}])
        assert history.open_findings[0].blocks
        assert _rows(db)[0].status == "changes_requested"
    else:
        assert _visible_posts(gh) == [(7, HEAD, "COMMENT", reviewer.COVERAGE_NOTICE)]
        assert _rows(db)[0].status == "skipped_incomplete"
    call.assert_called_once()
    assert json.loads(call.call_args.kwargs["user"])["changed_files"] == [
        CI_PATH,
        "other.py",
    ]


@pytest.mark.parametrize("covered", [False, True])
def test_unchanged_medium_finding_blocks_if_file_was_not_previously_reviewed(
    sweep, covered
):
    db, gh, _, call, _ = sweep
    gh.pulls[7]["changed_files"] = 2
    gh.paths[7].append({"filename": "other.py"})
    gh.diff.return_value = DIFF + "\ndiff --git a/other.py b/other.py\n+other change"
    finding = _finding(file=CI_PATH, severity="high")
    files = [CI_PATH, "other.py"]
    call.return_value = _result(
        _review(findings=[finding], reviewed_files=files if covered else [CI_PATH])
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"

    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {CI_PATH: "@@ -10 +10 @@\n-broken\n+fixed"}
    call.return_value = _result(
        _review(
            reviewed_files=files,
            findings=[_finding(file="other.py")],
            dispositions=[
                _disposition(
                    finding_id=reviewer._finding_id(finding),
                    status="fixed",
                    reason="Check restored.",
                )
            ],
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == ("APPROVE" if covered else "REQUEST_CHANGES")


def test_mint_failure_does_not_review_and_logs_once(sweep, monkeypatch, caplog):
    db, gh, mint, call, _ = sweep
    monkeypatch.setattr(reviewer, "_reported_mint_failures", set())
    mint.return_value = reviewer.github_app.MintResult(reason="app not installed")
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert not gh.posts
    assert caplog.text.count("app not installed") == 1


@pytest.mark.parametrize(
    ("status_code", "message", "body"),
    [
        (400, "Your credit balance is too low", None),
        (402, "spend limit", None),
        (400, "", {"error": {"type": "billing_error"}}),
    ],
)
def test_structured_helper_reports_billing_without_leaking_error_text(
    status_code, message, body
):
    class BillingError(Exception):
        pass

    exc = BillingError(message)
    exc.status_code = status_code
    exc.body = body
    client = Mock()
    client.messages.stream.side_effect = exc
    result = llm.structured_call(
        client=client,
        model="test",
        system="review",
        user="diff",
        schema=reviewer.Review,
        log_details=False,
    )
    assert result.output is None
    assert result.skipped_reason == "billing_error"


def test_malformed_review_is_not_logged_verbatim(caplog):
    raw = '{"verdict": "unexpected payload"}'
    response = SimpleNamespace(
        parsed_output=None,
        stop_reason="end_turn",
        usage=SimpleNamespace(output_tokens=23),
        content=[SimpleNamespace(type="text", text=raw)],
    )
    client = MagicMock()
    stream = client.messages.stream.return_value.__enter__.return_value
    stream.get_final_message.return_value = response
    result = llm.structured_call(
        client=client,
        model="test",
        system="review",
        user="untrusted diff contents",
        schema=reviewer.Review,
        log_details=False,
    )
    assert result.output is None
    assert "unexpected payload" not in caplog.text
    assert "untrusted diff contents" not in caplog.text
    assert "stop_reason=end_turn output_tokens=23 block_types=['text']" in caplog.text
    assert "'loc': ('verdict',), 'type': 'literal_error'" in caplog.text


def test_prompt_includes_pr_title_ticket_and_security_checklist(sweep):
    db, _, _, call, _ = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    system = call.call_args.kwargs["system"]
    payload = json.loads(call.call_args.kwargs["user"])
    assert payload["pr"]["title"] == "AFX-7: CI"
    assert payload["pr"]["ticket"]["id"] == "AFX-7"
    assert payload["pr"]["ticket"]["title"] == "CI hardening"
    assert payload["prior_reviews"] == []
    for phrase in (
        "weakening the merge gate",
        "removing or narrowing a protected path",
        "checks out PR code with secrets",
        "secret",
    ):
        assert phrase in system


def test_prior_rejections_are_passed_into_subsequent_review_prompt(sweep):
    db, gh, _, call, _ = sweep
    finding = _finding(
        file=".github/workflows/ci.yml",
        line=12,
        severity="high",
        problem="Missing required check",
        fix="Restore check",
    )
    call.side_effect = [
        _result(
            _review(
                verdict="request_changes",
                summary="Gate weakened.",
                findings=[finding],
            )
        ),
        _result(
            _review(
                summary="Fixed.",
                dispositions=[
                    _disposition(
                        finding_id=reviewer._finding_id(finding),
                        status="fixed",
                        reason="The check is required again.",
                    )
                ],
            )
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload = json.loads(call.call_args_list[1].kwargs["user"])
    assert len(payload["prior_reviews"]) == 1
    prior = payload["prior_reviews"][0]
    assert prior["commit"] == HEAD[:7]
    assert prior["verdict"] == "CHANGES_REQUESTED"
    assert "Missing required check" in prior["body"]
    assert payload["previous_reviewed_head"] == HEAD
    assert payload["prior_findings"][0]["problem"] == "Missing required check"


@pytest.mark.parametrize("severity", ["medium", "high", "critical"])
def test_approval_with_blocking_finding_is_refused(sweep, severity):
    db, gh, _, call, comment = sweep
    call.return_value = _result(
        _review(
            verdict="approve",
            summary="Mostly looks fine.",
            findings=[
                _finding(
                    file="scripts/pr_policy.py",
                    line=42,
                    severity=severity,
                    problem="Bypass allows unreviewed merge",
                    fix="Fail closed",
                )
            ],
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert len(gh.posts) == 1
    assert gh.posts[0][:3] == (7, HEAD, "REQUEST_CHANGES")
    assert "Bypass allows unreviewed merge" in gh.posts[0][3]
    assert _rows(db)[0].status == "changes_requested"
    comment.assert_called_once()


@pytest.mark.parametrize(
    "findings", [[], [_finding(severity="low", problem="Minor naming nit")]]
)
def test_request_changes_with_only_low_or_no_findings_approves(sweep, findings):
    db, gh, _, call, _ = sweep
    call.return_value = _result(
        _review(
            verdict="request_changes",
            summary="Acceptable with minor note.",
            findings=findings,
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[0][:3] == (7, HEAD, "APPROVE")
    if findings:
        assert "[low] `ci.yml:10`: Minor naming nit" in gh.posts[0][3]
    assert _rows(db)[0].status == "approved"


def test_duplicate_advisory_finding_does_not_hide_blocking_finding(sweep):
    db, gh, _, call, _ = sweep
    call.return_value = _result(
        _review(findings=[_finding(severity="low"), _finding(severity="medium")])
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    assert "[medium]" in gh.posts[-1][3]
    assert "[low]" not in gh.posts[-1][3]


def test_invalid_severity_is_rejected_by_schema():
    with pytest.raises(ValidationError):
        reviewer.Finding(
            file="scripts/pr_policy.py",
            line=1,
            severity="blocker",  # type: ignore[arg-type]
            problem="Bad",
            fix="Fix",
            verification="verified",
        )


@pytest.mark.parametrize(
    "broken", ["missing", "duplicate", "unknown", "blank", "multiline"]
)
def test_rereview_rejects_incomplete_or_invalid_dispositions(sweep, broken):
    db, gh, _, call, _ = sweep
    findings = [_finding(problem=f"Problem {i}") for i in range(3)]
    dispositions = [
        _disposition(
            finding_id=reviewer._finding_id(finding),
            status="fixed",
            reason="Changed the check.",
        )
        for finding in findings
    ]
    if broken == "missing":
        dispositions.pop()
    elif broken == "duplicate":
        dispositions.append(dispositions[0])
    elif broken == "unknown":
        dispositions[0].finding_id = "unknown"
    else:
        dispositions[0].reason = " " if broken == "blank" else "First line\nSecond line"
    call.side_effect = [
        _result(_review(findings=findings)),
        _result(_review(dispositions=dispositions)),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert len(gh.posts) == 1
    pending = db.scalar(select(PRReviewRun).filter_by(head_sha=NEW))
    assert pending.status == "pending"
    assert pending.last_error == "invalid prior finding dispositions"


def test_rereview_settles_all_findings_and_suppresses_fixed_and_withdrawn(sweep):
    db, gh, _, call, _ = sweep
    fixed, withdrawn, unresolved = [
        _finding(problem=f"Problem {name}") for name in ("fixed", "withdrawn", "open")
    ]
    first_round = [fixed, withdrawn, unresolved]
    dispositions = [
        _disposition(
            finding_id=reviewer._finding_id(finding),
            status=status,
            reason="Checked the current change.",
        )
        for finding, status in zip(
            first_round, ("fixed", "withdrawn", "not_fixed"), strict=True
        )
    ]
    next_disposition = dispositions[-1].model_copy(update={"status": "withdrawn"})
    repeated = [
        finding.model_copy(
            update={
                "line": 10,
                "severity": "medium",
                "problem": finding.problem.upper(),
            }
        )
        for finding in (fixed, withdrawn)
    ]
    call.side_effect = [
        _result(_review(findings=first_round)),
        _result(_review(dispositions=dispositions, findings=repeated)),
        _result(
            _review(
                dispositions=[next_disposition],
                findings=[
                    f.model_copy(update={"verification": "cannot_verify"})
                    for f in repeated
                ],
            )
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    # GitHub review bodies alone must preserve dispositions after a database loss.
    db.delete(_rows(db)[0])
    db.commit()
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {"ci.yml": "@@ -10 +10 @@\n-old\n+new"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    second = reviewer._visible_review(gh.posts[1][3])
    assert "[fixed] `ci.yml:10`: Problem fixed" in second
    assert "[withdrawn] `ci.yml:10`: Problem withdrawn" in second
    assert "[not fixed] `ci.yml:10`: Problem open" in second
    assert "[medium]" not in second
    gh.pulls[7]["head"]["sha"] = "4" * 40
    gh.changes_since.return_value = {}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [post[2] for post in gh.posts] == [
        "REQUEST_CHANGES",
        "REQUEST_CHANGES",
        "APPROVE",
    ]
    assert "Problem fixed" not in reviewer._visible_review(gh.posts[2][3])
    assert "Problem withdrawn" not in reviewer._visible_review(gh.posts[2][3])
    payload = json.loads(call.call_args.kwargs["user"])
    assert [item["problem"] for item in payload["prior_findings"]] == ["Problem open"]
    assert set(payload["settled_findings"]) == {
        reviewer._finding_id(fixed),
        reviewer._finding_id(withdrawn),
    }


def test_identical_findings_on_different_lines_keep_separate_ids_across_shifts(sweep):
    db, gh, _, call, _ = sweep
    first, second = _finding(line=10, severity="low"), _finding(line=20, severity="low")
    first_id, second_id = reviewer._finding_id(first), reviewer._finding_id(second)
    call.side_effect = [
        _result(_review(findings=[first, second])),
        _result(
            _review(
                findings=[
                    second.model_copy(update={"line": 21, "severity": "high"}),
                    _finding(line=20, severity="medium"),
                ],
                dispositions=[
                    _disposition(
                        finding_id=first_id,
                        status="fixed",
                        reason="First check restored.",
                    ),
                    _disposition(
                        finding_id=second_id,
                        status="not_fixed",
                        reason="Second check still missing.",
                    ),
                ],
            )
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    initial = reviewer._last_history([{"commit": HEAD, "body": gh.posts[-1][3]}])
    assert {item.finding_id for item in initial.open_findings} == {first_id, second_id}
    assert len(initial.open_findings) == 2
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {"ci.yml": "@@ -19,0 +20 @@\n+extra line"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    current = reviewer._last_history([{"commit": NEW, "body": gh.posts[-1][3]}])
    remaining, new = current.open_findings
    assert (remaining.finding_id, remaining.line, remaining.severity) == (
        second_id,
        21,
        "high",
    )
    assert (new.line, new.severity) == (20, "medium")
    assert new.finding_id not in (first_id, second_id)
    assert current.settled[first_id].line == 10


@pytest.mark.parametrize(
    ("severity", "line", "event"),
    [
        ("medium", 11, "APPROVE"),
        ("medium", 12, "REQUEST_CHANGES"),
        ("medium", None, "REQUEST_CHANGES"),
        ("high", 11, "REQUEST_CHANGES"),
    ],
)
def test_rereview_uses_current_head_changed_lines(sweep, severity, line, event):
    db, gh, _, call, _ = sweep
    gh.post_review(7, "a" * 40, "APPROVE", "Legacy review, no dispositions needed.")
    gh.changes_since.return_value = {
        "ci.yml": "@@ -10,3 +11,3 @@\n context\n-old\n+new\n context"
    }
    call.return_value = _result(
        _review(findings=[_finding(severity=severity, line=line)])
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.changes_since.assert_called_once_with(
        "a" * 40, HEAD, reviewer.settings.AGENT_REVIEWER_MAX_DIFF_CHARS
    )
    assert gh.posts[-1][2] == event
    assert ("not on a verified changed line" in gh.posts[-1][3]) == (event == "APPROVE")


@pytest.mark.parametrize(
    "body",
    [
        "Legacy rejection.",
        "Malformed." + reviewer.HISTORY_PREFIX + "{}" + reviewer.HISTORY_SUFFIX,
    ],
)
def test_rejection_without_readable_history_reviews_as_first_pass(sweep, body):
    db, gh, _, call, _ = sweep
    gh.post_review(7, NEW, "REQUEST_CHANGES", body)
    gh.changes_since.return_value = {"ci.yml": "@@ -11 +11 @@\n-old\n+new"}
    call.return_value = _result(_review(findings=[_finding()]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    gh.changes_since.assert_not_called()


@pytest.mark.parametrize(
    ("severity", "line", "status", "changes", "event"),
    [
        ("high", 10, "fixed", {"ci.yml": "@@ -10,0 +11 @@\n+guard"}, "APPROVE"),
        (
            "high",
            10,
            "fixed",
            {"ci.yml": "@@ -60 +60 @@\n-old\n+new"},
            "REQUEST_CHANGES",
        ),
        (
            "high",
            10,
            "fixed",
            {"other.py": "@@ -10 +10 @@\n-old\n+new"},
            "REQUEST_CHANGES",
        ),
        ("high", None, "fixed", {"ci.yml": "@@ -60,0 +61 @@\n+guard"}, "APPROVE"),
        ("high", 10, "fixed", {}, "REQUEST_CHANGES"),
        ("high", 10, "fixed", None, "REQUEST_CHANGES"),
        ("critical", 10, "withdrawn", {"ci.yml": None}, "REQUEST_CHANGES"),
        ("high", 10, "fixed", {"ci.yml": None}, "APPROVE"),
    ],
)
def test_prior_blocker_settlement_requires_evidence(
    sweep, severity, line, status, changes, event
):
    db, gh, _, call, _ = sweep
    finding = _finding(severity=severity, line=line)
    call.return_value = _result(_review(findings=[finding]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = changes
    call.return_value = _result(
        _review(
            dispositions=[
                _disposition(
                    finding_id=reviewer._finding_id(finding),
                    status=status,
                    reason="No defect remains.",
                )
            ]
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == event


CODE_PATH = "src/agentfx/integrations/delivery_reconcile.py"
RUNBOOK_PATH = "planning/runbooks/delivery-pipeline.md"
RUNBOOK_PATCH = "@@ -120,2 +120,3 @@\n context\n-old wording\n+section 7 wording\n+more"


def _pr_262_first_review(sweep, *, fix_file=RUNBOOK_PATH, severity="medium"):
    """PR #262: blocker on a code line whose fix is a runbook edit."""
    db, gh, _, call, _ = sweep
    gh.paths[7] = [{"filename": CODE_PATH}, {"filename": RUNBOOK_PATH}]
    gh.pulls[7]["changed_files"] = 2
    gh.diff.return_value = "".join(
        f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
        for path in (CODE_PATH, RUNBOOK_PATH)
    )
    finding = _finding(
        file=CODE_PATH,
        line=62,
        severity=severity,
        problem="Runbook section 7 no longer matches the reconcile window.",
        fix="Update section 7 of planning/runbooks/delivery-pipeline.md.",
        fix_file=fix_file,
    )
    call.return_value = _result(
        _review(
            verdict="request_changes",
            summary="Runbook contradicts the code.",
            findings=[finding],
            reviewed_files=(CODE_PATH, RUNBOOK_PATH),
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    return finding


def _pr_262_rereview(sweep, finding, changes, *, status="fixed", head=NEW):
    db, gh, _, call, _ = sweep
    gh.pulls[7]["head"]["sha"] = head
    gh.changes_since.return_value = changes
    call.return_value = _result(
        _review(
            summary="The prior blocker is now addressed: section 7 matches the code.",
            dispositions=[
                _disposition(
                    finding_id=reviewer._finding_id(finding),
                    status=status,
                    reason="Section 7 now describes the window.",
                )
            ],
            reviewed_files=(CODE_PATH, RUNBOOK_PATH),
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    # The first post on this head is the review; a third rejection adds an escalation.
    return next(post for post in gh.posts if post[1] == head)


def test_pr_262_finding_fixed_in_its_fix_file_is_confirmed(sweep):
    finding = _pr_262_first_review(sweep)
    first = reviewer._last_history([{"commit": HEAD, "body": sweep[1].posts[-1][3]}])
    assert first.open_findings[0].fix_file == RUNBOOK_PATH
    assert f"Suggested fix (in `{RUNBOOK_PATH}`)" in sweep[1].posts[-1][3]

    _, _, event, body = _pr_262_rereview(sweep, finding, {RUNBOOK_PATH: RUNBOOK_PATCH})

    assert event == "APPROVE"
    visible = reviewer._visible_review(body)
    assert f"- [fixed] `{CODE_PATH}:62`" in visible
    assert "[not fixed]" not in visible
    history = reviewer._last_history([{"commit": NEW, "body": body}])
    assert history.open_findings == []
    assert history.settled[reviewer._finding_id(finding)].status == "fixed"


@pytest.mark.parametrize("severity", ["medium", "high", "critical"])
@pytest.mark.parametrize(
    ("changes", "gap"),
    [
        (
            {"other.py": "@@ -10 +10 @@\n-old\n+unrelated"},
            f"`{RUNBOOK_PATH}` did not change",
        ),
        ({RUNBOOK_PATH: ""}, f"the change to `{RUNBOOK_PATH}` could not be read"),
        ({RUNBOOK_PATH: None}, f"`{RUNBOOK_PATH}` was deleted"),
        ({}, f"`{RUNBOOK_PATH}` did not change"),
        (None, "the comparison with the previous review is unavailable"),
    ],
)
def test_fix_file_claim_without_a_readable_change_there_stays_blocking(
    sweep, severity, changes, gap
):
    finding = _pr_262_first_review(sweep, severity=severity)
    _, _, event, body = _pr_262_rereview(sweep, finding, changes)

    assert event == "REQUEST_CHANGES"
    visible = reviewer._visible_review(body)
    assert f"- [not fixed] `{CODE_PATH}:62`" in visible
    assert f"or removal of that file, and {gap}." in visible
    # The summary calling it addressed is flagged as overruled, not left to contradict.
    summary_notice, summary = visible.split("\n\n")[:2]
    assert summary_notice.startswith("Code check: 1 earlier finding")
    assert summary.startswith("The prior blocker is now addressed")


def test_fix_file_equal_to_cited_file_keeps_the_ten_line_rule(sweep):
    finding = _pr_262_first_review(sweep, fix_file=CODE_PATH, severity="high")
    history = reviewer._last_history([{"commit": HEAD, "body": sweep[1].posts[-1][3]}])
    assert history.open_findings[0].fix_file is None
    _, _, event, _ = _pr_262_rereview(
        sweep, finding, {CODE_PATH: "@@ -300 +300 @@\n-old\n+far away"}
    )
    assert event == "REQUEST_CHANGES"


@pytest.mark.parametrize("first_fix_file", [RUNBOOK_PATH, None])
def test_later_assessment_cannot_add_or_move_a_fix_file(sweep, first_fix_file):
    db, gh, _, call, _ = sweep
    finding = _pr_262_first_review(sweep, fix_file=first_fix_file, severity="high")
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {}
    call.return_value = _result(
        _review(
            dispositions=[
                _disposition(
                    finding_id=reviewer._finding_id(finding),
                    status="not_fixed",
                    reason="Still stale.",
                    assessment=finding.model_copy(update={"fix_file": "README.md"}),
                )
            ],
            reviewed_files=(CODE_PATH, RUNBOOK_PATH),
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    history = reviewer._last_history([{"commit": NEW, "body": gh.posts[-1][3]}])
    assert history.open_findings[0].fix_file == first_fix_file

    _, _, event, _ = _pr_262_rereview(
        sweep, finding, {"README.md": RUNBOOK_PATCH}, head="4" * 40
    )
    assert event == "REQUEST_CHANGES"


def test_history_recorded_before_fix_file_existed_still_loads():
    finding = _finding()
    legacy = reviewer.ReviewHistory(
        head_sha=HEAD,
        open_findings=[
            reviewer.RecordedFinding(
                **finding.model_dump(), finding_id="x", blocks=True
            )
        ],
        settled={},
    ).model_dump()
    del legacy["open_findings"][0]["fix_file"]
    body = (
        "Old." + reviewer.HISTORY_PREFIX + json.dumps(legacy) + reviewer.HISTORY_SUFFIX
    )
    history = reviewer._last_history([{"commit": HEAD, "body": body}])
    assert history is not None
    assert history.open_findings[0].fix_file is None


@pytest.mark.parametrize(
    ("changes", "event"),
    [
        ({"ci.yml": "@@ -60 +60 @@\n-old\n+real fix"}, "APPROVE"),
        ({"other.py": "@@ -10 +10 @@\n-old\n+unrelated"}, "REQUEST_CHANGES"),
    ],
)
def test_open_blocker_does_not_guess_a_new_anchor_after_replacement(
    sweep, changes, event
):
    db, gh, _, call, _ = sweep
    finding = _finding(severity="high")
    disposition = _disposition(
        finding_id=reviewer._finding_id(finding),
        status="not_fixed",
        reason="Still broken.",
    )
    call.side_effect = [
        _result(_review(findings=[finding])),
        _result(_review(dispositions=[disposition])),
        _result(
            _review(
                dispositions=[
                    disposition.model_copy(
                        update={"status": "fixed", "reason": "This edit fixes it."}
                    )
                ]
            )
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {"ci.yml": "@@ -10 +10 @@\n-old\n+still broken"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    history = reviewer._last_history([{"commit": NEW, "body": gh.posts[-1][3]}])
    assert history.open_findings[0].line is None

    head = "4" * 40
    gh.pulls[7]["head"]["sha"] = head
    gh.changes_since.return_value = changes
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert next(post[2] for post in gh.posts if post[1] == head) == event


@pytest.mark.parametrize(
    ("changes", "line", "event"),
    [
        ({}, 10, "APPROVE"),
        ({"ci.yml": ""}, 10, "REQUEST_CHANGES"),
        ({"ci.yml": None}, None, "REQUEST_CHANGES"),
    ],
)
def test_rereview_distinguishes_unchanged_unknown_and_removed_file(
    sweep, changes, line, event
):
    db, gh, _, call, _ = sweep
    gh.post_review(7, NEW, "APPROVE", "Earlier review.")
    gh.changes_since.return_value = changes
    call.return_value = _result(_review(findings=[_finding(line=line)]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == event


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_severe_repeat_of_settled_finding_blocks(sweep, severity):
    db, gh, _, call, _ = sweep
    finding = _finding(severity="medium")
    call.return_value = _result(_review(findings=[finding]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    call.return_value = _result(
        _review(
            dispositions=[
                _disposition(
                    finding_id=reviewer._finding_id(finding),
                    status="withdrawn",
                    reason="Not a medium defect.",
                )
            ],
            findings=[_finding(severity=severity, verification="cannot_verify")],
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"


@pytest.mark.parametrize("status", ["fixed", "withdrawn"])
def test_changed_line_regression_gets_fresh_finding_id(sweep, status):
    db, gh, _, call, _ = sweep
    finding = _finding(severity="medium")
    original = reviewer._finding_id(finding)
    call.side_effect = [
        _result(_review(findings=[finding])),
        _result(
            _review(
                dispositions=[
                    _disposition(
                        finding_id=original, status=status, reason="No defect remains."
                    )
                ]
            )
        ),
        _result(_review(findings=[finding])),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {"ci.yml": "@@ -10 +10 @@\n-old\n+fixed"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    head = "4" * 40
    gh.pulls[7]["head"]["sha"] = head
    gh.changes_since.return_value = {"ci.yml": "@@ -10 +10 @@\n-fixed\n+regression"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [post[2] for post in gh.posts] == [
        "REQUEST_CHANGES",
        "APPROVE",
        "REQUEST_CHANGES",
    ]
    history = reviewer._last_history([{"commit": head, "body": gh.posts[-1][3]}])
    assert history.settled[original].status == status
    assert len(history.open_findings) == 1
    assert history.open_findings[0].finding_id != original


@pytest.mark.parametrize(
    ("old", "new", "changed", "explicit", "expected"),
    [
        ("low", "medium", True, False, "REQUEST_CHANGES"),
        ("low", "medium", False, True, "APPROVE"),
        ("low", "high", False, True, "REQUEST_CHANGES"),
        ("medium", "low", True, True, "REQUEST_CHANGES"),
    ],
)
def test_not_fixed_finding_uses_latest_severity(
    sweep, old, new, changed, explicit, expected
):
    db, gh, _, call, _ = sweep
    initial = _finding(severity=old)
    current = _finding(severity=new)
    disposition = _disposition(
        finding_id=reviewer._finding_id(initial),
        status="not_fixed",
        reason="The check is still missing.",
        assessment=current if explicit else None,
    )
    call.side_effect = [
        _result(_review(findings=[initial])),
        _result(
            _review(dispositions=[disposition], findings=[] if explicit else [current])
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    line = 10 if changed else 11
    gh.changes_since.return_value = {"ci.yml": f"@@ -{line} +{line} @@\n-old\n+new"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == expected
    expected_severity = "medium" if old == "medium" else new
    assert f"[not fixed] [{expected_severity}]" in gh.posts[-1][3]


@pytest.mark.parametrize("reverse", [False, True])
def test_prior_duplicate_reports_keep_highest_blocking_severity(sweep, reverse):
    db, gh, _, call, _ = sweep
    initial = _finding(severity="low")
    disposition = _disposition(
        finding_id=reviewer._finding_id(initial),
        status="not_fixed",
        reason="Still present.",
    )
    reports = [
        _finding(severity="high"),
        initial,
        _finding(severity="critical", verification="cannot_verify"),
    ]
    if reverse:
        reports.reverse()
    call.side_effect = [
        _result(_review(findings=[initial])),
        _result(_review(dispositions=[disposition], findings=reports)),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    assert "[not fixed] [critical; cannot verify]" in gh.posts[-1][3]


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_unanchored_settlement_keeps_distinct_verified_finding(sweep, severity):
    db, gh, _, call, _ = sweep
    initial = _finding()
    original = reviewer._finding_id(initial)
    distinct = _finding(line=20, severity=severity)
    call.side_effect = [
        _result(_review(findings=[initial])),
        _result(
            _review(
                dispositions=[
                    _disposition(
                        finding_id=original,
                        status="fixed",
                        reason="The old line was replaced.",
                    )
                ],
            )
        ),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {"ci.yml": "@@ -10 +10 @@\n-old\n+replacement"}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    history = reviewer._last_history([{"commit": NEW, "body": gh.posts[-1][3]}])
    assert history.settled[original].line is None

    head = "4" * 40
    gh.pulls[7]["head"]["sha"] = head
    gh.changes_since.return_value = {}
    call.side_effect = [_result(_review(findings=[distinct]))]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    history = reviewer._last_history([{"commit": head, "body": gh.posts[-1][3]}])
    assert [(finding.line, finding.severity) for finding in history.open_findings] == [
        (20, severity)
    ]


def test_replaced_settled_line_suppresses_repeats_without_verified_location(sweep):
    db, gh, _, call, _ = sweep
    initial = _finding()
    original = reviewer._finding_id(initial)
    call.side_effect = [
        _result(_review(findings=[initial])),
        _result(
            _review(
                dispositions=[
                    _disposition(
                        finding_id=original,
                        status="fixed",
                        reason="The old line was replaced.",
                    )
                ]
            )
        ),
        _result(
            _review(
                findings=[
                    _finding(line=None, severity="medium"),
                    _finding(line=11, severity="medium", verification="cannot_verify"),
                ]
            )
        ),
        _result(_review(findings=[_finding(line=11, severity="high")])),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    gh.pulls[7]["head"]["sha"] = NEW
    gh.changes_since.return_value = {
        "ci.yml": "@@ -10 +10,2 @@\n-old\n+extra\n+replacement"
    }
    reviewer.poll_pipeline_reviews(db, now=NOW)
    settled = reviewer._last_history([{"commit": NEW, "body": gh.posts[-1][3]}])
    assert settled.settled[original].line is None

    gh.pulls[7]["head"]["sha"] = "4" * 40
    gh.changes_since.return_value = {}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "APPROVE"
    assert "[medium]" not in reviewer._visible_review(gh.posts[-1][3])
    assert "[cannot verify]" not in reviewer._visible_review(gh.posts[-1][3])

    head = "5" * 40
    gh.pulls[7]["head"]["sha"] = head
    gh.changes_since.return_value = {
        "ci.yml": "@@ -11 +11 @@\n-replacement\n+regression"
    }
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    history = reviewer._last_history([{"commit": head, "body": gh.posts[-1][3]}])
    assert history.open_findings[0].finding_id != original


@pytest.mark.parametrize("severity", ["medium", "low"])
def test_cannot_verify_is_a_nonblocking_question_and_pr_answer_is_in_next_prompt(
    sweep, severity
):
    db, gh, _, call, _ = sweep
    question = _finding(
        severity=severity, problem="Is this on staging?", verification="cannot_verify"
    )
    call.side_effect = [
        _result(_review(verdict="request_changes", findings=[question])),
        _result(_review()),
    ]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "APPROVE"
    assert "[cannot verify] `ci.yml:10`: Is this on staging?" in gh.posts[-1][3]
    gh.pulls[7]["head"]["sha"] = NEW
    gh.pulls[7]["body"] = "Review answer: This is configured on staging."
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload = json.loads(call.call_args.kwargs["user"])
    assert payload["pr"]["description"] == gh.pulls[7]["body"]
    assert "Is this on staging?" in payload["prior_reviews"][0]["body"]
    assert payload["prior_findings"] == []


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_severe_cannot_verify_blocks_and_is_kept_for_next_review(sweep, severity):
    db, gh, _, call, _ = sweep
    finding = _finding(severity=severity, verification="cannot_verify")
    call.return_value = _result(_review(findings=[finding]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    history = reviewer._last_history([{"commit": HEAD, "body": gh.posts[-1][3]}])
    (recorded,) = history.open_findings
    assert (recorded.severity, recorded.verification, recorded.blocks) == (
        severity,
        "cannot_verify",
        True,
    )


def test_comparison_ignores_git_hub_merge_base_different_from_reviewed_head(
    monkeypatch,
):
    gh = reviewer.GitHub("fake")
    file = {
        "filename": "ci.yml",
        "patch": "@@ -1 +1 @@\n-old\n+new",
        "additions": 1,
        "deletions": 1,
    }
    data = {"merge_base_commit": {"sha": HEAD}, "files": [file]}
    raw = Mock(side_effect=lambda *args, **kwargs: json.dumps(data))
    monkeypatch.setattr(gh, "_raw", raw)
    assert gh.changes_since(HEAD, NEW, 1000) == {"ci.yml": file["patch"]}
    assert raw.call_args.args[0] == f"/compare/{HEAD}...{NEW}"
    data["merge_base_commit"]["sha"] = BASE
    assert gh.changes_since(HEAD, NEW, 1000) is None


@pytest.mark.parametrize(
    "comparison_error", [None, reviewer.GitHubUnavailable, reviewer.ReviewTooLarge]
)
def test_unavailable_rereview_comparison_treats_lines_as_changed(
    sweep, comparison_error
):
    db, gh, _, call, _ = sweep
    gh.post_review(7, "a" * 40, "APPROVE", "Legacy review.")
    gh.changes_since.return_value = None  # Force-push or rebase.
    gh.changes_since.side_effect = comparison_error
    call.return_value = _result(_review(findings=[_finding()]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[-1][2] == "REQUEST_CHANGES"
    assert "not on a verified changed line" not in gh.posts[-1][3]


def test_review_schema_has_no_optional_fields():
    schema = reviewer.Review.model_json_schema()
    for node in [schema, *schema["$defs"].values()]:
        assert set(node["required"]) == set(node["properties"])


def test_replay_three_recorded_pr_237_reviews_keeps_unresolved_blockers(
    sweep,
):
    db, gh, _, call, _ = sweep
    fixtures = Path(__file__).resolve().parents[3] / "fixtures"
    records = json.loads((fixtures / "pr_237_reviews.json").read_text())
    comparisons = json.loads((fixtures / "pr_237_review_comparisons.json").read_text())
    findings = [
        [
            _finding(
                severity=severity, file=path, line=int(line), problem=problem, fix=fix
            )
            for severity, path, line, problem, fix in re.findall(
                r"^- \[(\w+)\] `([^:`]+):(\d+)`: (.*?) Suggested fix: (.*)$",
                record["body"],
                flags=re.MULTILINE,
            )
        ]
        for record in records
    ]
    assert [len(round_findings) for round_findings in findings] == [7, 7, 7]

    # The old schema supplied no dispositions or verification. Annotate its recorded
    # bullets: repeated concerns become dispositions; runtime-only claims are questions.
    repeated = [{}, {0: 0, 4: 5, 6: 4}, {1: 0, 3: 4}]
    questions = [{3}, {2, 3}, {0, 2}]
    previous = None
    for i, record in enumerate(records):
        sha = record["commit_id"]
        if i:
            gh.changes_since.return_value = comparisons[
                f"{records[i - 1]['commit_id']}...{sha}"
            ]
        new_findings = [
            finding.model_copy(update={"verification": "cannot_verify"})
            if j in questions[i]
            else finding
            for j, finding in enumerate(findings[i])
            if j not in repeated[i]
        ]
        dispositions = []
        if previous:
            still_open = {
                reviewer._finding_id(findings[0][j]) for j in repeated[i].values()
            }
            assert still_open <= {item.finding_id for item in previous.open_findings}
            for item in previous.open_findings:
                if item.finding_id in still_open:
                    status, reason = (
                        "not_fixed",
                        "The later review reports this concern again.",
                    )
                elif item.problem.startswith("Section 2"):
                    status, reason = (
                        "fixed",
                        "The runbook now describes the ticket transition.",
                    )
                elif item.problem.startswith("The hardening only"):
                    status, reason = (
                        "fixed",
                        "The runbook now covers existing installations.",
                    )
                else:
                    status, reason = (
                        "withdrawn",
                        "This is nonblocking feedback superseded by the new review.",
                    )
                dispositions.append(
                    _disposition(
                        finding_id=item.finding_id, status=status, reason=reason
                    )
                )
        gh.pulls[7]["head"]["sha"] = sha
        call.return_value = _result(
            _review(
                verdict="request_changes",
                summary=record["body"].split("\n\n", 1)[0],
                findings=new_findings,
                dispositions=dispositions,
            )
        )
        reviewer.poll_pipeline_reviews(db, now=NOW)
        event, body = next(
            (e, b) for _, h, e, b in gh.posts if h == sha and e != "COMMENT"
        )
        assert event == "REQUEST_CHANGES"
        previous = reviewer._last_history([{"commit": sha, "body": body}])
        if i:
            assert reviewer._finding_id(findings[0][0]) in {
                item.finding_id for item in previous.open_findings if item.blocks
            }
            assert "[cannot verify]" in body


@pytest.mark.parametrize(
    ("diff_text", "files_override"),
    [
        (
            "diff --git a/.github/logo.png b/.github/logo.png\n"
            "new file mode 100644\n"
            "index 0000000..1234567\n"
            "Binary files /dev/null and b/.github/logo.png differ\n",
            None,
        ),
        (
            "diff --git a/scripts/afx.py b/scripts/afx.py\n"
            "old mode 100644\n"
            "new mode 100755\n",
            None,
        ),
        (
            "diff --git a/scripts/afx.py b/scripts/afx.py\n"
            "old mode 100644\n"
            "new mode 100755\n"
            "--- a/scripts/afx.py\n"
            "+++ b/scripts/afx.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n",
            None,
        ),
        (
            "diff --git a/.github/link b/.github/link\n"
            "new file mode 120000\n"
            "index 0000000..1234567\n"
            "--- /dev/null\n"
            "+++ b/.github/link\n"
            "@@ -0,0 +1 @@\n"
            "+/etc/passwd\n",
            None,
        ),
        (
            "diff --git a/.github/sub b/.github/sub\n"
            "index 1111111..2222222 160000\n"
            "--- a/.github/sub\n"
            "+++ b/.github/sub\n"
            "@@ -1 +1 @@\n"
            "-Subproject commit 1111111111111111111111111111111111111111\n"
            "+Subproject commit 2222222222222222222222222222222222222222\n",
            None,
        ),
        (
            "diff --git a/.github/empty b/.github/empty\n"
            "new file mode 100644\n"
            "index 0000000..e69de29\n",
            None,
        ),
        (
            DIFF,
            [{"filename": ".github/workflows/ci.yml", "patch": None}],
        ),
    ],
    ids=[
        "binary",
        "mode-only",
        "mode-with-edit",
        "symlink",
        "submodule",
        "empty-no-hunk",
        "missing-patch",
    ],
)
def test_unreadable_diff_is_never_approved(sweep, diff_text, files_override):
    db, gh, _, call, _ = sweep
    gh.diff.return_value = diff_text
    if files_override is not None:
        gh.paths[7] = files_override
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert gh.posts == [(7, HEAD, "COMMENT", reviewer.UNREADABLE_DIFF_NOTICE)]
    assert _rows(db)[0].status == "skipped_unreadable"


def test_diff_mentioning_binary_or_mode_in_added_code_is_still_reviewed(sweep):
    db, gh, _, call, _ = sweep
    gh.diff.return_value = (
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "index 1111111..2222222 100644\n"
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "@@ -1 +1,3 @@\n"
        " name: CI\n"
        "+# Binary files a/x and b/x differ\n"
        "+# old mode 100644\n"
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]


def test_three_rejections_stop_reviewer_and_post_one_pr_comment(sweep, monkeypatch):
    db, gh, _, call, comment = sweep
    db.add(
        AgentWorkspaceRun(
            pr_number=7,
            adapter="managed_agents",
            provider_run_id="originating-session",
            pe_proposal_decision_key="AFX-7",
        )
    )
    db.commit()
    resume = Mock(return_value=(True, "resumed"))
    monkeypatch.setattr(reviewer, "resume_managed_session", resume)

    shas = ["a" * 40, "b" * 40, "c" * 40, "d" * 40]
    findings = [
        _finding(
            file=".github/workflows/ci.yml",
            line=i,
            severity="high",
            problem=f"Finding {i}",
            fix=f"Fix {i}",
        )
        for i in (1, 2, 3)
    ]
    call.side_effect = [
        _result(
            _review(
                verdict="request_changes",
                summary=f"Rejection {i}",
                findings=[finding],
                dispositions=[
                    _disposition(
                        finding_id=reviewer._finding_id(previous),
                        status="not_fixed",
                        reason="Still present.",
                    )
                    for previous in findings[: i - 1]
                ],
            )
        )
        for i, finding in enumerate(findings, 1)
    ]

    for sha in shas[:2]:
        gh.pulls[7]["head"]["sha"] = sha
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert comment.call_count == 2
    assert resume.call_count == 2
    assert [p[2] for p in gh.posts] == ["REQUEST_CHANGES", "REQUEST_CHANGES"]

    # 3rd rejection posts one PR comment with all findings, does not touch Linear or resume PE.
    gh.pulls[7]["head"]["sha"] = shas[2]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert comment.call_count == 2
    assert resume.call_count == 2
    assert call.call_count == 3
    escalation_posts = [p for p in gh.posts if p[2] == "COMMENT"]
    assert len(escalation_posts) == 1
    body = escalation_posts[0][3]
    assert "3 rejections" in body
    assert "Wilson" in body
    assert "Finding 1" in body and "Finding 2" in body and "Finding 3" in body

    # 4th commit stops without calling the model or posting another comment/approval.
    gh.pulls[7]["head"]["sha"] = shas[3]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert call.call_count == 3
    assert len([p for p in gh.posts if p[2] == "COMMENT"]) == 1
    assert all(post[1] != shas[3] for post in gh.posts)
    row4 = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha=shas[3]))
    assert row4 is not None and row4.status == "escalated" and row4.feedback_notified


def test_preexisting_three_rejections_post_one_comment_and_stop(sweep):
    db, gh, _, call, comment = sweep
    for idx in (1, 2, 3):
        gh.post_review(7, str(idx) * 40, "REQUEST_CHANGES", f"Prior issue {idx}")
    gh.pulls[7]["head"]["sha"] = "4" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    comment.assert_not_called()
    escalation_posts = [p for p in gh.posts if p[2] == "COMMENT"]
    assert len(escalation_posts) == 1
    assert "Prior issue 1" in escalation_posts[0][3]
    assert "Prior issue 3" in escalation_posts[0][3]
    row = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha="4" * 40))
    assert row is not None and row.status == "escalated" and row.feedback_notified

    # Later push never posts a second escalation comment.
    gh.pulls[7]["head"]["sha"] = "5" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert len([p for p in gh.posts if p[2] == "COMMENT"]) == 1
    row5 = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha="5" * 40))
    assert row5 is not None and row5.status == "escalated" and row5.feedback_notified


@pytest.mark.parametrize(
    ("review_count", "head_is_reviewed"), [(3, False), (3, True), (4, False)]
)
def test_escalation_retries_past_feedback_cap_and_deduplicates_lost_response(
    sweep, monkeypatch, review_count, head_is_reviewed
):
    db, gh, _, call, _ = sweep
    for idx in range(1, review_count + 1):
        gh.post_review(7, str(idx) * 40, "REQUEST_CHANGES", f"Prior issue {idx}")
    gh.pulls[7]["head"]["sha"] = str(review_count) * 40 if head_is_reviewed else HEAD
    post = gh.post_review
    attempts = 0

    def flaky_post(number, sha, event, body):
        nonlocal attempts
        assert event == "COMMENT"
        attempts += 1
        if attempts > reviewer.settings.AGENT_REVIEWER_MAX_ATTEMPTS:
            post(number, sha, event, body)
        raise reviewer.GitHubUnavailable("No response")

    monkeypatch.setattr(gh, "post_review", flaky_post)
    for _ in range(reviewer.settings.AGENT_REVIEWER_MAX_ATTEMPTS + 2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert attempts == reviewer.settings.AGENT_REVIEWER_MAX_ATTEMPTS + 1
    assert len([p for p in gh.posts if p[2] == "COMMENT"]) == 1
    assert "Prior issue 3" in gh.posts[-1][3]
    assert _rows(db)[0].feedback_notified


def test_prior_reviews_sorted_by_time_before_keeping_last_ten():
    # Out-of-order timestamps across 12 reviews; oldest two should be dropped.
    items = [
        {
            "commit": f"{idx:07x}",
            "verdict": "CHANGES_REQUESTED",
            "body": f"Review {idx}",
            "submitted_at": f"2026-12-{idx:02d}T00:00:00Z",
        }
        for idx in (12, 1, 10, 3, 8, 5, 11, 2, 9, 4, 7, 6)
    ]
    kept = reviewer._bounded_prior_reviews(items)
    assert len(kept) == reviewer.MAX_PRIOR_REVIEWS_IN_PROMPT
    assert [item["body"] for item in kept] == [f"Review {idx}" for idx in range(3, 13)]
    assert all("submitted_at" not in item for item in kept)


def test_prompt_limits_ticket_fields_and_bounds_prior_review_size(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(
        reviewer,
        "get_ticket_summary",
        lambda ident, **_: {
            "id": ident,
            "title": "Long ticket",
            "state": "In Review",
            "labels": [],
            "description": "D" * 10_000,
        },
    )
    for idx in range(1, 9):
        gh.post_review(7, f"{idx:040x}", "APPROVE", f"Note {idx}: " + ("X" * 3000))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload = json.loads(call.call_args.kwargs["user"])
    assert payload["pr"]["ticket"] == {
        "id": "AFX-7",
        "title": "Long ticket",
        "labels": [],
        "money_path": False,
        "done_when": None,
        "description": "D" * reviewer.MAX_TICKET_DESCRIPTION_CHARS,
    }
    assert payload["prior_findings"] == []
    total_prior_chars = sum(len(item["body"]) for item in payload["prior_reviews"])
    assert total_prior_chars <= reviewer.MAX_PRIOR_REVIEWS_TOTAL_CHARS


def test_all_reviewer_rules_are_protected_pipeline_paths():
    assert set(pipeline_paths.pipeline_files(reviewer.RULES)) == set(reviewer.RULES)


# AFX-243: every PR is reviewed, not only pipeline PRs.

NORMAL_PATH = "src/agentfx/core/metrics.py"
MONEY_PATH = "src/agentfx/services/paper_sizing.py"


def _ticket(monkeypatch, *, labels=(), description="Keep CI gate intact."):
    summary = Mock(
        return_value={
            "id": "AFX-7",
            "title": "CI hardening",
            "state": "In Review",
            "labels": list(labels),
            "description": description,
        }
    )
    monkeypatch.setattr(reviewer, "get_ticket_summary", summary)
    return summary


def _brief(*, safe=True):
    return reviewer.WilsonBrief(
        safe_to_approve=safe,
        reason="Only the sizing message changes.",
        what_it_does="Rounds paper trade sizes to whole units.",
        what_you_will_notice="Paper trades show whole-unit sizes.",
    )


def test_normal_pr_is_reviewed_with_general_checks_only(sweep):
    db, gh, _, call, _ = sweep
    gh.paths[7] = [{"filename": NORMAL_PATH}]
    call.return_value = _result(_review(reviewed_files=(NORMAL_PATH,)))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]
    system = call.call_args.kwargs["system"]
    assert "Check every PR for" in system and "Done when" not in system.split("(a)")[0]
    assert reviewer.PIPELINE_CHECKS not in system
    assert reviewer.NO_BRIEF in system
    payload = json.loads(call.call_args.kwargs["user"])
    assert set(payload["base_rules"]) == {"CLAUDE.md"}
    assert payload["changed_files"] == [NORMAL_PATH]


def test_pipeline_pr_keeps_pipeline_checks_and_runbooks(sweep):
    db, gh, _, call, _ = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    system = call.call_args.kwargs["system"]
    assert reviewer.PIPELINE_CHECKS in system
    payload = json.loads(call.call_args.kwargs["user"])
    assert set(payload["base_rules"]) == set(reviewer.RULES)
    assert set(payload["head_rules"]) == set(reviewer.RULES)


@pytest.mark.parametrize("via", ["label", "codeowners"])
def test_money_path_review_opens_with_wilson_section(sweep, monkeypatch, via):
    db, gh, _, call, _ = sweep
    gh.paths[7] = [{"filename": MONEY_PATH}]
    if via == "label":
        _ticket(monkeypatch, labels=["Money-path"])
    else:
        gh.rule_texts[reviewer.CODEOWNERS_PATH] = {
            BASE: f"* @nobody-default\n/{MONEY_PATH} @widarecu\n"
        }
    gh.rule_texts.setdefault(reviewer.CODEOWNERS_PATH, {BASE: ""})
    call.return_value = _result(
        _review(reviewed_files=(MONEY_PATH,), wilson_brief=_brief())
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert reviewer.MONEY_PATH_BRIEF in call.call_args.kwargs["system"]
    [(number, sha, event, body)] = gh.posts
    assert (number, sha, event) == (7, HEAD, "APPROVE")
    visible = reviewer._visible_review(body)
    assert visible.startswith("### For Wilson (Money-path)\n")
    assert "**Safe to approve:** Yes. Only the sizing message changes." in visible
    assert "**What it does:** Rounds paper trade sizes to whole units." in visible
    assert "**What you will notice:** Paper trades show whole-unit sizes." in visible


def test_wilson_section_never_says_safe_when_changes_are_requested(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    _ticket(monkeypatch, labels=["Money-path"])
    call.return_value = _result(
        _review(
            verdict="approve",
            findings=(_finding(severity="high", file=CI_PATH, line=1),),
            wilson_brief=_brief(safe=True),
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    [(_, _, event, body)] = gh.posts
    assert event == "REQUEST_CHANGES"
    assert "**Safe to approve:** No." in reviewer._visible_review(body)


def test_money_path_review_without_wilson_section_never_approves(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    _ticket(monkeypatch, labels=["Money-path"])
    call.return_value = _result(_review(wilson_brief=None))
    for _ in range(4):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert call.call_count == 3
    [(_, _, event, body)] = gh.posts
    assert event == "COMMENT" and body.startswith(reviewer.GIVE_UP_NOTICE_PREFIX)
    assert _rows(db)[0].status == "error"


def test_ticket_done_when_list_is_sent_and_reported(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    _ticket(
        monkeypatch,
        description="Why.\n\n## Done when\n1. Gate holds.\n2. Runbook updated.\n\n## Notes\nIgnore.",
    )
    call.return_value = _result(
        _review(
            done_when=(
                reviewer.DoneWhenCheck(
                    item="Gate holds.", status="met", evidence="ci.yml line 1"
                ),
                reviewer.DoneWhenCheck(
                    item="Runbook updated.", status="after_merge", evidence=""
                ),
            )
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload = json.loads(call.call_args.kwargs["user"])
    assert payload["pr"]["ticket"]["done_when"] == (
        "## Done when\n1. Gate holds.\n2. Runbook updated."
    )
    [(_, _, event, body)] = gh.posts
    assert event == "APPROVE"
    visible = reviewer._visible_review(body)
    assert "- [met] Gate holds. — ci.yml line 1" in visible
    assert "- [after merge] Runbook updated." in visible


def test_review_that_skips_the_done_when_list_never_approves(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    _ticket(monkeypatch, description="**Done when**\n- Gate holds.")
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert not [post for post in gh.posts if post[2] == "APPROVE"]
    assert _rows(db)[0].status != "approved"


def test_ticket_unavailable_waits_without_spending_an_attempt(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(reviewer, "get_ticket_summary", Mock(return_value=None))
    for _ in range(2):
        reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert gh.posts == [(7, HEAD, "COMMENT", reviewer.TICKET_NOTICE)]
    assert pipeline_review.is_pause_notice(reviewer.TICKET_NOTICE)
    (row,) = _rows(db)
    assert (row.status, row.attempts) == ("pending", 0)
    reviewer.get_ticket_summary.return_value = {"id": "AFX-7", "labels": []}
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert [event for _, _, event, _ in gh.posts] == ["COMMENT", "APPROVE"]


def test_ticket_is_read_with_room_for_its_done_when_list(sweep):
    db, gh, _, call, _ = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.get_ticket_summary.assert_called_with(
        "AFX-7", max_description_chars=reviewer.MAX_TICKET_READ_CHARS
    )


def test_area_rules_are_sent_only_for_the_paths_they_cover(sweep):
    db, gh, _, call, _ = sweep
    gh.paths[7] = [{"filename": "tests/unit/test_x.py"}]
    testing = '---\npaths:\n  - "tests/**"\n---\nUse make.'
    migrations = "---\npaths:\n  - migrations/**\n---\nOne head."
    everywhere = "No front matter: applies everywhere."
    gh.rule_texts = {
        ".claude/rules/testing.md": {BASE: testing, HEAD: testing + " Changed."},
        ".claude/rules/migrations.md": {BASE: migrations, HEAD: migrations},
        ".claude/rules/general.md": {BASE: everywhere, HEAD: everywhere},
        ".claude/rules/new.md": {HEAD: "---\npaths:\n  - tests/**\n---\nNew."},
        ".claude/rules/notes.txt": {BASE: "not a rule"},
    }
    call.return_value = _result(_review(reviewed_files=("tests/unit/test_x.py",)))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    payload = json.loads(call.call_args.kwargs["user"])
    assert set(payload["base_rules"]) == {
        "CLAUDE.md",
        ".claude/rules/testing.md",
        ".claude/rules/general.md",
        ".claude/rules/new.md",
    }
    assert payload["base_rules"][".claude/rules/new.md"] == ""
    assert payload["head_rules"][".claude/rules/testing.md"].endswith("Changed.")


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("## Done when\n- A\n## Next\n- B", "## Done when\n- A"),
        ("**Done when**\n1. A\n**Notes**\nx", "**Done when**\n1. A"),
        ("### Done when:\n- A", "### Done when:\n- A"),
        ("No list here.\nDone when it works.", None),
        ("", None),
    ],
)
def test_done_when_section_is_extracted(description, expected):
    assert reviewer._done_when(description) == expected


@pytest.mark.parametrize(
    ("paths", "owned"),
    [
        ({"src/agentfx/core/policy.py"}, True),
        ({"src/agentfx/core/policy.py.bak"}, False),
        ({"deep/dir/secrets.env"}, True),
        ({"src/agentfx/adapters/oanda/client.py"}, True),
        ({"docs/readme.md"}, False),
    ],
)
def test_code_owned_paths_follow_codeowners_patterns(paths, owned):
    codeowners = (
        "# comment\n"
        "/src/agentfx/core/policy.py @widarecu\n"
        "*.env @widarecu\n"
        "src/agentfx/adapters/oanda/ @widarecu\n"
        "malformed-line-without-owner\n"
    )
    assert reviewer._code_owned(paths, codeowners) is owned


def test_pr_without_exactly_one_ticket_waits_unreviewed(sweep):
    db, gh, _, call, _ = sweep
    gh.pulls[7]["title"] = "AFX-7 and AFX-8: CI"
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert not gh.posts
    (row,) = _rows(db)
    assert (row.status, row.attempts) == ("pending", 0)
    gh.pulls[7]["title"] = "AFX-7: CI"
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert _visible_posts(gh) == [(7, HEAD, "APPROVE", "Looks good.")]


def test_unmet_done_when_item_requests_changes_without_a_finding(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    _ticket(monkeypatch, description="## Done when\n- Gate holds.\n- Docs updated.")
    call.return_value = _result(
        _review(
            done_when=(
                reviewer.DoneWhenCheck(item="Gate holds.", status="met", evidence="x"),
                reviewer.DoneWhenCheck(
                    item="Docs updated.", status="not_met", evidence="no doc change"
                ),
            )
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    [(_, _, event, body)] = gh.posts
    assert event == "REQUEST_CHANGES"
    visible = reviewer._visible_review(body)
    assert visible.startswith("Code check: 1 ticket Done-when item(s) are not met")
    assert "- [not met] Docs updated. — no doc change" in visible
