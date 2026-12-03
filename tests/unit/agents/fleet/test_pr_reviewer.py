"""Independent pipeline reviewer: use real persisted state with fake external APIs."""

import json
from datetime import UTC, datetime, timedelta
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
from agentfx.integrations import pipeline_paths

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
HEAD = "1" * 40
NEW = "2" * 40
BASE = "3" * 40
BOT = "agentfx-reviewer[bot]"
DIFF = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+test change"


class FakeGitHub:
    def __init__(self):
        self.pulls = {}
        self.paths = {}
        self.pr_reviews = {}
        self.statuses = []
        self.posts = []
        self.rules = []
        self.diff = Mock(return_value=DIFF)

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
        return f"rules for {sha}"

    def status(self, sha, state, message):
        self.statuses.append((sha, state, message))

    def post_review(self, number, sha, event, body):
        self.posts.append((number, sha, event, body))
        self.pr_reviews[number].append(
            {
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


def _result(output=None, *, cost=0.2, reason=None):
    return llm.LLMCallResult(output, "", "claude-haiku-4-5", 100, 200, 0, cost, reason)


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
    call = Mock(
        return_value=_result(
            reviewer.Review(verdict="approve", summary="Looks good.", findings=[])
        )
    )
    monkeypatch.setattr(llm, "structured_call", call)
    comment = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "post_ticket_comment", comment)
    block = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "block_ticket", block)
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


