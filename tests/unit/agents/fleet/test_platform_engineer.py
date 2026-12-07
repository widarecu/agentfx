"""Unit tests for the Linear-driven PE dispatch (2026-11-01 rewrite).

Covers `platform_engineer.scan_and_dispatch` with its external
dependencies monkey-patched: Linear queries/mutations stub out via
`agentfx.agents.fleet.linear_pe_queue`, and the Managed Agents
adapter is replaced with a recording stub.

What's being pinned:

- Happy path: a Ready Linear issue → transition In Progress →
  dispatch to the stub → AgentWorkspaceRun exists with the Linear
  identifier.
- Transition-fails: next scan still has the issue in Ready, no row.
- Adapter.dispatch returns rejected → Linear rolled back to Ready.
- Adapter.dispatch creates a WORKSPACE_FAILED row → Linear rolled
  back to Ready (so the next tick retries if the retry gate allows).
- Retry gate: 2 WORKSPACE_FAILED rows with the same signature on the
  SAME Linear identifier → `file_for_attention` fires, dispatch
  skipped.
- Retry gate: 2 WORKSPACE_FAILED rows with DIFFERENT signatures →
  dispatch proceeds (new error = new 2-attempt budget).
- Daily dispatch cap: hitting `_MAX_PE_DISPATCHES_PER_DAY` stops
  further dispatches that tick.
- Narrative rendering: Money-path risk + no-description + Feature
  type all surface in the prompt.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from agentfx.agents.fleet import platform_engineer
from agentfx.agents.fleet.linear_pe_queue import IssueComment, ReadyIssue
from agentfx.agents.fleet.linear_pe_queue import _parse_comments as parse_comments
from agentfx.api.core.database import Base
from agentfx.api.models.agent_workspace_run import (
    AgentWorkspaceRun,
    AgentWorkspaceRunStatus,
)

pytestmark = pytest.mark.unit


# ─────────────────────────────────────────────────────────────────────
# Fixtures + helpers
# ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)


@pytest.fixture
def db(engine):
    with Session(engine) as sess:
        yield sess


def _issue(
    *,
    identifier: str = "AFX-100",
    title: str = "Fix cost model",
    description: str = "The cost model mis-prices spread on EUR_USD M1.",
    labels: list[str] | None = None,
    priority: int = 3,
) -> ReadyIssue:
    return ReadyIssue(
        id=f"uuid-{identifier.lower()}",
        identifier=identifier,
        title=title,
        description=description,
        url=f"https://linear.app/agentfx/issue/{identifier}",
        priority=priority,
        labels=labels or ["agent-filed", "Bug", "QA agent"],
        created_at="2026-11-01T10:00:00Z",
    )


@dataclass
class _StubAdapterResult:
    """Captures what scan_and_dispatch passed to the adapter and
    lets each test control what the adapter returned (so we can
    pin the rollback/retry/success branches independently of real
    SDK or DB side-effects)."""

    accepted: bool = True
    row_status: AgentWorkspaceRunStatus = AgentWorkspaceRunStatus.RUNNING
    reason: str = "dispatched"
    summary: str | None = None


class _RecordingAdapter:
    """Minimal adapter stub that writes the AgentWorkspaceRun row
    with the status the test specified, so scan_and_dispatch's
    rollback-on-WORKSPACE_FAILED path can be exercised deterministically."""

    def __init__(self, result: _StubAdapterResult):
        self.result = result
        self.calls: list[Any] = []  # type: ignore[name-defined]

    def dispatch(self, db, *, spec, now):
        from agentfx.agents.fleet.pe_workspace import WorkspaceDispatchResult

        self.calls.append({"spec": spec, "now": now})
        # Create the row the real adapters create.
        row = AgentWorkspaceRun(
            id=f"row-{len(self.calls)}",
            pe_proposal_decision_key=spec.pe_proposal_decision_key,
            linear_issue_identifier=spec.linear_issue_identifier,
            target_branch=spec.target_branch,
            agent_branch=f"agent/{spec.task_slug}",
            adapter="recording",
            status=self.result.row_status,
            summary=self.result.summary,
            created_at=now,
        )
        db.add(row)
        db.commit()
        return WorkspaceDispatchResult(
            accepted=self.result.accepted,
            workspace_run_id=row.id,
            agent_branch=row.agent_branch,
            reason=self.result.reason,
        )


# A dict of what the Linear helpers recorded; the scan_and_dispatch
# flow calls into them and we assert what landed here.
@pytest.fixture
def linear_recorder(monkeypatch):
    recorded = {
        "transitions_to_in_progress": [],
        "rollbacks_to_ready": [],
        "attention_filings": [],
    }

    def _transition(issue_id, *, link=""):
        recorded["transitions_to_in_progress"].append(issue_id)
        recorded.setdefault("claim_links", []).append(link)
        return True

    def _rollback(issue_id, *, reason_summary):
        recorded["rollbacks_to_ready"].append(
            {"issue_id": issue_id, "reason": reason_summary}
        )
        return True

    def _attention(issue_id, *, signatures):
        recorded["attention_filings"].append(
            {"issue_id": issue_id, "signatures": list(signatures)}
        )
        return True

    monkeypatch.setattr(platform_engineer, "transition_to_in_progress", _transition)
    monkeypatch.setattr(platform_engineer, "rollback_to_ready", _rollback)
    monkeypatch.setattr(platform_engineer, "file_for_attention", _attention)
    return recorded


def _patch_list_candidates(monkeypatch, issues: list[ReadyIssue]) -> None:
    monkeypatch.setattr(
        platform_engineer,
        "list_ready_dispatch_candidates",
        lambda limit: issues[:limit],
    )


def _patch_adapter(monkeypatch, adapter: _RecordingAdapter) -> None:
    import agentfx.agents.fleet.pe_workspace as pw

    monkeypatch.setattr(pw, "resolve_adapter", lambda: adapter)
    monkeypatch.setattr(pw, "sweep_stuck_runs", lambda db, now=None: 0)


# Any = used in _RecordingAdapter annotation; declared here to keep
# the typing import out of the hot path.
from typing import Any  # noqa: E402


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestHappyPath:
    def test_ready_issue_dispatches_and_persists_row(
        self, db, monkeypatch, linear_recorder
    ):
        issue = _issue(identifier="AFX-200")
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(row_status=AgentWorkspaceRunStatus.RUNNING)
        )
        _patch_adapter(monkeypatch, adapter)

        # Pin the clock: the claim link carries the dispatch date, so an
        # unpinned run only passes on the day the literal was written.
        _, attempted = platform_engineer.scan_and_dispatch(
            db=db, now=datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
        )
        assert attempted == 1
        assert linear_recorder["transitions_to_in_progress"] == ["uuid-afx-200"]
        [link] = linear_recorder["claim_links"]
        assert link == "branch `agent/2026-11-25-afx-200-fix-cost-model`"
        assert linear_recorder["rollbacks_to_ready"] == []
        assert linear_recorder["attention_filings"] == []

        rows = db.query(AgentWorkspaceRun).all()
        assert len(rows) == 1
        assert rows[0].linear_issue_identifier == "AFX-200"
        assert rows[0].status == AgentWorkspaceRunStatus.RUNNING

    def test_scan_returns_zero_when_no_ready_issues(
        self, db, monkeypatch, linear_recorder
    ):
        _patch_list_candidates(monkeypatch, [])
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 0
        assert adapter.calls == []


# ─────────────────────────────────────────────────────────────────────
# Failure branches
# ─────────────────────────────────────────────────────────────────────


class TestMergedPrGuard:
    """AFX-134: a Ready ticket whose PR already merged is never redone."""

    def _run(self, db, monkeypatch, issue, find):
        _patch_list_candidates(monkeypatch, [issue])
        monkeypatch.setattr(platform_engineer, "find_merged_pr", find)
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)
        platform_engineer.scan_and_dispatch(db=db)
        return adapter

    def test_merged_pr_is_not_claimed_or_dispatched(
        self, db, monkeypatch, linear_recorder
    ):
        issue = _issue(identifier="AFX-121")
        issue.pr_urls = ["https://github.com/widarecu/agentfx/pull/161"]
        adapter = self._run(db, monkeypatch, issue, lambda _id, urls: urls[0])
        assert adapter.calls == []
        assert linear_recorder["transitions_to_in_progress"] == []

    def test_pr_check_failure_skips_without_claiming(
        self, db, monkeypatch, linear_recorder
    ):
        def _boom(_id, _urls):
            raise RuntimeError("github down")

        adapter = self._run(db, monkeypatch, _issue(), _boom)
        assert adapter.calls == []
        assert linear_recorder["transitions_to_in_progress"] == []

    def test_unmerged_pr_still_dispatches(self, db, monkeypatch, linear_recorder):
        adapter = self._run(db, monkeypatch, _issue(), lambda _id, _urls: None)
        assert len(adapter.calls) == 1

    def test_skipped_tickets_do_not_hold_the_scan_slots(
        self, db, monkeypatch, linear_recorder
    ):
        """AFX-135: three shipped tickets ranked first, then real work."""
        monkeypatch.setattr(
            platform_engineer.settings, "PE_LINEAR_MAX_DISPATCH_PER_SCAN", 3
        )
        shipped = [_issue(identifier=f"AFX-12{i}") for i in range(3)]
        for s in shipped:
            s.pr_urls = ["https://github.com/widarecu/agentfx/pull/1"]
        todo = _issue(identifier="AFX-140")
        _patch_list_candidates(monkeypatch, [*shipped, todo])
        monkeypatch.setattr(
            platform_engineer,
            "find_merged_pr",
            lambda _id, urls: urls[0] if urls else None,
        )
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)
        platform_engineer.scan_and_dispatch(db=db)
        assert [c["spec"].linear_issue_identifier for c in adapter.calls] == ["AFX-140"]

    def test_per_scan_cap_still_limits_dispatches(
        self, db, monkeypatch, linear_recorder
    ):
        monkeypatch.setattr(
            platform_engineer.settings, "PE_LINEAR_MAX_DISPATCH_PER_SCAN", 1
        )
        _patch_list_candidates(
            monkeypatch, [_issue(identifier="AFX-141"), _issue(identifier="AFX-142")]
        )
        monkeypatch.setattr(platform_engineer, "find_merged_pr", lambda *_a: None)
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)
        platform_engineer.scan_and_dispatch(db=db)
        assert len(adapter.calls) == 1


class TestFailureBranches:
    def test_transition_fails_skips_issue_no_row(
        self, db, monkeypatch, linear_recorder
    ):
        """If Linear's state-transition mutation reports failure
        (409, network, race), skip the issue and leave no DB row —
        the next tick picks it up fresh."""
        issue = _issue(identifier="AFX-300")
        _patch_list_candidates(monkeypatch, [issue])
        monkeypatch.setattr(
            platform_engineer, "transition_to_in_progress", lambda _id, **_: False
        )
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 0
        assert adapter.calls == []
        assert db.query(AgentWorkspaceRun).count() == 0

    def test_adapter_refused_rolls_back_to_ready(
        self, db, monkeypatch, linear_recorder
    ):
        """When the adapter refuses (budget, config missing), the
        Linear issue must go back to Ready so the next tick retries
        once the config is fixed."""
        issue = _issue(identifier="AFX-301")
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(accepted=False, reason="config_missing")
        )
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1
        assert len(linear_recorder["rollbacks_to_ready"]) == 1
        assert linear_recorder["rollbacks_to_ready"][0]["issue_id"] == "uuid-afx-301"
        assert "config_missing" in linear_recorder["rollbacks_to_ready"][0]["reason"]

    def test_workspace_failed_row_rolls_back_to_ready(
        self, db, monkeypatch, linear_recorder
    ):
        """Today's live failure mode: adapter returned accepted=True
        but the row ended up WORKSPACE_FAILED (sessions.create 400
        et al). Linear must still go back to Ready."""
        issue = _issue(identifier="AFX-302")
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(
                accepted=True,
                row_status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
                reason="sessions_create_failed:BadRequestError",
                summary="BadRequestError: Error code: 400 — Field required",
            )
        )
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1
        assert len(linear_recorder["rollbacks_to_ready"]) == 1
        rb = linear_recorder["rollbacks_to_ready"][0]
        assert rb["issue_id"] == "uuid-afx-302"
        assert "Field required" in rb["reason"]


# ─────────────────────────────────────────────────────────────────────
# Retry gate
# ─────────────────────────────────────────────────────────────────────


class TestRetryGate:
    @pytest.fixture(autouse=True)
    def _lift_adapter_cap(self, monkeypatch):
        """These tests seed prior WORKSPACE_FAILED rows that would
        trip the adapter's default cap=2. Raise it so the budget
        pre-flight doesn't short-circuit the gate under test."""
        import agentfx.agents.fleet.pe_workspace as pw

        monkeypatch.setattr(pw.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 50)

    def _seed_failed(
        self, db, *, identifier: str, summary: str, minutes_ago: int
    ) -> None:
        db.add(
            AgentWorkspaceRun(
                id=f"ws-{identifier}-{minutes_ago}",
                pe_proposal_decision_key=identifier,
                linear_issue_identifier=identifier,
                target_branch="feat/agent-fleet",
                adapter="managed_agents",
                status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
                summary=summary,
                created_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
            )
        )
        db.commit()

    def test_two_same_signature_failures_file_for_attention(
        self, db, monkeypatch, linear_recorder
    ):
        """Wilson's rule: try twice, same error → file for attention."""
        issue = _issue(identifier="AFX-400")
        self._seed_failed(
            db,
            identifier="AFX-400",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=30,
        )
        self._seed_failed(
            db,
            identifier="AFX-400",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=15,
        )
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 0, "retry gate must stop the dispatch"
        assert adapter.calls == []
        assert linear_recorder["transitions_to_in_progress"] == []
        assert len(linear_recorder["attention_filings"]) == 1
        filing = linear_recorder["attention_filings"][0]
        assert filing["issue_id"] == "uuid-afx-400"
        assert len(filing["signatures"]) == 2

    def test_two_different_signature_failures_dispatch_proceeds(
        self, db, monkeypatch, linear_recorder
    ):
        """A NEW failure signature isn't the same error — it starts
        its own 2-attempt budget."""
        issue = _issue(identifier="AFX-401")
        self._seed_failed(
            db,
            identifier="AFX-401",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=30,
        )
        self._seed_failed(
            db,
            identifier="AFX-401",
            summary="ManagedAgentsAdapter: events.send failed — ConnectionError",
            minutes_ago=15,
        )
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(row_status=AgentWorkspaceRunStatus.RUNNING)
        )
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1, (
            "a different-signature failure history must not block retry"
        )
        assert linear_recorder["attention_filings"] == []

    def test_single_prior_failure_still_dispatches(
        self, db, monkeypatch, linear_recorder
    ):
        """< 2 failures = always retry; this is just the first retry."""
        issue = _issue(identifier="AFX-402")
        self._seed_failed(
            db,
            identifier="AFX-402",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=15,
        )
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(row_status=AgentWorkspaceRunStatus.RUNNING)
        )
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1

    def test_failures_older_than_7d_do_not_gate(self, db, monkeypatch, linear_recorder):
        """Autonomous recovery when a global condition (Anthropic
        usage cap, Linear outage, GitHub token rotation) marks every
        attempt failed for days: once the condition clears and Wilson
        removes `needs-wilson`, the issue gets a FRESH two-attempt
        budget. Old matching failures past the 7-day window don't
        inherit forward."""
        issue = _issue(identifier="AFX-403")
        # Two matching failures from 10 and 11 days ago — would normally
        # trip the gate, but both are outside the 7-day retry window.
        self._seed_failed(
            db,
            identifier="AFX-403",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=60 * 24 * 11,
        )
        self._seed_failed(
            db,
            identifier="AFX-403",
            summary="ManagedAgentsAdapter: sessions.create failed — BadRequestError",
            minutes_ago=60 * 24 * 10,
        )
        _patch_list_candidates(monkeypatch, [issue])
        adapter = _RecordingAdapter(
            _StubAdapterResult(row_status=AgentWorkspaceRunStatus.RUNNING)
        )
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 1, "stale failures must not gate a fresh retry"
        assert linear_recorder["attention_filings"] == []


