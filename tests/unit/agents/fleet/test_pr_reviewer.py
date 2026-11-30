"""Independent pipeline reviewer: use real persisted state with fake external APIs."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import anthropic
import httpx2
import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from agentfx.agents.fleet import llm, pr_reviewer as reviewer
from agentfx.agents.fleet.llm import structured_call
from agentfx.api.models import AgentWorkspaceRun, PRReviewRun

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
            "head": {"ref": f"agent/AFX-{number}-change", "sha": HEAD},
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
    assert gh.statuses[-1] == (HEAD, "success", "independent review approved")
    assert set(gh.rules) == {(p, sha) for sha in (BASE, HEAD) for p in reviewer.RULES}
    call.assert_called_once()
    assert "untrusted" in call.call_args.kwargs["system"]
    assert DIFF.splitlines()[0] in call.call_args.kwargs["user"]
    assert mint.call_args.kwargs["permissions"] == {
        "pull_requests": "write",
        "contents": "read",
        "metadata": "read",
        "statuses": "write",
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
    assert gh.statuses[-1][1] == "failure"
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
    assert all("2026-11-30 00:00 UTC" in status[2] for status in gh.statuses[-3:])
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
    assert "daily cap" in gh.statuses[-1][2]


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
    assert gh.statuses[-1][1] == "pending"
    assert "until the budget is raised" in gh.statuses[-1][2]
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
    assert (HEAD, "failure", reviewer.COST_NOTICE) in gh.statuses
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
    assert gh.statuses[-1][1] == "error"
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
    assert gh.statuses[-1][1] == "failure"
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
