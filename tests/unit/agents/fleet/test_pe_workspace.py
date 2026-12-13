"""Unit tests for `agents.fleet.pe_workspace`.

v0.8.1 C.2 Phase 2 — covers:
- Daily dispatch cap enforcement (count-based).
- Daily USD cap enforcement.
- StubWorkspaceAdapter records intent, marks WORKSPACE_FAILED,
  returns accepted=True so Phase 2 orchestration is exercised.
- ManagedAgentsAdapter without SDK wire-up falls through to stub
  behaviour (no provider call made).
- resolve_adapter respects flag + GITHUB_TOKEN.
- sweep_stuck_runs reclaims old RUNNING rows.
- Task slug is deterministic + branch-safe.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from agentfx.agents.fleet import pe_workspace
from agentfx.api.core.database import Base
from agentfx.api.models import AgentWorkspaceRun, AgentWorkspaceRunStatus

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_devin_auth():
    pe_workspace.reset_devin_auth_state()
    yield
    pe_workspace.reset_devin_auth_state()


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


_FAKE_PAT = "github_pat_11TESTONLY0000000000_fakefakefakefakefakefakefakefake"


def _spec(**overrides) -> pe_workspace.WorkspaceTaskSpec:
    defaults = dict(
        task_slug="2026-10-15-fix-order-dedup",
        pe_proposal_decision_key="AFX-999",
        linear_issue_identifier="AFX-999",
        title="Order dedup idempotency guard",
        narrative="# Task: ...",
        target_files=["src/execution/order_manager.py"],
        new_test_paths=["tests/unit/execution/test_order_manager.py"],
        estimated_profit_impact="Avoid $1,087/wk duplicate-order loss",
    )
    defaults.update(overrides)
    return pe_workspace.WorkspaceTaskSpec(**defaults)


@pytest.mark.parametrize(
    "build_prompt",
    [pe_workspace._build_managed_kickoff, pe_workspace._build_devin_prompt],
)
def test_workspace_prompt_requires_repo_guidance(build_prompt) -> None:
    prompt = build_prompt(spec=_spec(), agent_branch="agent/example")
    assert (
        'Read `CLAUDE.md` first, then the files its "Read before changing" table '
        "lists for the paths you will touch."
    ) in prompt


def test_managed_kickoff_blocks_on_the_ticket_not_an_empty_pr() -> None:
    """AFX-188: a failed publish ends in `afx.py block`, never a
    `[NEEDS WILSON]` PR."""
    prompt = pe_workspace._build_managed_kickoff(spec=_spec(), agent_branch="agent/x")
    assert "afx.py block" in prompt
    assert "[NEEDS WILSON]" not in prompt


# ─────────────────────────────────────────────────────────────────────
# Budget / cap
# ─────────────────────────────────────────────────────────────────────


class TestBudget:
    def test_zero_rows_passes_check(self, db):
        ok, reason = pe_workspace.check_budget_before_dispatch(db)
        assert ok is True
        assert reason == ""

    def test_dispatch_count_cap(self, db, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 1)
        # Seed one dispatch today.
        now = datetime.now(UTC)
        db.add(
            AgentWorkspaceRun(
                id="r1",
                pe_proposal_decision_key="k1",
                adapter="stub",
                status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
                created_at=now,
            )
        )
        db.commit()
        ok, reason = pe_workspace.check_budget_before_dispatch(db, now=now)
        assert ok is False
        assert "daily_dispatch_cap_hit" in reason

    def test_dispatch_usd_cap(self, db, monkeypatch):
        monkeypatch.setattr(
            pe_workspace.settings, "AGENT_PE_WORKSPACE_DAILY_USD_CAP", 1.00
        )
        now = datetime.now(UTC)
        db.add(
            AgentWorkspaceRun(
                id="r1",
                pe_proposal_decision_key="k1",
                adapter="managed_agents",
                status=AgentWorkspaceRunStatus.PR_OPEN,
                container_usd=0.75,
                llm_usd=0.50,  # 1.25 total → over 1.00 cap
                created_at=now,
            )
        )
        db.commit()
        ok, reason = pe_workspace.check_budget_before_dispatch(db, now=now)
        assert ok is False
        assert "daily_usd_cap_hit" in reason

    def test_yesterday_counts_dont_block_today(self, db, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 1)
        yesterday = datetime.now(UTC) - timedelta(days=2)
        db.add(
            AgentWorkspaceRun(
                id="r_old",
                pe_proposal_decision_key="k_old",
                adapter="stub",
                status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
                created_at=yesterday,
            )
        )
        db.commit()
        ok, _ = pe_workspace.check_budget_before_dispatch(db)
        assert ok is True

    def test_webhook_trigger_skips_count_cap(self, db, monkeypatch):
        """User-initiated (Linear delegation) dispatches ignore the
        daily count cap. The cap bounds autonomous scan-loop churn;
        a human click doesn't belong under that budget."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 1)
        now = datetime.now(UTC)
        db.add(
            AgentWorkspaceRun(
                id="r1",
                pe_proposal_decision_key="k1",
                adapter="stub",
                status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
                created_at=now,
            )
        )
        db.commit()
        # scan trigger (default) should still be blocked.
        ok_scan, _ = pe_workspace.check_budget_before_dispatch(db, now=now)
        assert ok_scan is False
        # webhook trigger bypasses the count cap.
        ok_webhook, reason = pe_workspace.check_budget_before_dispatch(
            db, now=now, trigger="webhook"
        )
        assert ok_webhook is True
        assert reason == ""

    def test_webhook_trigger_still_honors_usd_cap(self, db, monkeypatch):
        """The USD cap is the real $ guardrail — webhook dispatches
        must NOT bypass it, or a runaway click flood could drain
        budget silently."""
        monkeypatch.setattr(
            pe_workspace.settings, "AGENT_PE_WORKSPACE_DAILY_USD_CAP", 1.00
        )
        now = datetime.now(UTC)
        db.add(
            AgentWorkspaceRun(
                id="r1",
                pe_proposal_decision_key="k1",
                adapter="managed_agents",
                status=AgentWorkspaceRunStatus.PR_OPEN,
                container_usd=0.75,
                llm_usd=0.50,  # 1.25 total → over 1.00 cap
                created_at=now,
            )
        )
        db.commit()
        ok, reason = pe_workspace.check_budget_before_dispatch(
            db, now=now, trigger="webhook"
        )
        assert ok is False
        assert "daily_usd_cap_hit" in reason


# ─────────────────────────────────────────────────────────────────────
# Task slug
# ─────────────────────────────────────────────────────────────────────


class TestTaskSlug:
    def test_slug_is_deterministic(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=UTC)
        a = pe_workspace.build_task_slug("Fix Cost Model EUR_USD M1", now=now)
        b = pe_workspace.build_task_slug("Fix Cost Model EUR_USD M1", now=now)
        assert a == b
        assert a.startswith("2026-10-15-")

    def test_slug_safe_for_git_branch(self):
        slug = pe_workspace.build_task_slug(
            "Fix cost-model: EUR/USD @ M1 (0 TP exits!)",
            now=datetime(2026, 10, 15, tzinfo=UTC),
        )
        # Must be lowercase + only [a-z0-9-]
        assert slug.islower()
        import re

        assert re.fullmatch(r"[a-z0-9-]+", slug), slug

    def test_slug_fallback_on_empty_title(self):
        slug = pe_workspace.build_task_slug("", now=datetime(2026, 10, 15, tzinfo=UTC))
        assert slug.endswith("-pe-task")


# ─────────────────────────────────────────────────────────────────────
# StubWorkspaceAdapter
# ─────────────────────────────────────────────────────────────────────


class TestStubAdapter:
    def test_stub_records_intent_and_marks_failed(self, db):
        adapter = pe_workspace.StubWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        assert result.workspace_run_id is not None
        assert result.agent_branch == "agent/2026-10-15-fix-order-dedup"

        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.adapter == "stub"
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "stub adapter" in (row.summary or "")
        assert row.pr_url is None

    def test_stub_rejects_when_cap_hit(self, db, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 0)
        adapter = pe_workspace.StubWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is False
        assert "daily_dispatch_cap_hit" in result.reason
        # No row should have been persisted.
        assert db.query(AgentWorkspaceRun).count() == 0


# ─────────────────────────────────────────────────────────────────────
# ManagedAgentsAdapter (pre-SDK scaffold)
# ─────────────────────────────────────────────────────────────────────