# ─────────────────────────────────────────────────────────────────────
# Daily cap
# ─────────────────────────────────────────────────────────────────────


class TestDailyDispatchCap:
    def test_cap_prevents_further_dispatches_this_tick(
        self, db, monkeypatch, linear_recorder
    ):
        """Fill the adapter's daily cap with pre-existing rows → scan
        pre-flight check refuses, no Linear transitions happen.

        Regression for 2026-11-02 loop: with cap=2 already hit, every
        scan tick was transitioning Ready → In Progress → rollback
        → comment, in a 15-minute loop. Fix: `scan_and_dispatch` now
        calls `check_budget_before_dispatch` upfront and exits
        cleanly, touching no Linear state.
        """
        import agentfx.agents.fleet.pe_workspace as pw

        monkeypatch.setattr(pw.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 2)
        now = datetime.now(UTC)
        # Pre-seed exactly cap=2 rows so the adapter's budget check
        # returns False on the first pre-flight call.
        for i in range(2):
            db.add(
                AgentWorkspaceRun(
                    id=f"cap-filler-{i}",
                    pe_proposal_decision_key=f"AFX-999{i}",
                    linear_issue_identifier=f"AFX-999{i}",
                    target_branch="feat/agent-fleet",
                    adapter="managed_agents",
                    status=AgentWorkspaceRunStatus.PR_OPEN,
                    created_at=now,
                )
            )
        db.commit()

        _patch_list_candidates(monkeypatch, [_issue()])
        adapter = _RecordingAdapter(_StubAdapterResult())
        _patch_adapter(monkeypatch, adapter)

        _, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert attempted == 0
        assert adapter.calls == []
        # Critical: no Linear state touched (no transition, no
        # rollback, no attention filing). That's what breaks the loop.
        assert linear_recorder["transitions_to_in_progress"] == []
        assert linear_recorder["rollbacks_to_ready"] == []
        assert linear_recorder["attention_filings"] == []