def _opus_stream(request):
    body = json.loads(request.content)
    assert body["model"] == "claude-opus-5"
    assert body["output_config"]["format"]["type"] == "json_schema"
    max_tokens = body["max_tokens"]
    thinking_tokens = 4096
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
    if complete:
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
                        "text": json.dumps(
                            {
                                "verdict": "approve",
                                "summary": "Looks good.",
                                "findings": [],
                            }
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
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MODEL", "claude-opus-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    http_client = httpx2.Client(transport=httpx2.MockTransport(_opus_stream))
    with anthropic.Anthropic(api_key="fake-key", http_client=http_client) as client:
        monkeypatch.setattr(llm.anthropic, "Anthropic", Mock(return_value=client))
        monkeypatch.setattr(llm, "structured_call", structured_call)
        reviewer.poll_pipeline_reviews(db, now=NOW)

    assert gh.posts == [(7, HEAD, "APPROVE", "Looks good.")]
    (row,) = _rows(db)
    assert (row.status, row.attempts) == ("approved", 1)
    assert "could not extract Review" not in caplog.text


def test_approval_is_pinned_and_idempotent(sweep):
    db, gh, mint, call, comment = sweep
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts == [(7, HEAD, "APPROVE", "Looks good.")]
    assert not gh.statuses
    assert set(gh.rules) == {(p, sha) for sha in (BASE, HEAD) for p in reviewer.RULES}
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


def test_preexisting_verdict_draft_self_and_unrelated_prs_skip_model(sweep):
    db, gh, _, call, _ = sweep
    gh.post_review(7, HEAD, "APPROVE", "before restart")
    gh.add(8, draft=True)
    gh.add(9, user={"login": BOT.upper()})
    gh.add(10)
    gh.paths[10] = [{"filename": "docs/other.md"}]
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
        reviewer.Review(
            verdict="request_changes",
            summary="Gate is weakened.",
            findings=[
                reviewer.Finding(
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
        reviewer.Review(verdict="request_changes", summary="Fix the gate.", findings=[])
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
    assert not gh.posts
    resume.assert_not_called()

    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 2)
    _request_changes(call)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert row.pause_notified and row.feedback_notified
    assert gh.posts == [(7, HEAD, "REQUEST_CHANGES", "Fix the gate.")]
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
    assert not gh.posts
    call.return_value = _result(
        reviewer.Review(verdict="approve", summary="Okay", findings=[])
    )
    reviewer.poll_pipeline_reviews(db, now=NOW + timedelta(days=1))
    assert len(gh.posts) == 3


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
    assert [r.status for r in _rows(db)] == ["approved", "paused"]
    assert _rows(db)[1].pause_day == NOW.date()
    call.assert_called_once()
    comment.assert_called_once()
    assert "daily cap" in comment.call_args.args[1]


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
    assert not gh.posts
    call.assert_not_called()
    comment.assert_called_once()

    monkeypatch.setattr(reviewer.settings, setting, restored)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert row.pause_day is None
    assert gh.posts == [(7, HEAD, "APPROVE", "Looks good.")]


def test_unaffordable_review_gets_comment_without_pausing_queue(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    gh.add(8, head={"ref": "agent/AFX-8-change", "sha": NEW})
    monkeypatch.setattr(reviewer.settings, "AGENT_REVIEWER_MAX_USD_PER_DAY", 0.2)
    monkeypatch.setattr(llm, "estimate_max_call_cost", Mock(side_effect=[0.3, 0.1]))
    reviewer.poll_pipeline_reviews(db, now=NOW)
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_called_once()
    assert gh.posts == [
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
    assert not gh.posts
    assert call.call_count == 3
    assert _rows(db)[0].status == "error"
    comment.assert_called_once()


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
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert gh.posts == [(7, HEAD, "COMMENT", reviewer.DIFF_NOTICE)]
    assert _rows(db)[0].status == "skipped_too_large"


def test_moved_head_discards_model_result_and_reviews_new_head(sweep):
    db, gh, _, call, _ = sweep

    def advance(**_):
        gh.pulls[7]["head"]["sha"] = NEW
        return _result(
            reviewer.Review(verdict="approve", summary="Looks good.", findings=[])
        )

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
    call.side_effect = [
        _result(
            reviewer.Review(
                verdict="request_changes",
                summary="Gate weakened.",
                findings=[
                    reviewer.Finding(
                        file=".github/workflows/ci.yml",
                        line=12,
                        severity="high",
                        problem="Missing required check",
                        fix="Restore check",
                    )
                ],
            )
        ),
        _result(reviewer.Review(verdict="approve", summary="Fixed.", findings=[])),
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


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_approval_with_high_or_critical_finding_is_refused(sweep, severity):
    db, gh, _, call, comment = sweep
    call.return_value = _result(
        reviewer.Review(
            verdict="approve",
            summary="Mostly looks fine.",
            findings=[
                reviewer.Finding(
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
    assert reviewer.SEVERITY_OVERRIDE_NOTE in gh.posts[0][3]
    assert "Bypass allows unreviewed merge" in gh.posts[0][3]
    assert _rows(db)[0].status == "changes_requested"
    comment.assert_called_once()


@pytest.mark.parametrize("severity", ["low", "medium"])
def test_approval_with_low_or_medium_finding_still_approves(sweep, severity):
    db, gh, _, call, _ = sweep
    call.return_value = _result(
        reviewer.Review(
            verdict="approve",
            summary="Acceptable with minor note.",
            findings=[
                reviewer.Finding(
                    file="scripts/pr_policy.py",
                    line=10,
                    severity=severity,
                    problem="Minor naming nit",
                    fix="Rename variable",
                )
            ],
        )
    )
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert gh.posts[0][:3] == (7, HEAD, "APPROVE")
    assert _rows(db)[0].status == "approved"


def test_invalid_severity_is_rejected_by_schema():
    with pytest.raises(ValidationError):
        reviewer.Finding(
            file="scripts/pr_policy.py",
            line=1,
            severity="blocker",  # type: ignore[arg-type]
            problem="Bad",
            fix="Fix",
        )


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
    assert gh.posts == [(7, HEAD, "APPROVE", "Looks good.")]


def test_three_rejections_stop_reviewer_and_block_ticket_with_findings(
    sweep, monkeypatch
):
    db, gh, _, call, comment = sweep
    block = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "block_ticket", block)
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
    call.side_effect = [
        _result(
            reviewer.Review(
                verdict="request_changes",
                summary=f"Rejection {i}",
                findings=[
                    reviewer.Finding(
                        file=".github/workflows/ci.yml",
                        line=i,
                        severity="high",
                        problem=f"Finding {i}",
                        fix=f"Fix {i}",
                    )
                ],
            )
        )
        for i in (1, 2, 3)
    ]

    for sha in shas[:2]:
        gh.pulls[7]["head"]["sha"] = sha
        reviewer.poll_pipeline_reviews(db, now=NOW)
    assert block.call_count == 0
    assert comment.call_count == 2
    assert resume.call_count == 2

    # 3rd rejection blocks the ticket with all findings and does not resume PE.
    gh.pulls[7]["head"]["sha"] = shas[2]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    block.assert_called_once()
    assert block.call_args.args[0] == "AFX-7"
    body = block.call_args.args[1]
    assert "Finding 1" in body and "Finding 2" in body and "Finding 3" in body
    assert resume.call_count == 2
    assert call.call_count == 3

    # 4th commit stops without calling the model, posting an approval, or re-blocking.
    gh.pulls[7]["head"]["sha"] = shas[3]
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert call.call_count == 3
    assert block.call_count == 1
    assert all(post[1] != shas[3] for post in gh.posts)
    row4 = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha=shas[3]))
    assert row4 is not None and row4.status == "escalated" and row4.feedback_notified


def test_preexisting_three_rejections_block_immediately_without_calling_model(
    sweep, monkeypatch
):
    db, gh, _, call, _ = sweep
    block = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "block_ticket", block)
    for idx in (1, 2, 3):
        gh.post_review(7, str(idx) * 40, "REQUEST_CHANGES", f"Prior issue {idx}")
    gh.pulls[7]["head"]["sha"] = "4" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    block.assert_called_once()
    assert "Prior issue 1" in block.call_args.args[1]
    assert "Prior issue 3" in block.call_args.args[1]
    row = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha="4" * 40))
    assert row is not None and row.status == "escalated"


def test_escalation_is_one_shot_and_subsequent_commits_do_not_reblock(
    sweep, monkeypatch
):
    db, gh, _, call, _ = sweep
    block = MagicMock(return_value=True)
    monkeypatch.setattr(reviewer, "block_ticket", block)
    for idx in (1, 2, 3):
        gh.post_review(7, str(idx) * 40, "REQUEST_CHANGES", f"Prior issue {idx}")
    gh.pulls[7]["head"]["sha"] = "4" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    assert block.call_count == 1
    gh.pulls[7]["head"]["sha"] = "5" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    assert block.call_count == 1
    row = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha="5" * 40))
    assert row is not None and row.status == "escalated" and row.feedback_notified


def test_fork_pr_escalation_does_not_block_linear_ticket(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    block = Mock(return_value=True)
    monkeypatch.setattr(reviewer, "block_ticket", block)
    gh.pulls[7]["head"]["repo"] = {"full_name": "outsider/agentfx"}
    for idx in (1, 2, 3):
        gh.post_review(7, str(idx) * 40, "REQUEST_CHANGES", f"Prior issue {idx}")
    gh.pulls[7]["head"]["sha"] = "4" * 40
    reviewer.poll_pipeline_reviews(db, now=NOW)
    call.assert_not_called()
    block.assert_not_called()
    row = db.scalar(select(PRReviewRun).filter_by(pr_number=7, head_sha="4" * 40))
    assert row is not None and row.status == "escalated"


def test_prompt_bounds_ticket_and_prior_review_size(sweep, monkeypatch):
    db, gh, _, call, _ = sweep
    monkeypatch.setattr(
        reviewer,
        "get_ticket_summary",
        lambda ident: {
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
    assert (
        len(payload["pr"]["ticket"]["description"]) <= reviewer.MAX_TICKET_PROMPT_CHARS
    )
    total_prior_chars = sum(len(item["body"]) for item in payload["prior_reviews"])
    assert total_prior_chars <= reviewer.MAX_PRIOR_REVIEWS_TOTAL_CHARS


def test_all_reviewer_rules_are_protected_pipeline_paths():
    assert set(pipeline_paths.pipeline_files(reviewer.RULES)) == set(reviewer.RULES)