class TestManagedAgentsAdapterScaffold:
    def test_dispatch_persists_row_and_marks_failed(self, db):
        adapter = pe_workspace.ManagedAgentsAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.adapter == "managed_agents"
        # Without `AGENT_PE_WORKSPACE_*` IDs set, the adapter gracefully
        # degrades to WORKSPACE_FAILED with an operator-readable summary
        # instead of calling the SDK.
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "missing managed-agents config" in (row.summary or "")

    def test_dispatch_respects_budget(self, db, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 0)
        result = pe_workspace.ManagedAgentsAdapter().dispatch(db, spec=_spec())
        assert result.accepted is False


# ─────────────────────────────────────────────────────────────────────
# resolve_adapter
# ─────────────────────────────────────────────────────────────────────


class TestResolveAdapter:
    def test_flag_off_returns_stub(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", False)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_123")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.StubWorkspaceAdapter
        )

    def test_flag_on_without_pat_returns_stub(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.StubWorkspaceAdapter
        )

    def test_flag_on_with_pat_returns_managed(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.ManagedAgentsAdapter
        )

    def test_flag_on_backend_devin_returns_devin(self, monkeypatch):
        """AFX-79: `AGENT_PE_BACKEND=devin` routes to DevinWorkspaceAdapter."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "devin")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.DevinWorkspaceAdapter
        )

    def test_flag_on_backend_managed_agents_still_default(self, monkeypatch):
        """Default AGENT_PE_BACKEND=managed_agents preserves pre-AFX-79
        behaviour. No surprise switches."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "managed_agents")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.ManagedAgentsAdapter
        )

    def test_unknown_backend_falls_back_to_managed_agents(self, monkeypatch):
        """Unknown backend value logs a warning and falls back, never
        silently switches to stub (that would hide a config typo)."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "cursor")
        assert isinstance(
            pe_workspace.resolve_adapter(), pe_workspace.ManagedAgentsAdapter
        )

    def test_route_label_overrides_default_backend(self, monkeypatch):
        """Per-label routing beats the global default. Spec carrying a
        routed label picks the mapped backend."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "managed_agents")
        monkeypatch.setattr(
            pe_workspace.settings,
            "AGENT_PE_BACKEND_ROUTE",
            "UX:devin, Portal:devin",
        )
        spec = _spec()
        spec.labels = ["UX", "Validator"]  # noqa: attribute-defined-outside-init
        assert isinstance(
            pe_workspace.resolve_adapter(spec=spec),
            pe_workspace.DevinWorkspaceAdapter,
        )

    def test_route_falls_through_on_no_label_match(self, monkeypatch):
        """Spec whose labels don't match any route entry uses the
        global default backend."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "managed_agents")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND_ROUTE", "UX:devin")
        spec = _spec()
        spec.labels = ["Validator", "Money-path"]  # noqa
        assert isinstance(
            pe_workspace.resolve_adapter(spec=spec),
            pe_workspace.ManagedAgentsAdapter,
        )

    def test_malformed_route_entries_are_tolerated(self, monkeypatch):
        """Routing config tolerates whitespace, trailing commas, and
        no-colon entries (logged + skipped) without raising."""
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "managed_agents")
        monkeypatch.setattr(
            pe_workspace.settings,
            "AGENT_PE_BACKEND_ROUTE",
            "  UX:devin ,bad_entry_no_colon, ,:missing_label,  ",
        )
        spec = _spec()
        spec.labels = ["UX"]  # noqa
        # UX:devin still works; other malformed entries skipped.
        assert isinstance(
            pe_workspace.resolve_adapter(spec=spec),
            pe_workspace.DevinWorkspaceAdapter,
        )


# ─────────────────────────────────────────────────────────────────────
# DevinWorkspaceAdapter — AFX-79
# ─────────────────────────────────────────────────────────────────────


class TestDevinAdapterDispatch:
    """Covers the HTTP contract against devin.ai/v3 — all requests
    patched, no network. Pins:
    - missing credentials → WORKSPACE_FAILED row + accepted=True
      (scan-loop don't-retry semantic)
    - happy path → RUNNING row + provider_run_id populated
    - HTTP error → WORKSPACE_FAILED row carrying body snippet
    - request exception → WORKSPACE_FAILED row
    - missing session id in payload → WORKSPACE_FAILED row
    - API key never appears in persisted summaries or log messages
    """

    def _enable(self, monkeypatch, *, api_key="cog_test", org_id="org_123"):
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "ghp_x")
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "devin")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", api_key)
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", org_id)
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_MAX_ACU_PER_SESSION", 5)
        # Raise dispatch caps so the budget check doesn't short-circuit.
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 50)

    def test_missing_api_key_fails_row_accepted_true(self, db, monkeypatch):
        self._enable(monkeypatch, api_key="")
        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True, "scan-loop semantic preserved"
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "DEVIN_API_KEY" in (row.summary or "")

    def test_missing_org_id_fails_row_accepted_true(self, db, monkeypatch):
        self._enable(monkeypatch, org_id="")
        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "DEVIN_ORG_ID" in (row.summary or "")

    def test_happy_path_records_session_id_and_flips_running(self, db, monkeypatch):
        self._enable(monkeypatch)

        class _Resp:
            status_code = 201
            text = ""

            def json(self_inner):
                return {"session_id": "sesn_dev_test_01", "status_enum": "working"}

        captured: dict = {}

        def _mock_post(url, *, headers, json, timeout):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return _Resp()

        monkeypatch.setattr(pe_workspace.requests, "post", _mock_post)

        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())

        assert result.accepted is True
        assert result.provider_run_id == "sesn_dev_test_01"
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.provider_run_id == "sesn_dev_test_01"
        assert row.adapter == "devin"

        # URL pins org id + v3 endpoint shape.
        assert captured["url"] == (
            "https://api.devin.ai/v3/organizations/org_123/sessions"
        )
        # Auth header carries the key (verify, then make sure it
        # doesn't leak into persisted fields below).
        assert captured["headers"]["Authorization"] == "Bearer cog_test"
        # max_acu honored.
        assert captured["json"]["limits"]["max_acu_limit"] == 5
        # Prompt carries target branch + repo reference + no secrets.
        prompt = captured["json"]["prompt"]
        assert "Base your PR against the `main` branch" in prompt
        assert "@widarecu/agentfx" in prompt
        assert "cog_test" not in prompt  # never bake the secret

        # Credential MUST NOT appear in the DB row's summary.
        assert "cog_test" not in (row.summary or "")

    def test_http_error_body_persisted_without_secret_leak(self, db, monkeypatch):
        self._enable(monkeypatch)

        class _Resp:
            status_code = 403
            text = '{"error": "forbidden: scope insufficient"}'

            def json(self_inner):
                raise AssertionError("don't parse non-2xx body as JSON")

        monkeypatch.setattr(pe_workspace.requests, "post", lambda *a, **k: _Resp())

        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "HTTP 403" in (row.summary or "")
        assert "scope insufficient" in (row.summary or "")
        assert "cog_test" not in (row.summary or "")

    def test_request_exception_handled(self, db, monkeypatch):
        self._enable(monkeypatch)

        def _boom(*a, **k):
            raise pe_workspace.requests.ConnectionError("devin down")

        monkeypatch.setattr(pe_workspace.requests, "post", _boom)

        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "ConnectionError" in (row.summary or "")

    def test_response_missing_session_id_fails(self, db, monkeypatch):
        self._enable(monkeypatch)

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {"status_enum": "working"}  # no session_id

        monkeypatch.setattr(pe_workspace.requests, "post", lambda *a, **k: _Resp())

        adapter = pe_workspace.DevinWorkspaceAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        row = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.id == result.workspace_run_id)
            .one()
        )
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "no session id" in (row.summary or "").lower()


class TestDevinPollRow:
    """Covers `_poll_devin_row` state transitions. HTTP patched."""

    def _row(self, *, session_id="sesn_poll_01"):
        return AgentWorkspaceRun(
            id=f"wsrun-{session_id}",
            pe_proposal_decision_key="k",
            adapter="devin",
            status=AgentWorkspaceRunStatus.RUNNING,
            provider_run_id=session_id,
            created_at=datetime.now(UTC),
            started_at=datetime.now(UTC),
        )

    def test_still_running_leaves_row_alone(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {"status_enum": "working"}

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "still_running"
        assert row.status == AgentWorkspaceRunStatus.RUNNING

    def test_idle_session_with_pr_flips_pr_open(self, monkeypatch):
        """AFX-134: a session waiting after its PR is done, not running."""
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {
                    "status_enum": "blocked",
                    "pull_request": {
                        "url": "https://github.com/widarecu/agentfx/pull/161"
                    },
                }

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "pr_open"
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.pr_number == 161

    def test_finished_with_pr_url_flips_pr_open(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ACU_USD_RATE", 2.5)

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {
                    "status_enum": "finished",
                    "pull_request": {
                        "url": "https://github.com/widarecu/agentfx/pull/999"
                    },
                    "acu_consumed": 2,
                }

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "pr_open"
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.pr_url == "https://github.com/widarecu/agentfx/pull/999"
        assert row.pr_number == 999
        assert row.llm_usd == 5.0  # 2 ACU × $2.50

    def test_finished_without_pr_flips_failed(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {"status_enum": "finished", "pull_request": None}

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "failed"
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED

    def test_404_marks_row_failed(self, monkeypatch):
        """Devin dropped the session (TTL / wrong org id) — don't poll
        this row forever, mark it failed so the sweeper + budget can
        reconcile."""
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 404
            text = ""

            def json(self_inner):
                return {}

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "failed"
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "404" in (row.summary or "")

    def test_transient_http_error_leaves_row_alone(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 500
            text = "oops"

            def json(self_inner):
                raise ValueError()

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "poll_error"
        assert row.status == AgentWorkspaceRunStatus.RUNNING

    def test_missing_api_key_returns_poll_error(self, monkeypatch):
        """No credential → can't poll. Row untouched; stuck-sweeper
        will reclaim on TTL if credentials don't come back."""
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "poll_error"
        assert row.status == AgentWorkspaceRunStatus.RUNNING

    def test_missing_org_id_returns_poll_error(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "")
        row = self._row()
        outcome = pe_workspace._poll_devin_row(row, now=datetime.now(UTC))
        assert outcome == "poll_error"
        assert row.status == AgentWorkspaceRunStatus.RUNNING


# ─────────────────────────────────────────────────────────────────────
# sweep_stuck_runs
# ─────────────────────────────────────────────────────────────────────


class TestSweepStuckRuns:
    def test_old_running_rows_are_reclaimed(self, db):
        old = datetime.now(UTC) - timedelta(hours=5)
        db.add(
            AgentWorkspaceRun(
                id="stuck",
                pe_proposal_decision_key="k_stuck",
                adapter="managed_agents",
                status=AgentWorkspaceRunStatus.RUNNING,
                started_at=old,
                created_at=old,
            )
        )
        db.commit()
        reclaimed = pe_workspace.sweep_stuck_runs(db)
        assert reclaimed == 1
        row = db.query(AgentWorkspaceRun).filter(AgentWorkspaceRun.id == "stuck").one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "exceeded 4h TTL" in (row.summary or "")

    def test_fresh_running_rows_are_left_alone(self, db):
        fresh = datetime.now(UTC) - timedelta(minutes=10)
        db.add(
            AgentWorkspaceRun(
                id="active",
                pe_proposal_decision_key="k_active",
                adapter="managed_agents",
                status=AgentWorkspaceRunStatus.RUNNING,
                started_at=fresh,
                created_at=fresh,
            )
        )
        db.commit()
        reclaimed = pe_workspace.sweep_stuck_runs(db)
        assert reclaimed == 0
        row = db.query(AgentWorkspaceRun).filter(AgentWorkspaceRun.id == "active").one()
        assert row.status == AgentWorkspaceRunStatus.RUNNING


# ─────────────────────────────────────────────────────────────────────
# ManagedAgentsAdapter — real SDK path (v0.8.1 C.2 Phase 2b)
# ─────────────────────────────────────────────────────────────────────


class TestManagedAgentsAdapterSDK:
    """Covers the real `sessions.create` + `events.send` path. The
    SDK itself is patched — these are unit tests for the dispatch
    glue, not integration tests against Anthropic."""

    def _configure_settings(self, monkeypatch):
        monkeypatch.setattr(
            pe_workspace.settings, "AGENT_PE_WORKSPACE_AGENT_ID", "agent_abc"
        )
        monkeypatch.setattr(
            pe_workspace.settings,
            "AGENT_PE_WORKSPACE_ENVIRONMENT_ID",
            "env_xyz",
        )
        monkeypatch.setattr(
            pe_workspace.settings, "AGENT_PE_WORKSPACE_VAULT_ID", "vault_123"
        )
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", _FAKE_PAT)

    def test_missing_github_token_degrades_without_sdk_call(self, db, monkeypatch):
        """No PAT → the sandbox couldn't push, so don't burn a session."""
        self._configure_settings(monkeypatch)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "")
        result = pe_workspace.ManagedAgentsAdapter().dispatch(db, spec=_spec())
        assert result.accepted is True
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "GITHUB_TOKEN" in (row.summary or "")
        assert row.provider_run_id is None

    def test_missing_agent_id_degrades_without_sdk_call(self, db, monkeypatch):
        """Any missing ID → row persisted as WORKSPACE_FAILED with an
        operator-readable summary. No SDK call is made."""
        self._configure_settings(monkeypatch)
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_AGENT_ID", "")
        adapter = pe_workspace.ManagedAgentsAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True  # Row persisted
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "AGENT_PE_WORKSPACE_AGENT_ID" in (row.summary or "")
        assert row.provider_run_id is None  # No session created

    def test_happy_path_creates_session_and_sends_message(self, db, monkeypatch):
        from unittest.mock import MagicMock

        self._configure_settings(monkeypatch)

        session = MagicMock()
        session.id = "sess_opus5_xyz"
        fake_client = MagicMock()
        fake_client.beta.sessions.create.return_value = session

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        adapter = pe_workspace.ManagedAgentsAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        assert result.provider_run_id == "sess_opus5_xyz"

        # SDK was called with the expected args
        fake_client.beta.sessions.create.assert_called_once()
        kwargs = fake_client.beta.sessions.create.call_args.kwargs
        # 2026-11-01 fix: agent discriminated union needs `type`.
        # The staging deploy of this adapter without `type` returned
        # 400 `agent.selector.type: Field required` from the API.
        assert kwargs["agent"] == {"type": "agent", "id": "agent_abc"}
        assert kwargs["environment_id"] == "env_xyz"
        assert kwargs["vault_ids"] == ["vault_123"]
        assert kwargs["title"] == "2026-10-15-fix-order-dedup"
        # AFX-73: the repo must be mounted as a github_repository
        # resource with the PAT — that's what makes `git push` work
        # inside the sandbox.
        assert kwargs["resources"] == [
            {
                "type": "github_repository",
                "url": "https://github.com/widarecu/agentfx",
                "authorization_token": _FAKE_PAT,
                "mount_path": "/workspace/agentfx",
                "checkout": {"type": "branch", "name": "main"},
            }
        ]

        fake_client.beta.sessions.events.send.assert_called_once()
        events_kwargs = fake_client.beta.sessions.events.send.call_args.kwargs
        assert events_kwargs["session_id"] == "sess_opus5_xyz"
        # 2026-11-02 fix: Managed Agents events API wants
        # dot-separated event type names. `user_message` returned
        # 400 on every live dispatch, which is why no session ever
        # received its kickoff + no PR was ever opened.
        assert events_kwargs["events"][0]["type"] == "user.message"
        kickoff = events_kwargs["events"][0]["content"][0]["text"]
        assert kickoff.startswith("# Task: ...")
        assert "/workspace/agentfx" in kickoff
        assert "git push -u origin" in kickoff
        assert "Do NOT `git clone`" in kickoff
        assert _FAKE_PAT not in kickoff

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.provider_run_id == "sess_opus5_xyz"
        assert row.started_at is not None

    def test_sessions_create_exception_marks_failed(self, db, monkeypatch):
        from unittest.mock import MagicMock

        self._configure_settings(monkeypatch)
        fake_client = MagicMock()
        fake_client.beta.sessions.create.side_effect = RuntimeError("503")

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        adapter = pe_workspace.ManagedAgentsAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        assert "sessions_create_failed" in result.reason

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert row.provider_run_id is None
        assert "sessions.create failed" in (row.summary or "")

    @pytest.mark.parametrize("during_kickoff", [False, True])
    def test_billing_rejection_pauses_dispatch_and_emits_funding_event(
        self, db, monkeypatch, caplog, during_kickoff
    ):
        import anthropic
        from unittest.mock import MagicMock

        self._configure_settings(monkeypatch)
        fake_client = MagicMock()
        fake_client.beta.sessions.create.return_value.id = "sess_billing"
        error = RuntimeError("Your credit balance is too low")
        error.status_code = 400
        if during_kickoff:
            fake_client.beta.sessions.events.send.side_effect = error
        else:
            fake_client.beta.sessions.create.side_effect = error
        monkeypatch.setattr(anthropic, "Anthropic", lambda **_: fake_client)

        result = pe_workspace.ManagedAgentsAdapter().dispatch(db, spec=_spec())

        assert result.reason == "billing_error"
        assert result.provider_run_id == ("sess_billing" if during_kickoff else None)
        assert pe_workspace.billing_pause_until(db) is not None
        assert any(
            getattr(record, "funding_event", None) == "anthropic_billing"
            for record in caplog.records
        )

    def test_sessions_create_exception_never_leaks_pat(self, db, monkeypatch, caplog):
        """AFX-73: the PAT rides on the sessions.create request. If the
        SDK error echoes it, it must not reach the row summary (copied
        into Linear comments) or the logs."""
        import logging
        from unittest.mock import MagicMock

        self._configure_settings(monkeypatch)
        fake_client = MagicMock()
        fake_client.beta.sessions.create.side_effect = RuntimeError(
            f"400 invalid resources[0].authorization_token={_FAKE_PAT} "
            "other=ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        )

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        with caplog.at_level(logging.DEBUG):
            pe_workspace.ManagedAgentsAdapter().dispatch(db, spec=_spec())

        row = db.query(AgentWorkspaceRun).one()
        assert _FAKE_PAT not in (row.summary or "")
        assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in (row.summary or "")
        assert "[REDACTED]" in (row.summary or "")
        assert _FAKE_PAT not in caplog.text
        assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in caplog.text

    def test_events_send_exception_preserves_session_id(self, db, monkeypatch):
        """If the kickoff message fails, the row keeps the session id
        so the operator can inspect the orphan in the console."""
        from unittest.mock import MagicMock

        self._configure_settings(monkeypatch)
        session = MagicMock()
        session.id = "sess_orphan"
        fake_client = MagicMock()
        fake_client.beta.sessions.create.return_value = session
        fake_client.beta.sessions.events.send.side_effect = RuntimeError("network blip")

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        adapter = pe_workspace.ManagedAgentsAdapter()
        result = adapter.dispatch(db, spec=_spec())
        assert result.accepted is True
        assert result.provider_run_id == "sess_orphan"

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert row.provider_run_id == "sess_orphan"
        assert "events.send failed" in (row.summary or "")


# ─────────────────────────────────────────────────────────────────────
# poll_running_dispatches
# ─────────────────────────────────────────────────────────────────────


class TestPollRunningDispatches:
    """Status polling — the loop that transitions RUNNING to a
    terminal state once the Managed Agents session wraps up."""

    def _seed_running(
        self, db, *, session_id="sess_abc", status_at=None
    ) -> AgentWorkspaceRun:
        from datetime import datetime as _dt

        row = AgentWorkspaceRun(
            id="ws_running",
            pe_proposal_decision_key="pe_proposal_xyz",
            adapter="managed_agents",
            status=AgentWorkspaceRunStatus.RUNNING,
            provider_run_id=session_id,
            started_at=status_at or _dt.now(UTC),
            created_at=status_at or _dt.now(UTC),
        )
        db.add(row)
        db.commit()
        return row

    def test_terminated_with_pr_url_transitions_to_pr_open(self, db, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(
                ok=True, url="https://github.com/widarecu/agentfx/pull/42"
            ),
        )
        self._seed_running(db)

        session_resp = SimpleNamespace(status="terminated")
        events_resp = SimpleNamespace(
            data=[
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text="PR opened: https://github.com/widarecu/agentfx/pull/42"
                        )
                    ]
                )
            ]
        )
        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = session_resp
        fake_client.beta.sessions.events.list.return_value = events_resp

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["checked"] == 1
        assert counts["pr_open"] == 1

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.pr_url == "https://github.com/widarecu/agentfx/pull/42"
        assert row.pr_number == 42

    def test_still_running_leaves_row_untouched(self, db, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        self._seed_running(db)

        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="running"
        )

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["checked"] == 1
        assert counts["pr_open"] == 0

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.RUNNING

    def test_terminated_without_pr_or_tests_marks_failed(self, db, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        self._seed_running(db)

        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="terminated"
        )
        fake_client.beta.sessions.events.list.return_value = SimpleNamespace(data=[])

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["failed"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED

    def test_summary_tail_redacts_tokens(self, db, monkeypatch):
        """AFX-73: event text is copied into the row summary (and from
        there into Linear comments) — a token the agent echoed must not
        survive."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        self._seed_running(db)
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", _FAKE_PAT)
        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="terminated"
        )
        fake_client.beta.sessions.events.list.return_value = SimpleNamespace(
            data=[SimpleNamespace(content=f"GITHUB_TOKEN={_FAKE_PAT}")]
        )

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        pe_workspace.poll_running_dispatches(db)
        row = db.query(AgentWorkspaceRun).one()
        assert _FAKE_PAT not in (row.summary or "")
        assert "GITHUB_TOKEN=[REDACTED]" in (row.summary or "")

    def test_retrieve_exception_leaves_row_untouched(self, db, monkeypatch):
        from unittest.mock import MagicMock

        self._seed_running(db)

        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.side_effect = RuntimeError("blip")

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["checked"] == 1
        row = db.query(AgentWorkspaceRun).one()
        # Transient retrieve failure → leave as RUNNING for next tick.
        assert row.status == AgentWorkspaceRunStatus.RUNNING

    def test_needs_design_pr_flags_linear(self, db, monkeypatch):
        """When the session opens a `[NEEDS DESIGN]` PR, the poll
        loop must call `flag_needs_design` with the Linear
        identifier + PR URL — so Wilson sees the question in his
        Linear needs-wilson queue, not just in GitHub."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(
                ok=True, url="https://github.com/widarecu/agentfx/pull/99"
            ),
        )
        row = self._seed_running(db, session_id="sess_design")
        row.linear_issue_identifier = "AFX-888"
        db.commit()

        session_resp = SimpleNamespace(status="terminated")
        # The events text includes both the `gh pr create` title echo
        # (with [NEEDS DESIGN]) and a PR URL. The poll loop should
        # detect the prefix and call flag_needs_design.
        events_resp = SimpleNamespace(
            data=[
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text=(
                                "gh pr create --title '[NEEDS DESIGN] AFX-888: "
                                "which fee model should the simulator use?' ...\n"
                                "PR opened: https://github.com/widarecu/agentfx/pull/99"
                            )
                        )
                    ]
                )
            ]
        )
        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = session_resp
        fake_client.beta.sessions.events.list.return_value = events_resp

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        flag_calls = []

        def _spy_flag(issue_id, *, pr_url):
            flag_calls.append({"issue_id": issue_id, "pr_url": pr_url})
            return True

        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.flag_needs_design", _spy_flag
        )

        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["pr_open"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.pr_url == "https://github.com/widarecu/agentfx/pull/99"

        assert len(flag_calls) == 1
        assert flag_calls[0]["issue_id"] == "AFX-888"
        assert "/pull/99" in flag_calls[0]["pr_url"]

    def test_normal_pr_does_not_flag_linear(self, db, monkeypatch):
        """A plain PR without `[NEEDS DESIGN]` must NOT fire the
        needs-design handoff — otherwise every PR would get labeled
        `needs-wilson` and auto-merge would stall."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        monkeypatch.setattr(
            pe_workspace.BranchPrFinder,
            "find",
            lambda self, branch: pe_workspace.BranchPr(
                ok=True, url="https://github.com/widarecu/agentfx/pull/100"
            ),
        )
        row = self._seed_running(db, session_id="sess_normal")
        row.linear_issue_identifier = "AFX-889"
        db.commit()

        session_resp = SimpleNamespace(status="terminated")
        events_resp = SimpleNamespace(
            data=[
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text=(
                                "PR opened: https://github.com/widarecu/agentfx/pull/100"
                            )
                        )
                    ]
                )
            ]
        )
        fake_client = MagicMock()
        fake_client.beta.sessions.retrieve.return_value = session_resp
        fake_client.beta.sessions.events.list.return_value = events_resp

        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: fake_client, raising=True)

        flag_calls = []
        monkeypatch.setattr(
            "agentfx.agents.fleet.linear_pe_queue.flag_needs_design",
            lambda issue_id, *, pr_url: flag_calls.append(issue_id) or True,
        )

        pe_workspace.poll_running_dispatches(db)
        assert flag_calls == []


class TestRedactSecrets:
    def test_redacts_configured_pat(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "plain-secret-value")
        assert (
            pe_workspace._redact_secrets("token=plain-secret-value end")
            == "token=[REDACTED] end"
        )

    @pytest.mark.parametrize(
        "token",
        [
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "ghs_abcdefghijklmnopqrstuvwxyz0123456789",
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        ],
    )
    def test_redacts_github_token_shapes(self, monkeypatch, token):
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "")
        out = pe_workspace._redact_secrets(f"saw {token} here")
        assert token not in out
        assert out == "saw [REDACTED] here"

    def test_redacts_credentials_in_urls(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "")
        out = pe_workspace._redact_secrets(
            "remote https://x-access-token:s3cr3t@github.com/widarecu/agentfx"
        )
        assert "s3cr3t" not in out
        assert "https://[REDACTED]@github.com/widarecu/agentfx" in out

    def test_leaves_normal_text_alone(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", "")
        text = "PR opened: https://github.com/widarecu/agentfx/pull/42"
        assert pe_workspace._redact_secrets(text) == text


class TestClassifySessionOutcome:
    def test_detects_github_pr_url(self):
        s, url = pe_workspace._classify_session_outcome(
            "created branch\nPR: https://github.com/widarecu/agentfx/pull/99 ready"
        )
        assert s == AgentWorkspaceRunStatus.PR_OPEN
        assert url == "https://github.com/widarecu/agentfx/pull/99"

    def test_last_pr_url_wins(self):
        s, url = pe_workspace._classify_session_outcome(
            "https://github.com/a/b/pull/1\nredirect\nhttps://github.com/a/b/pull/2"
        )
        assert s == AgentWorkspaceRunStatus.PR_OPEN
        assert url.endswith("/pull/2")

    def test_tests_failed_signal(self):
        s, url = pe_workspace._classify_session_outcome(
            "ran make test-unit — pytest exit code 1\nstopping"
        )
        assert s == AgentWorkspaceRunStatus.TESTS_FAILED
        assert url is None

    def test_unknown_falls_through_to_failed(self):
        s, url = pe_workspace._classify_session_outcome("some random tail text")
        assert s == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert url is None


# ─────────────────────────────────────────────────────────────────────
# AFX-72 — session hygiene: cancel on sweep, cost cap, Linear recovery
# ─────────────────────────────────────────────────────────────────────


class TestSessionHygiene:
    """Sweeper TTL and per-session cost cap share one path: cancel the
    Managed Agents session, flip the row to WORKSPACE_FAILED, and run
    Linear hygiene (Ready + comment, or needs-wilson on a repeat)."""

    @staticmethod
    def _sessions_without_cancel():
        """SDK 2.x shape: no `sessions.cancel`; interrupt + archive."""
        from unittest.mock import MagicMock

        client = MagicMock()
        client.beta.sessions = MagicMock(
            spec=["retrieve", "events", "archive", "delete", "create"]
        )
        return client

    @staticmethod
    def _patch_client(monkeypatch, client):
        import anthropic as _anth

        monkeypatch.setattr(_anth, "Anthropic", lambda **_kw: client, raising=True)

    @staticmethod
    def _patch_linear(monkeypatch):
        from agentfx.agents.fleet import linear_pe_queue

        calls: list[dict] = []

        def _fake(identifier, *, comment_body, escalate):
            calls.append(
                {"identifier": identifier, "body": comment_body, "escalate": escalate}
            )
            return True

        monkeypatch.setattr(linear_pe_queue, "handle_stuck_session_failure", _fake)
        return calls

    @staticmethod
    def _seed(
        db,
        *,
        row_id,
        started_at,
        status=AgentWorkspaceRunStatus.RUNNING,
        summary=None,
        identifier="AFX-40",
        session_id=None,
    ):
        row = AgentWorkspaceRun(
            id=row_id,
            pe_proposal_decision_key=identifier or f"k_{row_id}",
            linear_issue_identifier=identifier,
            adapter="managed_agents",
            status=status,
            provider_run_id=session_id or f"sesn_{row_id}",
            summary=summary,
            started_at=started_at,
            created_at=started_at,
        )
        db.add(row)
        db.commit()
        return row

    def _run_cost_cap(self, db, monkeypatch, client, *, input_tokens=150_000):
        from types import SimpleNamespace

        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="running",
            usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=2_000),
        )
        self._patch_client(monkeypatch, client)
        return pe_workspace.poll_running_dispatches(db)

    # ── C: sweeper cancels ──────────────────────────────────────────

    def test_sweep_cancels_session_and_runs_linear_hygiene(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        self._seed(
            db,
            row_id="stuck",
            session_id="sesn_01Gu",
            started_at=datetime.now(UTC) - timedelta(hours=5),
        )

        assert pe_workspace.sweep_stuck_runs(db) == 1

        client.beta.sessions.events.send.assert_called_once_with(
            session_id="sesn_01Gu", events=[{"type": "user.interrupt"}]
        )
        client.beta.sessions.archive.assert_called_once_with(session_id="sesn_01Gu")
        client.beta.sessions.delete.assert_not_called()
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "exceeded 4h TTL" in row.summary
        assert len(calls) == 1
        assert calls[0]["identifier"] == "AFX-40"
        assert calls[0]["escalate"] is False
        body = calls[0]["body"]
        assert "sesn_01Gu" in body
        assert "TTL" in body
        assert "Dispatched:" in body and "Duration: 5h" in body
        assert "does not roll it back" in body
        assert "needs-wilson" in body

    def _seed_devin(self, db, monkeypatch, body):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return body

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._seed(
            db,
            row_id="devin-stuck",
            session_id="5598f3b0",
            identifier="AFX-121",
            started_at=datetime.now(UTC) - timedelta(hours=5),
        )
        row.adapter = "devin"
        db.commit()

    def test_sweep_spares_devin_session_whose_pr_opened(self, db, monkeypatch):
        """AFX-134: AFX-121/122 were reclaimed 4h after their PRs merged."""
        calls = self._patch_linear(monkeypatch)
        self._seed_devin(
            db,
            monkeypatch,
            {
                "status_enum": "blocked",
                "pull_request": {"url": "https://github.com/widarecu/agentfx/pull/161"},
            },
        )
        assert pe_workspace.sweep_stuck_runs(db) == 0
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert calls == []

    def test_sweep_still_reclaims_devin_session_without_pr(self, db, monkeypatch):
        calls = self._patch_linear(monkeypatch)
        self._seed_devin(db, monkeypatch, {"status_enum": "working"})
        assert pe_workspace.sweep_stuck_runs(db) == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert [c["identifier"] for c in calls] == ["AFX-121"]

    def test_pr_open_session_cost_refreshes_until_it_ends(self, db, monkeypatch):
        """AFX-135: spend after the PR opens still counts toward the cap."""
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ACU_USD_RATE", 2.0)
        pr = {"url": "https://github.com/widarecu/agentfx/pull/9"}
        replies = iter(
            [
                {"status_enum": "working", "pull_request": pr, "acu_consumed": 1},
                {"status_enum": "blocked", "pull_request": pr, "acu_consumed": 3},
                {"status_enum": "finished", "pull_request": pr, "acu_consumed": 4},
            ]
        )

        class _Resp:
            status_code = 200
            text = "{}"

            def __init__(self):
                self.body = next(replies)

            def json(self_inner):
                return self_inner.body

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._seed(
            db,
            row_id="devin-pr",
            session_id="5598f3b0",
            identifier="AFX-140",
            started_at=datetime.now(UTC),
        )
        row.adapter = "devin"
        db.commit()

        assert pe_workspace.poll_running_dispatches(db)["pr_open"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.llm_usd == 2.0 and row.ended_at is None

        assert pe_workspace.poll_running_dispatches(db)["pr_open"] == 0
        assert db.query(AgentWorkspaceRun).one().llm_usd == 6.0

        pe_workspace.poll_running_dispatches(db)
        row = db.query(AgentWorkspaceRun).one()
        assert row.llm_usd == 8.0 and row.ended_at is not None
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert pe_workspace.poll_running_dispatches(db)["checked"] == 0

    def test_pr_open_session_gone_keeps_pr_open(self, db, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_x")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test")

        class _Resp:
            status_code = 404
            text = ""

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        row = self._seed(
            db,
            row_id="devin-gone",
            session_id="5598f3b1",
            identifier="AFX-141",
            started_at=datetime.now(UTC),
        )
        row.adapter = "devin"
        row.status = AgentWorkspaceRunStatus.PR_OPEN
        db.commit()
        pe_workspace.poll_running_dispatches(db)
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.ended_at is not None

    def test_sweep_prefers_sessions_cancel_when_sdk_has_it(self, db, monkeypatch):
        from unittest.mock import MagicMock

        client = MagicMock()
        self._patch_client(monkeypatch, client)
        self._patch_linear(monkeypatch)
        self._seed(
            db,
            row_id="stuck",
            session_id="sesn_x",
            started_at=datetime.now(UTC) - timedelta(hours=5),
        )

        pe_workspace.sweep_stuck_runs(db)

        client.beta.sessions.cancel.assert_called_once_with(session_id="sesn_x")

    def test_sweep_cancel_failure_still_flips_row(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        client.beta.sessions.events.send.side_effect = RuntimeError(
            "already terminated"
        )
        client.beta.sessions.archive.side_effect = ConnectionError("network")
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        self._seed(
            db, row_id="stuck", started_at=datetime.now(UTC) - timedelta(hours=5)
        )

        assert pe_workspace.sweep_stuck_runs(db) == 1

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert len(calls) == 1
        assert "cancel failed" in calls[0]["body"]

    def test_sweep_linear_failure_never_raises(self, db, monkeypatch):
        from agentfx.agents.fleet import linear_pe_queue

        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)

        def _boom(*_a, **_kw):
            raise RuntimeError("linear down")

        monkeypatch.setattr(linear_pe_queue, "handle_stuck_session_failure", _boom)
        self._seed(
            db, row_id="stuck", started_at=datetime.now(UTC) - timedelta(hours=5)
        )

        assert pe_workspace.sweep_stuck_runs(db) == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED

    def test_sweep_skips_linear_without_identifier(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        self._seed(
            db,
            row_id="stuck",
            identifier=None,
            started_at=datetime.now(UTC) - timedelta(hours=5),
        )

        assert pe_workspace.sweep_stuck_runs(db) == 1
        assert calls == []

    # ── B: cost cap ─────────────────────────────────────────────────

    def test_cost_cap_behaves_like_ttl(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        calls = self._patch_linear(monkeypatch)
        self._seed(
            db,
            row_id="spender",
            session_id="sesn_spend",
            started_at=datetime.now(UTC) - timedelta(minutes=30),
        )

        counts = self._run_cost_cap(db, monkeypatch, client)

        assert counts["failed"] == 1
        client.beta.sessions.events.send.assert_called_once_with(
            session_id="sesn_spend", events=[{"type": "user.interrupt"}]
        )
        client.beta.sessions.archive.assert_called_once_with(session_id="sesn_spend")
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "[cost-cap] exceeded 100000 tokens" in row.summary
        assert row.ended_at is not None
        assert len(calls) == 1
        assert calls[0]["escalate"] is False
        assert "cost-cap" in calls[0]["body"]
        assert "sesn_spend" in calls[0]["body"]

    def test_output_tokens_over_cap_also_trips(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        self._patch_linear(monkeypatch)
        self._seed(db, row_id="spender", started_at=datetime.now(UTC))
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="idle",
            usage=SimpleNamespace(input_tokens=10, output_tokens=100_001),
        )
        self._patch_client(monkeypatch, client)

        pe_workspace.poll_running_dispatches(db)

        assert db.query(AgentWorkspaceRun).one().status == (
            AgentWorkspaceRunStatus.WORKSPACE_FAILED
        )

    def test_under_cap_leaves_row_running(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        calls = self._patch_linear(monkeypatch)
        self._seed(db, row_id="ok", started_at=datetime.now(UTC))

        self._run_cost_cap(db, monkeypatch, client, input_tokens=99_000)

        assert (
            db.query(AgentWorkspaceRun).one().status == AgentWorkspaceRunStatus.RUNNING
        )
        client.beta.sessions.archive.assert_not_called()
        assert calls == []

    def test_cap_is_settings_driven(self, db, monkeypatch):
        from agentfx.api.core.config import settings

        monkeypatch.setattr(settings, "AGENT_PE_WORKSPACE_MAX_TOKENS_PER_SESSION", 0)
        client = self._sessions_without_cancel()
        self._patch_linear(monkeypatch)
        self._seed(db, row_id="ok", started_at=datetime.now(UTC))

        self._run_cost_cap(db, monkeypatch, client, input_tokens=10_000_000)

        assert (
            db.query(AgentWorkspaceRun).one().status == AgentWorkspaceRunStatus.RUNNING
        )

    # ── AFX-241: the cap counts one turn, not the session's lifetime ──

    def test_resumed_session_cap_counts_only_this_turn(self, db, monkeypatch):
        """AFX-235's session was resumed for review feedback with 99k output
        tokens already spent; the first poll after the resume saw 101,330
        cumulative and killed it within a minute."""
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        calls = self._patch_linear(monkeypatch)
        row = self._seed(db, row_id="resumed", started_at=datetime.now(UTC))
        row.session_input_tokens_at_start = 170
        row.session_output_tokens_at_start = 99_000
        db.commit()
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="running",
            usage=SimpleNamespace(input_tokens=176, output_tokens=101_330),
        )
        self._patch_client(monkeypatch, client)

        counts = pe_workspace.poll_running_dispatches(db)

        assert counts["failed"] == 0
        assert (
            db.query(AgentWorkspaceRun).one().status == AgentWorkspaceRunStatus.RUNNING
        )
        client.beta.sessions.archive.assert_not_called()
        assert calls == []

    def test_resumed_session_over_cap_in_this_turn_trips(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        calls = self._patch_linear(monkeypatch)
        row = self._seed(db, row_id="resumed", started_at=datetime.now(UTC))
        row.session_input_tokens_at_start = 100
        row.session_output_tokens_at_start = 50_000
        db.commit()
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="running",
            usage=SimpleNamespace(input_tokens=300, output_tokens=150_001),
        )
        self._patch_client(monkeypatch, client)

        counts = pe_workspace.poll_running_dispatches(db)

        assert counts["failed"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert (
            "[cost-cap] exceeded 100000 tokens in this turn "
            "(input=200, output=100001)" in row.summary
        )
        client.beta.sessions.archive.assert_called_once_with(session_id="sesn_resumed")
        assert len(calls) == 1

    def test_resume_records_session_totals_for_the_cap(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        row = self._seed(
            db,
            row_id="idle",
            status=AgentWorkspaceRunStatus.PR_OPEN,
            started_at=datetime.now(UTC) - timedelta(hours=1),
        )
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="idle",
            archived_at=None,
            usage=SimpleNamespace(input_tokens=176, output_tokens=99_000),
        )

        ok, reason = pe_workspace.resume_managed_session(
            db, row=row, message="Review feedback", client=client
        )

        assert (ok, reason) == (True, "resumed")
        db.refresh(row)
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert row.session_input_tokens_at_start == 176
        assert row.session_output_tokens_at_start == 99_000

    def test_resume_into_running_turn_keeps_its_budget(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        row = self._seed(
            db,
            row_id="busy",
            status=AgentWorkspaceRunStatus.RUNNING,
            started_at=datetime.now(UTC) - timedelta(minutes=30),
        )
        row.session_input_tokens_at_start = 10
        row.session_output_tokens_at_start = 20_000
        db.commit()
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="running",
            archived_at=None,
            usage=SimpleNamespace(input_tokens=200, output_tokens=120_001),
        )

        ok, _ = pe_workspace.resume_managed_session(
            db, row=row, message="Review feedback", client=client
        )

        assert ok is True
        db.refresh(row)
        assert row.session_input_tokens_at_start == 10
        assert row.session_output_tokens_at_start == 20_000

    def test_reply_to_waiting_session_starts_a_new_turn(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        row = self._seed(
            db,
            row_id="waiting",
            status=AgentWorkspaceRunStatus.RUNNING,
            started_at=datetime.now(UTC) - timedelta(minutes=30),
        )
        row.session_input_tokens_at_start = 10
        row.session_output_tokens_at_start = 20_000
        db.commit()
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="idle",
            archived_at=None,
            usage=SimpleNamespace(input_tokens=200, output_tokens=95_000),
        )

        ok, _ = pe_workspace.resume_managed_session(
            db, row=row, message="Wilson's reply", client=client
        )

        assert ok is True
        db.refresh(row)
        assert row.session_input_tokens_at_start == 200
        assert row.session_output_tokens_at_start == 95_000

    def test_resume_without_usage_records_zero_totals(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        row = self._seed(
            db,
            row_id="idle",
            status=AgentWorkspaceRunStatus.PR_OPEN,
            started_at=datetime.now(UTC) - timedelta(hours=1),
        )
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="idle", archived_at=None
        )

        ok, _ = pe_workspace.resume_managed_session(
            db, row=row, message="CI failed", client=client
        )

        assert ok is True
        db.refresh(row)
        assert row.session_input_tokens_at_start == 0
        assert row.session_output_tokens_at_start == 0

    # ── D: second consecutive stuck session escalates ───────────────

    def test_second_consecutive_stuck_session_escalates(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        now = datetime.now(UTC)
        self._seed(
            db,
            row_id="first",
            status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
            summary="[cost-cap] exceeded 100000 tokens (input=150000, output=10)",
            started_at=now - timedelta(hours=10),
        )
        self._seed(db, row_id="second", started_at=now - timedelta(hours=5))

        pe_workspace.sweep_stuck_runs(db, now=now)

        assert len(calls) == 1
        assert calls[0]["escalate"] is True
        assert "needs-wilson" in calls[0]["body"]
        assert "not retrying" in calls[0]["body"].lower()

    def test_prior_success_does_not_escalate(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        now = datetime.now(UTC)
        self._seed(
            db,
            row_id="first",
            status=AgentWorkspaceRunStatus.PR_OPEN,
            started_at=now - timedelta(hours=10),
        )
        self._seed(db, row_id="second", started_at=now - timedelta(hours=5))

        pe_workspace.sweep_stuck_runs(db, now=now)

        assert calls[0]["escalate"] is False

    def test_other_ticket_failure_does_not_escalate(self, db, monkeypatch):
        client = self._sessions_without_cancel()
        self._patch_client(monkeypatch, client)
        calls = self._patch_linear(monkeypatch)
        now = datetime.now(UTC)
        self._seed(
            db,
            row_id="other",
            identifier="AFX-41",
            status=AgentWorkspaceRunStatus.WORKSPACE_FAILED,
            summary="[sweeper] exceeded 4h TTL, marked WORKSPACE_FAILED",
            started_at=now - timedelta(hours=10),
        )
        self._seed(db, row_id="mine", started_at=now - timedelta(hours=5))

        pe_workspace.sweep_stuck_runs(db, now=now)

        assert calls[0]["identifier"] == "AFX-40"
        assert calls[0]["escalate"] is False

    # ── Publish failed after fallbacks ──────────────────────────────

    def test_publish_failed_marker_runs_linear_hygiene(self, db, monkeypatch):
        from types import SimpleNamespace

        client = self._sessions_without_cancel()
        calls = self._patch_linear(monkeypatch)
        self._seed(db, row_id="pub", started_at=datetime.now(UTC))
        client.beta.sessions.retrieve.return_value = SimpleNamespace(
            status="terminated"
        )
        client.beta.sessions.events.list.return_value = SimpleNamespace(
            data=[
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text="git push rejected.\nPUBLISH FAILED AFTER FALLBACKS\n<patch>"
                        )
                    ]
                )
            ]
        )
        self._patch_client(monkeypatch, client)

        counts = pe_workspace.poll_running_dispatches(db)

        assert counts["failed"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert "[publish-failed] publish failed after fallbacks" in row.summary
        assert len(calls) == 1
        assert "publish failed after fallbacks" in calls[0]["body"]

    def test_publish_failed_instruction_text_does_not_trigger(self):
        narrative = (
            "4. If even that PR cannot be opened, end your final message with "
            "a line that reads exactly `PUBLISH FAILED AFTER FALLBACKS`, ..."
        )
        assert pe_workspace._detect_publish_failed(narrative) is False
        assert (
            pe_workspace._detect_publish_failed(
                "done\nPUBLISH FAILED AFTER FALLBACKS\n"
            )
            is True
        )


# ─────────────────────────────────────────────────────────────────────
# Devin v3 polling + consecutive 401/403 fail-fast / alert / pause (AFX-150)
# ─────────────────────────────────────────────────────────────────────


class TestDevinPollV3AndAuthGuard:
    """Covers AFX-150: v3 org session endpoint + schema, consecutive 401/403
    fail-fast, Linear escalation, one-shot Wilson alert, single-403 recovery,
    and Devin dispatch pause/resume."""

    def _seed_devin_row(
        self,
        db,
        *,
        row_id="devin-row-1",
        session_id="a6d66d71a2c149f79b2dd93adc9ef3a7",
        identifier="AFX-150",
        status=AgentWorkspaceRunStatus.RUNNING,
    ) -> AgentWorkspaceRun:
        now = datetime.now(UTC)
        row = AgentWorkspaceRun(
            id=row_id,
            pe_proposal_decision_key=identifier,
            linear_issue_identifier=identifier,
            adapter="devin",
            status=status,
            provider_run_id=session_id,
            created_at=now,
            started_at=now,
        )
        db.add(row)
        db.commit()
        return row

    def _patch_creds(self, monkeypatch):
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_API_KEY", "cog_test_key")
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ORG_ID", "org-test-123")

    def _patch_linear(self, monkeypatch):
        from agentfx.agents.fleet import linear_pe_queue

        calls: list[dict] = []

        def fake_handle(identifier, *, comment_body, escalate):
            calls.append(
                {
                    "identifier": identifier,
                    "body": comment_body,
                    "escalate": escalate,
                }
            )
            return True

        monkeypatch.setattr(
            linear_pe_queue, "handle_stuck_session_failure", fake_handle
        )
        return calls

    def _patch_alerts(self, monkeypatch):
        from agentfx.notifications import email as email_mod

        sent: list[dict] = []

        def fake_send(*, agent_role, subject, body, html_body=None):
            sent.append({"agent_role": agent_role, "subject": subject, "body": body})
            return True

        monkeypatch.setattr(email_mod, "send_agent_message", fake_send)
        return sent

    def test_v3_endpoint_url_and_response_schema(self, db, monkeypatch):
        """Poller calls GET /v3/organizations/{org_id}/sessions/devin-{id}
        and parses v3 fields (`status`, `status_detail`, `pull_requests`,
        `acus_consumed`), preferring open/merged PR over closed ones."""
        self._patch_creds(monkeypatch)
        monkeypatch.setattr(pe_workspace.settings, "DEVIN_ACU_USD_RATE", 2.0)
        seen_urls: list[str] = []

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {
                    "session_id": "devin-a6d66d71a2c149f79b2dd93adc9ef3a7",
                    "status": "suspended",
                    "status_detail": "inactivity",
                    "pull_requests": [
                        {
                            "pr_url": "https://github.com/widarecu/agentfx/pull/186",
                            "pr_state": "closed",
                        },
                        {
                            "pr_url": "https://github.com/widarecu/agentfx/pull/191",
                            "pr_state": "open",
                        },
                    ],
                    "acus_consumed": 1.5,
                }

        def fake_get(url, **kwargs):
            seen_urls.append(url)
            return _Resp()

        monkeypatch.setattr(pe_workspace.requests, "get", fake_get)
        self._seed_devin_row(db)

        counts = pe_workspace.poll_running_dispatches(db)

        assert seen_urls == [
            "https://api.devin.ai/v3/organizations/org-test-123/sessions/"
            "devin-a6d66d71a2c149f79b2dd93adc9ef3a7"
        ]
        assert counts["pr_open"] == 1
        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.pr_url == "https://github.com/widarecu/agentfx/pull/191"
        assert row.pr_number == 191
        assert row.llm_usd == 3.0
        assert row.ended_at is not None

    def test_v3_session_id_already_prefixed_is_not_doubled(self, db, monkeypatch):
        self._patch_creds(monkeypatch)
        seen_urls: list[str] = []

        class _Resp:
            status_code = 200
            text = "{}"

            def json(self_inner):
                return {"status": "running", "status_detail": "working"}

        monkeypatch.setattr(
            pe_workspace.requests,
            "get",
            lambda url, **kw: (seen_urls.append(url) or _Resp()),
        )
        self._seed_devin_row(db, session_id="devin-abc123")
        pe_workspace.poll_running_dispatches(db)
        assert seen_urls == [
            "https://api.devin.ai/v3/organizations/org-test-123/sessions/devin-abc123"
        ]

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_consecutive_auth_refusals_fail_row_flag_linear_and_alert_once(
        self, db, monkeypatch, status_code
    ):
        """After _DEVIN_AUTH_FAILURE_LIMIT consecutive 401/403 checks for the
        same session: row is WORKSPACE_FAILED naming the status code, Linear
        is flagged for attention, Wilson gets ONE alert (not one per check or
        per session), and new Devin dispatches pause."""
        self._patch_creds(monkeypatch)
        linear_calls = self._patch_linear(monkeypatch)
        alerts = self._patch_alerts(monkeypatch)

        class _Resp:
            text = '{"detail":"Unauthorized"}'

        _Resp.status_code = status_code
        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())

        self._seed_devin_row(db, row_id="r1", session_id="aaa111", identifier="AFX-141")
        self._seed_devin_row(db, row_id="r2", session_id="bbb222", identifier="AFX-142")

        # Checks 1 and 2: below limit — rows stay RUNNING, no Linear call, no alert.
        for _ in range(pe_workspace._DEVIN_AUTH_FAILURE_LIMIT - 1):
            counts = pe_workspace.poll_running_dispatches(db)
            assert counts["failed"] == 0
            assert linear_calls == []
            assert alerts == []
            assert pe_workspace.devin_dispatch_pause_reason() is None

        # Check 3: limit reached on both sessions.
        counts = pe_workspace.poll_running_dispatches(db)
        assert counts["failed"] == 2

        rows = {r.id: r for r in db.query(AgentWorkspaceRun).all()}
        for rid in ("r1", "r2"):
            assert rows[rid].status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
            assert str(status_code) in (rows[rid].summary or "")
            assert rows[rid].ended_at is not None

        # Both Linear tickets flagged with the status code in the comment.
        assert {c["identifier"] for c in linear_calls} == {"AFX-141", "AFX-142"}
        for c in linear_calls:
            assert str(status_code) in c["body"]

        # Exactly ONE email alert to Wilson across all checks and both sessions.
        assert len(alerts) == 1
        assert alerts[0]["agent_role"] == "PE"
        assert str(status_code) in alerts[0]["subject"]
        assert str(status_code) in alerts[0]["body"]

        # New Devin dispatches are now paused.
        pause = pe_workspace.devin_dispatch_pause_reason()
        assert pause is not None and str(status_code) in pause

    def test_single_403_followed_by_success_does_not_fail(self, db, monkeypatch):
        """A single 403 followed by a 200 resets the counter and marks nothing
        failed."""
        self._patch_creds(monkeypatch)
        linear_calls = self._patch_linear(monkeypatch)
        alerts = self._patch_alerts(monkeypatch)

        class _Resp:
            def __init__(self, code, payload=None):
                self.status_code = code
                self.text = ""
                self._payload = payload or {}

            def json(self):
                return self._payload

        responses = iter(
            [
                _Resp(403),
                _Resp(200, {"status": "running", "status_detail": "working"}),
                _Resp(403),
                _Resp(403),
            ]
        )
        monkeypatch.setattr(
            pe_workspace.requests, "get", lambda *a, **k: next(responses)
        )
        self._seed_devin_row(db)

        for _ in range(4):
            counts = pe_workspace.poll_running_dispatches(db)
            assert counts["failed"] == 0

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.RUNNING
        assert linear_calls == []
        assert alerts == []
        assert pe_workspace.devin_dispatch_pause_reason() is None

    def test_paused_devin_adapter_refuses_dispatch_until_probe_recovers(
        self, db, monkeypatch
    ):
        """While paused, DevinWorkspaceAdapter.dispatch refuses without calling
        sessions.create or inserting a DB row. After cooldown, a 200 recovery
        probe clears the pause and allows dispatch again."""
        self._patch_creds(monkeypatch)
        self._patch_linear(monkeypatch)
        alerts = self._patch_alerts(monkeypatch)
        t0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

        class _Resp:
            def __init__(self, code, payload=None):
                self.status_code = code
                self.text = ""
                self._payload = payload or {}

            def json(self):
                return self._payload

        # Trip the pause with 3 consecutive 403s.
        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp(403))
        self._seed_devin_row(db)
        for _ in range(pe_workspace._DEVIN_AUTH_FAILURE_LIMIT):
            pe_workspace.poll_running_dispatches(db, now=t0)

        post_calls: list[str] = []

        def fake_post(url, **kwargs):
            post_calls.append(url)
            return _Resp(200, {"session_id": "new_sess_1"})

        monkeypatch.setattr(pe_workspace.requests, "post", fake_post)
        adapter = pe_workspace.DevinWorkspaceAdapter()

        # Before cooldown: refused immediately, no POST, no new row.
        res1 = adapter.dispatch(db, spec=_spec(), now=t0 + timedelta(minutes=5))
        assert res1.accepted is False
        assert "devin_poll_auth_paused" in res1.reason
        assert post_calls == []
        assert db.query(AgentWorkspaceRun).count() == 1

        # After cooldown, probe still returns 403 → stays paused, no extra alert.
        t1 = t0 + timedelta(seconds=pe_workspace._DEVIN_AUTH_PROBE_COOLDOWN_SECONDS + 1)
        res2 = adapter.dispatch(db, spec=_spec(), now=t1)
        assert res2.accepted is False
        assert post_calls == []
        assert len(alerts) == 1

        # After another cooldown, probe returns 200 → resumes and dispatches!
        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp(200))
        t2 = t1 + timedelta(seconds=pe_workspace._DEVIN_AUTH_PROBE_COOLDOWN_SECONDS + 1)
        res3 = adapter.dispatch(db, spec=_spec(), now=t2)
        assert res3.accepted is True
        assert res3.provider_run_id == "new_sess_1"
        assert len(post_calls) == 1
        assert pe_workspace.devin_dispatch_pause_reason(now=t2) is None

    def test_other_session_succeeding_in_cycle_does_not_pause_dispatches(
        self, db, monkeypatch
    ):
        """If session A polls 200 while session B hits 3 consecutive 403s,
        session B fails and alerts once, but global dispatches stay enabled."""
        self._patch_creds(monkeypatch)
        self._patch_linear(monkeypatch)
        alerts = self._patch_alerts(monkeypatch)

        class _Resp:
            def __init__(self, code, payload=None):
                self.status_code = code
                self.text = ""
                self._payload = payload or {}

            def json(self):
                return self._payload

        def fake_get(url, **kwargs):
            if "devin-good" in url:
                return _Resp(200, {"status": "running", "status_detail": "working"})
            return _Resp(403)

        monkeypatch.setattr(pe_workspace.requests, "get", fake_get)
        self._seed_devin_row(
            db, row_id="good-row", session_id="good", identifier="AFX-101"
        )
        self._seed_devin_row(
            db, row_id="bad-row", session_id="bad", identifier="AFX-102"
        )

        for _ in range(pe_workspace._DEVIN_AUTH_FAILURE_LIMIT):
            pe_workspace.poll_running_dispatches(db)

        rows = {r.id: r for r in db.query(AgentWorkspaceRun).all()}
        assert rows["good-row"].status == AgentWorkspaceRunStatus.RUNNING
        assert rows["bad-row"].status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        assert len(alerts) == 1
        assert pe_workspace.devin_dispatch_pause_reason() is None

    def test_pr_open_cost_refresh_403_stops_polling_without_losing_pr_open(
        self, db, monkeypatch
    ):
        self._patch_creds(monkeypatch)
        linear_calls = self._patch_linear(monkeypatch)
        alerts = self._patch_alerts(monkeypatch)

        class _Resp:
            status_code = 403
            text = '{"detail":"Unauthorized"}'

        monkeypatch.setattr(pe_workspace.requests, "get", lambda *a, **k: _Resp())
        self._seed_devin_row(
            db,
            row_id="pr-row",
            session_id="pr123",
            status=AgentWorkspaceRunStatus.PR_OPEN,
        )

        for _ in range(pe_workspace._DEVIN_AUTH_FAILURE_LIMIT):
            pe_workspace.poll_running_dispatches(db)

        row = db.query(AgentWorkspaceRun).one()
        assert row.status == AgentWorkspaceRunStatus.PR_OPEN
        assert row.ended_at is not None
        assert "403" in (row.summary or "")
        assert linear_calls == []
        assert len(alerts) == 1

    def test_scan_and_dispatch_skips_linear_when_devin_paused(self, db, monkeypatch):
        """platform_engineer.scan_and_dispatch should not touch Linear when
        Devin dispatches are paused due to poll auth refusal."""
        from agentfx.agents.fleet import platform_engineer

        self._patch_creds(monkeypatch)
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_WORKSPACE_ENABLED", True)
        monkeypatch.setattr(pe_workspace.settings, "AGENT_PE_BACKEND", "devin")
        monkeypatch.setattr(pe_workspace.settings, "GITHUB_TOKEN", _FAKE_PAT)
        pe_workspace._devin_auth_state.pause(
            status_code=403, session_id="aaa", now=datetime.now(UTC)
        )

        linear_called = False

        def fail_if_called(*a, **k):
            nonlocal linear_called
            linear_called = True
            return []

        monkeypatch.setattr(
            platform_engineer, "list_ready_dispatch_candidates", fail_if_called
        )
        produced, attempted = platform_engineer.scan_and_dispatch(db=db)
        assert (produced, attempted) == (0, 0)
        assert linear_called is False