# ─────────────────────────────────────────────────────────────────────
# Prompt rendering
# ─────────────────────────────────────────────────────────────────────


class TestDispatchNarrative:
    def test_verifies_paper_trading_findings_before_fixing(self):
        narrative = platform_engineer._render_dispatch_narrative(issue=_issue())
        assert "python3 scripts/afx.py evidence ..." in narrative
        assert "cite the evidence IDs" in narrative
        assert "designed behaviour, say so and do not build a fix" in narrative

    def test_includes_configured_review_diff_limit_and_split_instructions(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            platform_engineer.settings, "AGENT_REVIEWER_MAX_DIFF_CHARS", 123_456
        )
        narrative = platform_engineer._render_dispatch_narrative(issue=_issue())
        assert "123,456 diff characters" in narrative
        assert "ordered PRs" in narrative
        assert "first self-contained part that meets its Done when" in narrative
        assert (
            "separate follow-up finding for the backend to file in Triage" in narrative
        )
        assert "order in your final report so it reaches this ticket" in narrative

    def test_includes_identifier_title_and_url(self):
        iss = _issue(
            identifier="AFX-500",
            title="Fix cost model",
            description="The cost model is wrong.",
        )
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "already claimed this ticket for you" in narrative
        assert "Do not run `afx.py start`" in narrative
        assert "AFX-500: Fix cost model" in narrative
        assert "The cost model is wrong." in narrative
        assert iss.url in narrative

    def test_calls_out_money_path_risk(self):
        iss = _issue(labels=["agent-filed", "Bug", "Money-path"])
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "Money-path" in narrative
        assert "--add-label agent-authored" in narrative
        assert "--add-label needs-wilson" not in narrative
        assert "INSTEAD" not in narrative
        assert "`pr-policy` holds the PR until Wilson approves" in narrative

    def test_agent_authored_regardless_of_risk(self):
        """AFX-125: Money-path PRs still get agent-authored; pr-policy
        holds them for Wilson's approval on `main`."""
        for labels in (["agent-filed", "Bug"], ["agent-filed", "Money-path"]):
            narrative = platform_engineer._render_dispatch_narrative(
                issue=_issue(labels=labels)
            )
            assert "--add-label agent-authored" in narrative
            assert "regardless of risk" in narrative

    def test_notes_missing_description(self):
        iss = _issue(description="")
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "no description" in narrative.lower()
        assert "escape hatch" in narrative.lower()

    def test_questions_go_on_the_ticket_not_an_empty_pr(self):
        """AFX-188: a blocked session runs `afx.py block`, never opens a
        `[NEEDS DESIGN]` / `[NEEDS WILSON]` PR."""
        iss = _issue(identifier="AFX-188", labels=["agent-filed", "Feature"])
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert 'python3 scripts/afx.py block AFX-188 "' in narrative
        assert "DO NOT open an empty PR" in narrative
        assert "already" in narrative and "answered" in narrative
        assert "[NEEDS DESIGN]" not in narrative
        assert "[NEEDS WILSON]" not in narrative
        assert "ambiguous" in narrative.lower()

    def test_no_change_hands_the_ticket_back_with_evidence(self):
        narrative = platform_engineer._render_dispatch_narrative(
            issue=_issue(identifier="AFX-201")
        )
        assert "If nothing needs changing" in narrative
        assert (
            'python3 scripts/afx.py block AFX-201 "<evidence and recommendation to close>"'
            in narrative
        )
        assert "stop without opening a PR" in narrative

    def test_comments_appear_oldest_first_after_description(self):
        iss = _issue()
        iss.comments = [
            IssueComment("Wilson", "2026-11-02T08:00:00Z", "First answer"),
            IssueComment("Wilson", "2026-11-03T08:00:00Z", "Second answer"),
        ]
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "## Ticket comments" in narrative
        assert narrative.index("## Ticket description") < narrative.index(
            "## Ticket comments"
        )
        assert narrative.index("First answer") < narrative.index("Second answer")
        assert "override" in narrative

    def test_no_comments_no_heading(self):
        narrative = platform_engineer._render_dispatch_narrative(issue=_issue())
        assert "## Ticket comments" not in narrative

    def test_parse_comments_skips_claims_orders_and_caps(self):
        nodes = [
            {"body": "<!-- afx:claim taker=x -->", "createdAt": "2026-11-01T00:00:00Z"},
            {"body": "b", "createdAt": "2026-11-03T00:00:00Z", "user": {"name": "W"}},
            {"body": "a", "createdAt": "2026-11-02T00:00:00Z", "user": None},
            {"body": "x" * 5000, "createdAt": "2026-11-04T00:00:00Z"},
        ]
        parsed = parse_comments({"nodes": nodes})
        assert [c.body[:1] for c in parsed] == ["a", "b", "x"]
        assert parsed[0].author == "unknown"
        assert len(parsed[2].body) == 4000
        many = [
            {"body": f"c{i}", "createdAt": f"2026-11-01T00:00:{i:02d}Z"}
            for i in range(30)
        ]
        capped = parse_comments({"nodes": many})
        assert len(capped) == 20 and capped[0].body == "c10"

    def test_publishing_fallback_block_is_mandated(self):
        """AFX-72: git push → gh api git/commits + git/refs →
        `afx.py block` on the ticket, with a worked example."""
        iss = _issue(identifier="AFX-72")
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "## Publishing" in narrative
        assert "git push -u origin <branch>" in narrative
        assert "gh api repos/widarecu/agentfx/git/commits" in narrative
        assert "gh api repos/widarecu/agentfx/git/refs" in narrative
        push = narrative.index("git push -u origin <branch>")
        api = narrative.index("gh api repos/widarecu/agentfx/git/commits")
        block = narrative.index("afx.py block AFX-72", api)
        assert push < api < block
        # Worked example
        assert '"$REPO/git/blobs"' in narrative
        assert '"$REPO/git/trees"' in narrative
        assert '"$REPO/git/commits"' in narrative
        assert 'gh api "$REPO/git/refs" -f ref="refs/heads/$BRANCH"' in narrative
        # Both-fail path keeps the Linear link + ships the diff
        assert "[NEEDS WILSON]" not in narrative
        assert "do NOT open an empty PR" in narrative
        assert "ticket comment" in narrative
        assert "full diff" in narrative
        assert "git am" in narrative
        assert "do NOT die silently" in narrative

    def test_branch_gate_is_in_the_prompt(self):
        iss = _issue()
        narrative = platform_engineer._render_dispatch_narrative(issue=iss)
        assert "Never push to `main`" in narrative
        assert "Your PR targets `main`" in narrative
        assert "--base main" in narrative
        assert "feat/agent-fleet" not in narrative
