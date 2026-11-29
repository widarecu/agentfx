"""Unit tests for AFX-183: every PE session reports through one Linear
agent session, start to finish (scan creation, closing activities,
fallback on activity failure, waiting elicitation, prompted resume,
PE follow-up finding filing, and bounded CI failure retries)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentfx.agents.fleet import (
    linear_webhook_dispatch,
    pe_workspace,
    platform_engineer,
)
from agentfx.agents.fleet.linear_pe_queue import ReadyIssue
from agentfx.agents.fleet.pe_workspace import (
    PrCiStatus,
    WorkspaceDispatchResult,
)
from agentfx.api.core.config import settings
from agentfx.api.core.database import Base
from agentfx.api.models.agent_workspace_run import (
    AgentWorkspaceRun,
    AgentWorkspaceRunStatus,
)
from agentfx.integrations import linear_agent_api, linear_client

BRANCH = "agent/afx-183-linear-lifecycle"
PR_URL = "https://github.com/widarecu/agentfx/pull/412"
LINEAR_SESSION_ID = "lin-sess-183-uuid"
PROVIDER_SESSION_ID = "sess_managed_183"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    yield session
    session.close()


def _seed_run(
    db,
    *,
    status: AgentWorkspaceRunStatus = AgentWorkspaceRunStatus.RUNNING,
    linear_session_id: str | None = LINEAR_SESSION_ID,
    pr_url: str | None = None,
    pr_number: int | None = None,
    ci_fix_attempts: int = 0,
    last_ci_failure_sha: str | None = None,
    ci_watch_done: bool = False,
    started_at: datetime | None = None,
) -> AgentWorkspaceRun:
    now = started_at or datetime.now(UTC)
    row = AgentWorkspaceRun(
        pe_proposal_decision_key="afx-183-key",
        linear_issue_identifier="AFX-183",
        adapter="managed_agents",
        status=status,
        target_branch="main",
        agent_branch=BRANCH,
        provider_run_id=PROVIDER_SESSION_ID,
        linear_agent_session_id=linear_session_id,
        pr_url=pr_url,
        pr_number=pr_number,
        ci_fix_attempts=ci_fix_attempts,
        last_ci_failure_sha=last_ci_failure_sha,
        ci_watch_done=ci_watch_done,
        started_at=now,
        created_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _fake_client(monkeypatch, *, status="idle", events=None, archived_at=None):
    client = MagicMock()
    client.beta.sessions.retrieve.return_value = SimpleNamespace(
        id=PROVIDER_SESSION_ID,
        status=status,
        archived_at=archived_at,
        usage=SimpleNamespace(input_tokens=100, output_tokens=50),
    )
    client.beta.sessions.events.list.return_value = SimpleNamespace(
        data=list(reversed(events or []))
    )
    client.beta.sessions.events.send.return_value = SimpleNamespace(id="ev_1")
    client.beta.sessions.archive.return_value = SimpleNamespace(id=PROVIDER_SESSION_ID)
    client.beta.sessions.cancel.return_value = SimpleNamespace(id=PROVIDER_SESSION_ID)
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: client)
    return client


def _ev_running():
    return SimpleNamespace(type="session.status_running")


def _ev_idle(stop_type: str):
    return SimpleNamespace(
        type="session.status_idle", stop_reason=SimpleNamespace(type=stop_type)
    )


def _ev_said(text: str):
    return SimpleNamespace(
        type="agent.message", content=[SimpleNamespace(type="text", text=text)]
    )


def _ev_error(error_type: str, message: str, retry_status: str = "terminal"):
    return SimpleNamespace(
        type="session.error",
        error=SimpleNamespace(
            type=error_type,
            message=message,
            retry_status=SimpleNamespace(type=retry_status),
        ),
    )


# ─────────────────────────────────────────────────────────────────────
# 1. linear_agent_api extensions
# ─────────────────────────────────────────────────────────────────────


class TestLinearAgentApiExtensions:
    def test_create_agent_session_on_issue_happy_path(self, monkeypatch):
        monkeypatch.setattr(
            linear_agent_api, "get_app_token", lambda force_refresh=False: ("tok", "")
        )
        captured = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            captured["json"] = json
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "data": {
                    "agentSessionCreateOnIssue": {
                        "success": True,
                        "agentSession": {"id": "sess-new-1"},
                    }
                }
            }
            return resp

        monkeypatch.setattr(linear_agent_api.requests, "post", fake_post)
        sid, err = linear_agent_api.create_agent_session_on_issue(
            "issue-uuid-1",
            external_urls=[
                {
                    "label": "Managed Agents session",
                    "url": linear_agent_api.managed_session_url("sess_abc"),
                }
            ],
        )
        assert sid == "sess-new-1"
        assert err == ""
        assert captured["json"]["variables"]["input"]["issueId"] == "issue-uuid-1"
        assert (
            captured["json"]["variables"]["input"]["externalUrls"][0]["url"]
            == "https://platform.claude.com/managed-agents/sessions/sess_abc"
        )

    def test_update_agent_session_urls_happy_path(self, monkeypatch):
        monkeypatch.setattr(
            linear_agent_api, "get_app_token", lambda force_refresh=False: ("tok", "")
        )
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "data": {
                "agentSessionUpdate": {"success": True, "agentSession": {"id": "s1"}}
            }
        }
        monkeypatch.setattr(linear_agent_api.requests, "post", lambda *a, **kw: resp)
        ok, err = linear_agent_api.update_agent_session_urls(
            "s1", added_external_urls=[{"label": "PR #412", "url": PR_URL}]
        )
        assert ok is True
        assert err == ""

    def test_emit_elicitation_and_action(self, monkeypatch):
        calls = []

        def fake_emit(**kwargs):
            calls.append(kwargs)
            return True, ""

        monkeypatch.setattr(linear_agent_api, "emit_agent_activity", fake_emit)
        ok1, _ = linear_agent_api.emit_elicitation("s1", "Should we drop X?")
        ok2, _ = linear_agent_api.emit_action(
            "s1", action="Pushed branch", parameter=BRANCH, result="ok"
        )
        assert ok1 is True and ok2 is True
        assert calls[0]["content_type"] == "elicitation"
        assert calls[0]["body"] == "Should we drop X?"
        assert calls[1]["content_type"] == "action"
        assert calls[1]["content"] == {
            "type": "action",
            "action": "Pushed branch",
            "parameter": BRANCH,
            "result": "ok",
        }


# ─────────────────────────────────────────────────────────────────────
# 2. PE follow-up finding parsing and filing
# ─────────────────────────────────────────────────────────────────────


class TestPeFollowupFindings:
    def test_parse_followup_findings_extracts_structured_items(self):
        msg = (
            "Implemented the requested change and opened PR #412.\n\n"
            "## Follow-up findings\n"
            "- **Title:** Retry gate ignores aborted runs\n"
            "- **Type:** Bug\n"
            "- **Area:** Agent fleet\n"
            "- **Risk:** Normal\n"
            "- **Details:** Saw aborted rows skipped in the 7-day window.\n\n"
            "- **Title:** Add missing index on webhook delivery id\n"
            "- **Type:** Improvement\n"
            "- **Details:** Lookups scan the table.\n"
        )
        specs = linear_client.parse_followup_findings(msg, source_issue="AFX-183")
        assert len(specs) == 2
        assert specs[0].title == "Retry gate ignores aborted runs"
        assert specs[0].type_label == "Bug"
        assert specs[0].source_label == "PE agent"
        assert "AFX-183" in specs[0].body
        assert specs[1].title == "Add missing index on webhook delivery id"
        assert specs[1].area_label == "Agent fleet"

    def test_file_followup_findings_uses_pe_actor(self, monkeypatch):
        filed = []

        def fake_file_finding(spec, *, now=None, actor="qa"):
            filed.append((spec, actor))
            return linear_client.FilingResult(
                filed=True, action="created", identifier="AFX-999"
            )

        monkeypatch.setattr(linear_client, "file_finding", fake_file_finding)
        msg = (
            "Done.\n\n## Follow-up findings\n"
            "- **Title:** Clean up stale helper\n"
            "- **Details:** Unused since AFX-182.\n"
        )
        results = linear_client.file_followup_findings(msg, source_issue="AFX-183")
        assert len(results) == 1
        assert results[0].identifier == "AFX-999"
        assert filed[0][1] == "pe"


# ─────────────────────────────────────────────────────────────────────
# 3. Scan-started Linear agent session creation
# ─────────────────────────────────────────────────────────────────────


class TestScanStartedAgentSession:
    def test_scan_creates_linear_agent_session_and_stores_id(self, db, monkeypatch):
        issue = ReadyIssue(
            id="issue-uuid-183",
            identifier="AFX-183",
            title="Report every PE session through one Linear agent session",
            description="Spec",
            url="https://linear.app/agentfx/issue/AFX-183",
            priority=2,
            labels=("Agent fleet",),
            created_at="2026-11-29T00:00:00Z",
        )
        monkeypatch.setattr(
            platform_engineer, "list_ready_dispatch_candidates", lambda limit: [issue]
        )
        monkeypatch.setattr(
            platform_engineer, "find_merged_pr", lambda ident, urls: None
        )
        monkeypatch.setattr(
            platform_engineer, "transition_to_in_progress", lambda *a, **kw: True
        )
        monkeypatch.setattr(pe_workspace, "sweep_stuck_runs", lambda db, now=None: 0)
        monkeypatch.setattr(
            pe_workspace,
            "check_budget_before_dispatch",
            lambda db, now=None, trigger=None: (True, ""),
        )

        class FakeAdapter:
            def dispatch(self, db, *, spec, now=None):
                row = _seed_run(db, linear_session_id=None)
                return WorkspaceDispatchResult(
                    accepted=True,
                    workspace_run_id=row.id,
                    provider_run_id=PROVIDER_SESSION_ID,
                    agent_branch=BRANCH,
                    reason="dispatched",
                )

        monkeypatch.setattr(pe_workspace, "resolve_adapter", lambda **kw: FakeAdapter())
        created_calls = []
        thought_calls = []
        monkeypatch.setattr(
            linear_agent_api,
            "create_agent_session_on_issue",
            lambda issue_id, external_urls=None: (
                created_calls.append((issue_id, external_urls)) or ("lin-scan-sess", "")
            ),
        )
        monkeypatch.setattr(
            linear_agent_api,
            "emit_thought",
            lambda sid, body: thought_calls.append((sid, body)) or (True, ""),
        )

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1
        assert len(created_calls) == 1
        assert created_calls[0][0] == "issue-uuid-183"
        assert created_calls[0][1][0]["url"] == linear_agent_api.managed_session_url(
            PROVIDER_SESSION_ID
        )
        row = db.query(AgentWorkspaceRun).one()
        assert row.linear_agent_session_id == "lin-scan-sess"
        assert len(thought_calls) == 1
        assert thought_calls[0][0] == "lin-scan-sess"


# ─────────────────────────────────────────────────────────────────────
# 4. Closing activities, fallback on failure, and waiting elicitation
# ─────────────────────────────────────────────────────────────────────


class TestClosingActivitiesAndElicitation:
    def test_pr_opened_emits_response_files_followups_and_defers_archive(
        self, db, monkeypatch
    ):
        _seed_run(db)
        final_msg = (
            "Opened PR #412 with unit tests.\n\n"
            "## Follow-up findings\n"
            "- **Title:** Tiny follow-up\n"
            "- **Details:** Observed during testing.\n"
        )
        client = _fake_client(
            monkeypatch,
            status="idle",
            events=[_ev_running(), _ev_said(final_msg), _ev_idle("end_turn")],
        )
        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(ok=True, url=PR_URL),
        )
        responses = []
        url_updates = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_response",
            lambda sid, body: responses.append((sid, body)) or (True, ""),
        )
        monkeypatch.setattr(
            linear_agent_api,
            "update_agent_session_urls",
            lambda sid, added_external_urls: (
                url_updates.append((sid, added_external_urls)) or (True, "")
            ),
        )
        monkeypatch.setattr(
            linear_client,
            "file_followup_findings",
            lambda msg, source_issue="", now=None: [
                linear_client.FilingResult(
                    filed=True, action="created", identifier="AFX-500"
                )
            ],
        )

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["pr_open"] == 1
        assert len(responses) == 1
        assert responses[0][0] == LINEAR_SESSION_ID
        assert PR_URL in responses[0][1]
        assert "AFX-500" in responses[0][1]
        assert len(url_updates) == 1
        client.beta.sessions.archive.assert_not_called()

    def test_completed_no_pr_emits_response_without_duplicate_comment(
        self, db, monkeypatch
    ):
        _seed_run(db)
        client = _fake_client(
            monkeypatch,
            status="idle",
            events=[
                _ev_running(),
                _ev_said("Already done on main."),
                _ev_idle("end_turn"),
            ],
        )
        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(ok=True, url=None),
        )
        responses = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_response",
            lambda sid, body: responses.append((sid, body)) or (True, ""),
        )
        hygiene_calls = []
        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.handle_stuck_session_failure",
            lambda ident, *, comment_body, escalate, post_comment=True: (
                hygiene_calls.append((ident, post_comment)) or True
            ),
        )

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["completed_no_pr"] == 1
        assert len(responses) == 1
        assert "Already done on main." in responses[0][1]
        assert hygiene_calls == [("AFX-183", False)]
        client.beta.sessions.archive.assert_called_once()

    def test_failed_emits_error_and_activity_failure_falls_back_to_comment(
        self, db, monkeypatch
    ):
        _seed_run(db)
        _fake_client(
            monkeypatch,
            status="idle",
            events=[_ev_running(), _ev_error("internal_error", "sandbox crashed")],
        )
        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(ok=True, url=None),
        )
        monkeypatch.setattr(
            linear_agent_api,
            "emit_error",
            lambda sid, body: (False, "http_500"),
        )
        hygiene_calls = []
        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.handle_stuck_session_failure",
            lambda ident, *, comment_body, escalate, post_comment=True: (
                hygiene_calls.append((ident, post_comment, comment_body)) or True
            ),
        )

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["failed"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert row.ended_at is not None
        assert len(hygiene_calls) == 1
        assert hygiene_calls[0][1] is True  # fell back to ordinary PE comment

    def test_reclaimed_sweeper_emits_error_without_duplicate_comment(
        self, db, monkeypatch
    ):
        old = datetime.now(UTC) - timedelta(hours=5)
        _seed_run(db, started_at=old)
        _fake_client(monkeypatch, status="running")
        errors = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_error",
            lambda sid, body: errors.append((sid, body)) or (True, ""),
        )
        hygiene_calls = []
        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.handle_stuck_session_failure",
            lambda ident, *, comment_body, escalate, post_comment=True: (
                hygiene_calls.append((ident, post_comment)) or True
            ),
        )

        reclaimed = pe_workspace.sweep_stuck_runs(db)
        assert reclaimed == 1
        assert len(errors) == 1
        assert errors[0][0] == LINEAR_SESSION_ID
        assert hygiene_calls == [("AFX-183", False)]

    def test_waiting_emits_elicitation_once_and_does_not_archive(self, db, monkeypatch):
        _seed_run(db)
        client = _fake_client(
            monkeypatch,
            status="idle",
            events=[
                _ev_running(),
                _ev_said("QUESTION: Should we keep the old endpoint?"),
                _ev_idle("requires_action"),
            ],
        )
        elicitations = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_elicitation",
            lambda sid, body: elicitations.append((sid, body)) or (True, ""),
        )

        pe_workspace.poll_running_dispatches(db)
        pe_workspace.poll_running_dispatches(db)
        assert len(elicitations) == 1
        assert "Should we keep the old endpoint?" in elicitations[0][1]
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.elicitation_sent_at is not None
        client.beta.sessions.archive.assert_not_called()


# ─────────────────────────────────────────────────────────────────────
# 5. Linear `prompted` webhook resume and non-resumable error
# ─────────────────────────────────────────────────────────────────────


class TestPromptedResume:
    def _prompted_payload(self, body: str = "Yes, keep the old endpoint.") -> dict:
        return {
            "type": "AgentSessionEvent",
            "action": "prompted",
            "agentSession": {
                "id": LINEAR_SESSION_ID,
                "issue": {
                    "id": "issue-uuid-183",
                    "identifier": "AFX-183",
                    "title": "Report every PE session through one Linear agent session",
                },
            },
            "agentActivity": {"content": {"type": "prompt", "body": body}},
        }

    def test_prompted_resumes_existing_idle_session(self, db, monkeypatch):
        row = _seed_run(db)
        row.elicitation_sent_at = datetime.now(UTC)
        db.commit()

        client = _fake_client(monkeypatch, status="idle", archived_at=None)
        monkeypatch.setattr(linear_webhook_dispatch, "SessionLocal", lambda: db)
        monkeypatch.setattr(db, "close", lambda: None)
        thoughts = []
        monkeypatch.setattr(
            linear_webhook_dispatch,
            "emit_thought",
            lambda sid, body: thoughts.append((sid, body)) or (True, ""),
        )

        handled, reason = linear_webhook_dispatch.dispatch_from_linear_webhook(
            delivery_id="deliv-1", payload=self._prompted_payload()
        )
        assert handled is True
        assert reason == "resumed"
        client.beta.sessions.events.send.assert_called_once()
        sent_events = client.beta.sessions.events.send.call_args.kwargs["events"]
        assert sent_events[0]["type"] == "user.message"
        assert "Yes, keep the old endpoint." in sent_events[0]["content"][0]["text"]
        db.refresh(row)
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.elicitation_sent_at is None
        assert len(thoughts) == 2

    def test_prompted_archived_session_explains_plainly_without_new_session(
        self, db, monkeypatch
    ):
        _seed_run(db)
        client = _fake_client(
            monkeypatch, status="idle", archived_at="2026-11-29T10:00:00Z"
        )
        monkeypatch.setattr(linear_webhook_dispatch, "SessionLocal", lambda: db)
        monkeypatch.setattr(db, "close", lambda: None)
        monkeypatch.setattr(
            linear_webhook_dispatch, "emit_thought", lambda sid, body: (True, "")
        )
        errors = []
        monkeypatch.setattr(
            linear_webhook_dispatch,
            "emit_error",
            lambda sid, body: errors.append((sid, body)) or (True, ""),
        )

        handled, reason = linear_webhook_dispatch.dispatch_from_linear_webhook(
            delivery_id="deliv-2", payload=self._prompted_payload()
        )
        assert handled is False
        assert reason.startswith("not_resumable:")
        assert len(errors) == 1
        assert "Cannot resume" in errors[0][1]
        assert "No second session" in errors[0][1]
        client.beta.sessions.create.assert_not_called()
        assert db.query(AgentWorkspaceRun).count() == 1


# ─────────────────────────────────────────────────────────────────────
# 6. Bounded `CI required` retry loop
# ─────────────────────────────────────────────────────────────────────


class TestBoundedCiRetryLoop:
    def _failed_ci(self, sha: str = "abc1234567890") -> PrCiStatus:
        return PrCiStatus(
            ok=True,
            ci_state="failed",
            head_sha=sha,
            pr_url=PR_URL,
            failed_checks=(
                {
                    "name": "backend-unit",
                    "conclusion": "failure",
                    "url": "https://github.com/widarecu/agentfx/actions/runs/1",
                    "output": "AssertionError in test_foo",
                },
            ),
        )

    def test_ci_pass_marks_done_and_archives_session(self, db, monkeypatch):
        row = _seed_run(
            db,
            status=AgentWorkspaceRunStatus.PR_OPEN,
            pr_url=PR_URL,
            pr_number=412,
            ci_fix_attempts=1,
        )
        client = _fake_client(monkeypatch, status="idle")
        finder = MagicMock()
        finder.inspect_pr_ci.return_value = PrCiStatus(
            ok=True, ci_state="passed", head_sha="deadbeef", pr_url=PR_URL
        )
        responses = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_response",
            lambda sid, body: responses.append((sid, body)) or (True, ""),
        )

        counts = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts["ci_passed"] == 1
        db.refresh(row)
        assert row.ci_watch_done is True
        client.beta.sessions.archive.assert_called_once()
        assert len(responses) == 1
        assert "green" in responses[0][1]

    @pytest.mark.parametrize(
        "scenario",
        [
            "pending",
            "approved",
            "changes_requested",
            "stale",
            "wrong_identity",
            "disabled",
            "non_pipeline",
            "review_lookup_failed",
            "closed",
            "aged_out",
        ],
    )
    def test_green_ci_waits_for_current_pipeline_approval(
        self, db, monkeypatch, scenario
    ):
        now = datetime.now(UTC)
        row = _seed_run(
            db,
            status=AgentWorkspaceRunStatus.PR_OPEN,
            pr_url=PR_URL,
            pr_number=412,
            started_at=now - timedelta(hours=25) if scenario == "aged_out" else now,
        )
        client = _fake_client(monkeypatch, status="idle")
        monkeypatch.setattr(settings, "AGENT_REVIEWER_ENABLED", scenario != "disabled")
        monkeypatch.setattr(settings, "AGENT_REVIEWER_GITHUB_LOGIN", "custom[bot]")
        monkeypatch.setattr(
            pe_workspace.github_app, "fleet_token", lambda **kwargs: ("test-token", "")
        )
        reviews = []
        if scenario in ("approved", "changes_requested", "stale", "wrong_identity"):
            reviews.append(
                {
                    "commit_id": "old" if scenario == "stale" else "head",
                    "state": (
                        "CHANGES_REQUESTED"
                        if scenario == "changes_requested"
                        else "APPROVED"
                    ),
                    "user": {
                        "type": "User" if scenario == "wrong_identity" else "Bot",
                        "login": "custom[bot]",
                    },
                }
            )
        responses = {
            "412": {
                "state": "closed" if scenario == "closed" else "open",
                "head": {"sha": "head"},
                "changed_files": 1,
            },
            "check-runs": {
                "check_runs": [
                    {
                        "name": "CI required",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            },
            "files": [
                {
                    "filename": (
                        "README.md" if scenario == "non_pipeline" else ".github/ci"
                    )
                }
            ],
            "reviews": reviews,
        }
        requested = []

        def get(url, **kwargs):
            resource = url.rsplit("/", 1)[-1]
            requested.append(resource)
            code = (
                502
                if resource == "reviews" and scenario == "review_lookup_failed"
                else 200
            )
            return SimpleNamespace(status_code=code, json=lambda: responses[resource])

        monkeypatch.setattr(pe_workspace.requests, "get", get)
        pe_workspace.poll_open_pr_ci(db, client=client, now=now)
        db.refresh(row)
        archived = scenario in (
            "approved",
            "disabled",
            "non_pipeline",
            "closed",
            "aged_out",
        )
        assert row.ci_watch_done is archived
        assert client.beta.sessions.archive.call_count == int(archived)
        if scenario in ("non_pipeline", "disabled", "closed", "aged_out"):
            assert "reviews" not in requested
        if scenario in ("disabled", "closed", "aged_out"):
            assert "files" not in requested

    def test_ci_failure_resumes_same_session_and_dedupes_sha(self, db, monkeypatch):
        row = _seed_run(
            db, status=AgentWorkspaceRunStatus.PR_OPEN, pr_url=PR_URL, pr_number=412
        )
        monkeypatch.setattr(settings, "AGENT_PE_MAX_CI_FIX_ATTEMPTS", 2)
        client = _fake_client(monkeypatch, status="idle")
        finder = MagicMock()
        finder.inspect_pr_ci.return_value = self._failed_ci("sha1111111111")
        thoughts = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_thought",
            lambda sid, body: thoughts.append((sid, body)) or (True, ""),
        )

        counts = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts["ci_retried"] == 1
        db.refresh(row)
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.ci_fix_attempts == 1
        assert row.last_ci_failure_sha == "sha1111111111"
        client.beta.sessions.events.send.assert_called_once()
        assert len(thoughts) == 1

        # If row flips back to PR_OPEN with the same SHA, don't retry again.
        row.status = AgentWorkspaceRunStatus.PR_OPEN
        db.commit()
        counts2 = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts2["ci_retried"] == 0
        assert row.ci_fix_attempts == 1

    def test_ci_exhausted_blocks_on_wilson_and_stops_looping(self, db, monkeypatch):
        row = _seed_run(
            db,
            status=AgentWorkspaceRunStatus.PR_OPEN,
            pr_url=PR_URL,
            pr_number=412,
            ci_fix_attempts=3,
            last_ci_failure_sha="sha_old",
        )
        monkeypatch.setattr(settings, "AGENT_PE_MAX_CI_FIX_ATTEMPTS", 3)
        client = _fake_client(monkeypatch, status="idle")
        finder = MagicMock()
        finder.inspect_pr_ci.return_value = self._failed_ci("sha_new_final")
        errors = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_error",
            lambda sid, body: errors.append((sid, body)) or (True, ""),
        )
        labels = []
        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.add_needs_wilson_label",
            lambda ident, *, comment_body=None: (
                labels.append((ident, comment_body)) or True
            ),
        )

        counts = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts["ci_exhausted"] == 1
        db.refresh(row)
        assert row.ci_watch_done is True
        client.beta.sessions.archive.assert_called_once()
        assert len(errors) == 1
        assert "AssertionError in test_foo" in errors[0][1]
        assert labels == [("AFX-183", None)]

        # Subsequent polls do nothing (no infinite loop).
        counts2 = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts2["ci_checked"] == 0

    def test_ci_failure_spawns_same_branch_successor_when_unresumable(
        self, db, monkeypatch
    ):
        row = _seed_run(
            db, status=AgentWorkspaceRunStatus.PR_OPEN, pr_url=PR_URL, pr_number=412
        )
        monkeypatch.setattr(settings, "AGENT_PE_MAX_CI_FIX_ATTEMPTS", 3)
        # Original session is already archived, so resume_managed_session fails.
        client = _fake_client(
            monkeypatch, status="idle", archived_at="2026-11-29T10:00:00Z"
        )
        finder = MagicMock()
        finder.inspect_pr_ci.return_value = self._failed_ci("sha_succ_1")
        successor_calls = []

        def fake_successor(self, db, *, parent_row, ci_prompt, now=None):
            successor_calls.append((parent_row.agent_branch, ci_prompt))
            parent_row.ci_watch_done = True
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id="succ-row-1",
                provider_run_id="sess_successor_1",
                agent_branch=parent_row.agent_branch,
                reason="dispatched",
            )

        monkeypatch.setattr(
            pe_workspace.ManagedAgentsAdapter,
            "dispatch_ci_fix_successor",
            fake_successor,
        )
        thoughts = []
        url_updates = []
        monkeypatch.setattr(
            linear_agent_api,
            "emit_thought",
            lambda sid, body: thoughts.append((sid, body)) or (True, ""),
        )
        monkeypatch.setattr(
            linear_agent_api,
            "update_agent_session_urls",
            lambda sid, added_external_urls: (
                url_updates.append((sid, added_external_urls)) or (True, "")
            ),
        )

        counts = pe_workspace.poll_open_pr_ci(db, client=client, pr_finder=finder)
        assert counts["ci_retried"] == 1
        assert len(successor_calls) == 1
        assert successor_calls[0][0] == BRANCH
        assert "AssertionError in test_foo" in successor_calls[0][1]
        assert len(thoughts) == 1
        assert len(url_updates) == 1
        db.refresh(row)
        assert row.ci_watch_done is True
