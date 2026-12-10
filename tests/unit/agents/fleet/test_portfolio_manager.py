"""Unit tests for the Portfolio Manager Agent (v0.8.0 Phase A).

The PM agent is read-only in Phase A — tests focus on:
- idempotency (brief fires at most once per day)
- time-gating (don't fire before 09:00 UTC)
- never-raises contract (orchestrator depends on this)
- correct hand-off to memory + email layers
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentfx.agents.fleet.portfolio_manager import (
    _brief_key_for,
    run_morning_brief_if_due,
)

pytestmark = pytest.mark.unit


class TestTimeGate:
    """Before 09:00 UTC the agent must be inert — even if nothing
    has run today, we don't want pre-dawn briefs."""

    def test_before_target_hour_does_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = MagicMock()
        before = datetime(2026, 10, 5, 7, 30, tzinfo=UTC)

        with patch(
            "agentfx.agents.fleet.portfolio_manager._write_morning_brief"
        ) as write_brief:
            run_morning_brief_if_due(db=db, now=before)

        write_brief.assert_not_called()
        db.query.assert_not_called()

    def test_at_or_after_target_hour_proceeds_to_dedup_check(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = MagicMock()
        # No prior brief in DB.
        db.query.return_value.filter.return_value.filter.return_value.first.return_value = None  # noqa: E501
        at_target = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)

        with patch(
            "agentfx.agents.fleet.portfolio_manager._write_morning_brief"
        ) as write_brief:
            run_morning_brief_if_due(db=db, now=at_target)

        write_brief.assert_called_once()


class TestIdempotency:
    """At most one PM morning brief per calendar day — the orchestrator
    wakes hourly so this is critical to avoid email spam."""

    def test_second_call_same_day_skips(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = MagicMock()
        # Simulate a brief already present for today.
        existing_row = MagicMock()
        db.query.return_value.filter.return_value.filter.return_value.first.return_value = existing_row  # noqa: E501

        later = datetime(2026, 10, 5, 10, 0, tzinfo=UTC)
        with patch(
            "agentfx.agents.fleet.portfolio_manager._write_morning_brief"
        ) as write_brief:
            run_morning_brief_if_due(db=db, now=later)

        write_brief.assert_not_called()


class TestNeverRaises:
    """The orchestrator calls PM every hour; any uncaught exception
    would be logged but the loop keeps running. Nonetheless the
    agent itself must swallow its own errors defensively."""

    def test_duplicate_check_failure_does_not_raise(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db session dead")

        # Must not raise.
        at_target = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
        run_morning_brief_if_due(db=db, now=at_target)

    def test_brief_write_failure_does_not_raise(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = MagicMock()
        db.query.return_value.filter.return_value.filter.return_value.first.return_value = None  # noqa: E501
        at_target = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)

        with patch(
            "agentfx.agents.fleet.portfolio_manager._write_morning_brief",
            side_effect=RuntimeError("snapshot crashed"),
        ):
            # Must not raise.
            run_morning_brief_if_due(db=db, now=at_target)


class TestBriefKey:
    """`decision_key` is the dedup field — it must be stable + per-day
    so idempotency works across process restarts."""

    def test_key_is_date_stamped(self):
        from datetime import date

        assert _brief_key_for(date(2026, 10, 5)) == "pm_morning_brief_2026-10-05"

    def test_different_days_different_keys(self):
        from datetime import date

        assert _brief_key_for(date(2026, 10, 5)) != _brief_key_for(date(2026, 10, 6))


class TestDeterministicFallback:
    """Phase-B PM fallback body must surface the needs-attention
    paper runs — the staging 2026-10-06 incident where PM reported
    "zero running" while QA correctly found stuck ERROR runs is
    exactly the state this branch exists to describe."""

    def test_fallback_mentions_needs_attention_count(self):
        from datetime import date
        from agentfx.agents.fleet.portfolio_manager import _deterministic_fallback

        state = {
            "paper_runs": {
                "running": 0,
                "effective_active": 2,
                "needs_attention_count": 2,
                "halted_in_last_7_days": 0,
                "status_counts_last_7_days": {"ERROR": 2},
            },
            "evolution_runs_last_7_days": {"completed": 0, "failed": 1},
        }
        brief = _deterministic_fallback(state, date(2026, 10, 6))
        assert "0 RUNNING" in brief.summary
        assert "2 needing attention" in brief.summary
        assert brief.recommendations == []
        assert brief.concerns == []

    def test_fallback_handles_zero_activity(self):
        from datetime import date
        from agentfx.agents.fleet.portfolio_manager import _deterministic_fallback

        state = {
            "paper_runs": {
                "running": 0,
                "effective_active": 0,
                "needs_attention_count": 0,
                "halted_in_last_7_days": 0,
                "status_counts_last_7_days": {},
            },
            "evolution_runs_last_7_days": {"completed": 0, "failed": 0},
        }
        brief = _deterministic_fallback(state, date(2026, 10, 6))
        assert brief.headline
        assert "2026-10-06" in brief.headline


class TestEvolutionActionExecution:
    """`_execute_evolution_actions` iterates the brief's actions and
    returns a per-action summary. Must never raise, even if the
    scheduler itself raises mid-iteration."""

    def test_iterates_actions_and_summarises(self):
        from unittest.mock import MagicMock, patch
        from agentfx.agents.fleet.portfolio_manager import (
            PMBrief,
            _execute_evolution_actions,
        )
        from agentfx.agents.fleet.pm_scheduler import (
            PMEvolutionAction,
            ScheduledEvolutionResult,
        )

        brief = PMBrief(
            headline="x",
            summary="y",
            evolution_actions=[
                PMEvolutionAction(
                    pair="EUR_USD",
                    granularity="H1",
                    rationale="r1",
                    expected_profit_impact="i1",
                    priority="now",
                ),
                PMEvolutionAction(
                    pair="USD_JPY",
                    granularity="M1",
                    rationale="r2",
                    expected_profit_impact="i2",
                    priority="watch",
                ),
            ],
        )
        db = MagicMock()

        with patch(
            "agentfx.agents.fleet.portfolio_manager.schedule_evolution_from_pm_action",
            side_effect=[
                ScheduledEvolutionResult(
                    accepted=True, evo_run_id="evorun_a", reason=""
                ),
                ScheduledEvolutionResult(
                    accepted=False, evo_run_id=None, reason="wrong_priority:watch"
                ),
            ],
        ):
            results = _execute_evolution_actions(
                db=db, brief=brief, pm_decision_key="pm_test"
            )

        assert len(results) == 2
        assert results[0]["accepted"] is True
        assert results[0]["evo_run_id"] == "evorun_a"
        assert results[1]["accepted"] is False
        assert results[1]["reason"] == "wrong_priority:watch"

    def test_scheduler_exception_does_not_crash_iteration(self):
        from unittest.mock import MagicMock, patch
        from agentfx.agents.fleet.portfolio_manager import (
            PMBrief,
            _execute_evolution_actions,
        )
        from agentfx.agents.fleet.pm_scheduler import PMEvolutionAction

        brief = PMBrief(
            headline="x",
            summary="y",
            evolution_actions=[
                PMEvolutionAction(
                    pair="EUR_USD",
                    granularity="H1",
                    rationale="r",
                    expected_profit_impact="i",
                    priority="now",
                )
            ],
        )
        db = MagicMock()
        with patch(
            "agentfx.agents.fleet.portfolio_manager.schedule_evolution_from_pm_action",
            side_effect=RuntimeError("completely broken"),
        ):
            # Must not raise.
            results = _execute_evolution_actions(
                db=db, brief=brief, pm_decision_key="pm_test"
            )
        assert len(results) == 1
        assert results[0]["accepted"] is False
        assert results[0]["reason"] == "orchestrator_exception"


class TestMarkdownRendering:
    """The markdown body is what Wilson sees in email + scoreboard.
    The new snapshot shape surfaces the status breakdown + the
    needs-attention line — those must render cleanly for both
    the "stuck runs" case and the "all clear" case."""

    def test_renders_status_breakdown_with_needs_attention(self):
        from datetime import date
        from agentfx.agents.fleet.portfolio_manager import (
            PMBrief,
            PMConcern,
            _render_markdown,
        )

        brief = PMBrief(
            headline="Stuck ERROR runs",
            summary="Two paper runs sitting in ERROR; auto-restart is cycling them.",
            recommendations=[],
            concerns=[
                PMConcern(
                    severity="blocker",
                    description="2 paper runs stuck in ERROR, no new trades.",
                )
            ],
        )
        state = {
            "paper_runs": {
                "running": 0,
                "effective_active": 2,
                "needs_attention_count": 2,
                "halted_in_last_7_days": 0,
                "status_counts_last_7_days": {"ERROR": 2},
            },
            "evolution_runs_last_7_days": {"completed": 0, "failed": 0},
            "validated_genomes": [],
        }
        md = _render_markdown(brief, date(2026, 10, 6), state)
        assert "ERROR=2" in md
        assert "2 paper run(s) in non-terminal non-RUNNING state" in md
        assert "## Concerns" in md
        assert "can request evolution runs; trading recommendations are advisory" in md

    def test_renders_cleanly_when_no_paper_activity(self):
        from datetime import date
        from agentfx.agents.fleet.portfolio_manager import (
            PMBrief,
            _render_markdown,
        )

        brief = PMBrief(
            headline="All clear",
            summary="Nothing moving but the floor isn't on fire either.",
        )
        state = {
            "paper_runs": {
                "running": 0,
                "effective_active": 0,
                "needs_attention_count": 0,
                "halted_in_last_7_days": 0,
                "status_counts_last_7_days": {},
            },
            "evolution_runs_last_7_days": {"completed": 0, "failed": 0},
            "validated_genomes": [],
        }
        md = _render_markdown(brief, date(2026, 10, 6), state)
        # No-activity case renders explanation rather than empty line.
        assert "no activity in last 7 days" in md
        # Should NOT render the needs-attention warning when count is 0.
        assert "non-terminal non-RUNNING" not in md


class TestPMBriefSchemaTolerance:
    """Regression for 2026-10-29 production incident: Haiku returned a
    structured PMBrief whose first PMRecommendation omitted
    `priority`, tripping Pydantic strict validation and sending the
    whole brief into deterministic fallback. The schema now defaults
    every nested field so missing values don't blow up the brief."""

    def test_pm_recommendation_builds_from_empty_dict(self):
        from agentfx.agents.fleet.portfolio_manager import PMRecommendation

        rec = PMRecommendation.model_validate({})
        assert rec.priority == "watch"
        assert rec.headline == ""
        assert rec.rationale == ""

    def test_pm_concern_builds_from_empty_dict(self):
        from agentfx.agents.fleet.portfolio_manager import PMConcern

        c = PMConcern.model_validate({})
        assert c.severity == "noted"
        assert c.description == ""

    def test_pm_brief_builds_with_partial_recommendation(self):
        """A single recommendation missing its `priority` must not
        fail the whole brief — this was the exact 2026-10-29 shape."""
        from agentfx.agents.fleet.portfolio_manager import PMBrief

        brief = PMBrief.model_validate(
            {
                "headline": "H",
                "summary": "S",
                "recommendations": [
                    {"headline": "do X"},
                    {"priority": "now", "headline": "do Y", "rationale": "why"},
                ],
                "concerns": [{"description": "oops"}],
            }
        )
        assert len(brief.recommendations) == 2
        assert brief.recommendations[0].priority == "watch"
        assert brief.recommendations[0].headline == "do X"
        assert brief.recommendations[0].rationale == ""
        assert brief.concerns[0].severity == "noted"


class TestEvolutionFiller:
    """Filler loop — Wilson 2026-10-22. Must:
    - skip when budget exhausted
    - skip when a Gate-B genome landed today
    - fire LLM + schedule actions otherwise
    - never raise
    """

    def test_skips_when_budget_exhausted(self):
        from agentfx.agents.fleet import portfolio_manager

        db = MagicMock()
        with (
            patch.object(
                portfolio_manager, "evolutions_remaining_today", return_value=0
            ),
            patch("agentfx.agents.fleet.portfolio_manager.structured_call") as llm,
        ):
            fired = portfolio_manager.run_evolution_filler(db=db)
        assert fired == 0
        llm.assert_not_called()

    def test_skips_when_gate_b_cleared_today(self):
        from agentfx.agents.fleet import portfolio_manager

        db = MagicMock()
        with (
            patch.object(
                portfolio_manager, "evolutions_remaining_today", return_value=5
            ),
            patch.object(
                portfolio_manager,
                "_any_genome_cleared_validator_today",
                return_value=True,
            ),
            patch("agentfx.agents.fleet.portfolio_manager.structured_call") as llm,
        ):
            fired = portfolio_manager.run_evolution_filler(db=db)
        assert fired == 0
        llm.assert_not_called()

    def test_fires_actions_when_budget_and_no_gate_b(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        from agentfx.agents.fleet import portfolio_manager
        from agentfx.agents.fleet.portfolio_manager import (
            PMBrief,
            PMEvolutionAction,
        )

        db = MagicMock()

        brief = PMBrief(
            headline="filler tick",
            summary="try new combo",
            evolution_actions=[
                PMEvolutionAction(
                    pair="EUR_USD",
                    granularity="H1",
                    rationale="M1 lineage overfit; try H1",
                    expected_profit_impact="OOS Sharpe > 1.0 on H1",
                    priority="now",
                )
            ],
        )
        llm_result = MagicMock(
            output=brief,
            reasoning="",
            model="claude-haiku-4-5",
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=0,
            usd_cost=0.001,
            skipped_reason=None,
        )

        with (
            patch.object(
                portfolio_manager, "evolutions_remaining_today", return_value=5
            ),
            patch.object(
                portfolio_manager,
                "_any_genome_cleared_validator_today",
                return_value=False,
            ),
            patch.object(
                portfolio_manager, "_snapshot_platform_state", return_value={}
            ),
            patch(
                "agentfx.agents.fleet.portfolio_manager.structured_call",
                return_value=llm_result,
            ),
            patch.object(
                portfolio_manager,
                "_execute_evolution_actions",
                return_value=[{"accepted": True}, {"accepted": False}],
            ),
            patch("agentfx.agents.fleet.portfolio_manager.record_decision"),
        ):
            fired = portfolio_manager.run_evolution_filler(db=db)
        assert fired == 1

    def test_llm_skipped_returns_zero_without_raising(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        from agentfx.agents.fleet import portfolio_manager

        db = MagicMock()
        llm_result = MagicMock(output=None, skipped_reason="api_failure")

        with (
            patch.object(
                portfolio_manager, "evolutions_remaining_today", return_value=5
            ),
            patch.object(
                portfolio_manager,
                "_any_genome_cleared_validator_today",
                return_value=False,
            ),
            patch.object(
                portfolio_manager, "_snapshot_platform_state", return_value={}
            ),
            patch(
                "agentfx.agents.fleet.portfolio_manager.structured_call",
                return_value=llm_result,
            ),
        ):
            fired = portfolio_manager.run_evolution_filler(db=db)
        assert fired == 0

    @pytest.fixture
    def filler_tick(self, monkeypatch):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from agentfx.agents.fleet import portfolio_manager as pm
        from agentfx.agents.fleet.llm import LLMCallResult
        from agentfx.api.models.agent_decision import AgentDecision

        engine = create_engine("sqlite:///:memory:")
        AgentDecision.__table__.create(engine)
        now = datetime(2026, 11, 12, 12, tzinfo=UTC)
        send = MagicMock(return_value=(True, "ok"))
        execute = MagicMock(return_value=[])
        monkeypatch.setattr("agentfx.notifications.email._send_with_one_retry", send)
        monkeypatch.setattr(
            "agentfx.api.core.config.settings",
            SimpleNamespace(
                AGENT_FLEET_ENABLED=True,
                NOTIFICATIONS_ENABLED=True,
                ENVIRONMENT="staging",
                SMTP_HOST="smtp.example.test",
                SMTP_PORT=587,
                SMTP_USER="fleet",
                SMTP_PASSWORD="unused",
                EMAIL_FROM="fleet@example.test",
                EMAIL_TO="wilson@example.test",
            ),
        )
        monkeypatch.setattr(
            pm, "_any_genome_cleared_validator_today", lambda db, today: False
        )
        monkeypatch.setattr(pm, "_snapshot_platform_state", lambda db: {})
        monkeypatch.setattr(pm, "_execute_evolution_actions", execute)

        def tick(reason="api_failure", *, remaining=5):
            nonlocal now
            monkeypatch.setattr(pm, "evolutions_remaining_today", lambda db: remaining)
            brief = (
                pm.PMBrief(headline="Filler", summary="No new actions")
                if reason is None
                else None
            )
            monkeypatch.setattr(
                pm,
                "structured_call",
                lambda **kwargs: LLMCallResult(
                    output=brief,
                    reasoning="",
                    model="claude-haiku-4-5",
                    input_tokens=0,
                    output_tokens=0,
                    cache_read_tokens=0,
                    usd_cost=0.0,
                    skipped_reason=reason,
                ),
            )
            with Session(engine) as db:
                fired = pm.run_evolution_filler(db=db, now=now)
            now += timedelta(hours=2)
            return fired

        try:
            yield tick, send, execute
        finally:
            engine.dispose()

    def test_persistent_api_failure_sends_one_alert_and_starts_no_runs(
        self, filler_tick
    ):
        tick, send, execute = filler_tick
        assert tick() == 0
        send.assert_not_called()
        assert tick() == 0
        send.assert_called_once()
        message = send.call_args.kwargs["msg"]
        assert message["To"] == "wilson@example.test"
        assert message["Subject"].startswith("[AgentFX AGENT PM STAGING]")
        assert "filler" in message["Subject"].lower()
        assert "no evolution runs" in message.get_content().lower()

        for _ in range(12):
            assert tick() == 0
        send.assert_called_once()
        execute.assert_not_called()

    def test_intentional_skips_do_not_count_as_api_failures(self, filler_tick):
        tick, send, execute = filler_tick
        assert tick(remaining=0) == 0
        assert tick("no_api_key") == 0
        assert tick() == 0
        assert tick(remaining=0) == 0
        assert tick("no_api_key") == 0
        send.assert_not_called()

        assert tick() == 0
        send.assert_called_once()
        execute.assert_not_called()

    def test_success_between_outages_rearms_the_alert(self, filler_tick):
        tick, send, execute = filler_tick
        assert tick() == tick() == 0
        send.assert_called_once()

        assert tick(None) == 0
        execute.assert_called_once()
        assert tick() == 0
        send.assert_called_once()

        assert tick() == 0
        assert send.call_count == 2

    def test_failed_email_is_retried_on_next_failure(self, filler_tick):
        tick, send, execute = filler_tick
        send.side_effect = [(False, "failed"), (True, "ok")]
        assert tick() == tick() == tick() == tick() == 0
        assert send.call_count == 2
        execute.assert_not_called()

    def test_internal_exception_does_not_raise(self):
        from agentfx.agents.fleet import portfolio_manager

        db = MagicMock()
        with patch.object(
            portfolio_manager,
            "evolutions_remaining_today",
            side_effect=RuntimeError("db exploded"),
        ):
            # Must not raise.
            fired = portfolio_manager.run_evolution_filler(db=db)
        assert fired == 0


# ─────────────────────────────────────────────────────────────────────
# AFX-38 — the brief must name the exact genome it recommends
# ─────────────────────────────────────────────────────────────────────
#
# 2026-10-27: PM said "Deploy AUD_USD/M30 genome (fitness 1.264) to paper
# immediately" while the approval queue held 5+ AUD_USD M30 candidates.
# Real-shaped ids below (`genome_{gen_{evorun_{YYYYMMDD}_{hex8}}_{gen}}_{idx}`)
# — three candidates from ONE evolution run. They share their first 38
# characters, so neither pair/granularity nor a 24-char prefix
# (`genome_gen_evorun_202610`, identical for every genome minted in
# October 2026) tells them apart; only the full id does.

_GENOME_A = "genome_gen_evorun_20261027_ab12cd34_003_017"
_GENOME_B = "genome_gen_evorun_20261027_ab12cd34_003_004"
_GENOME_C = "genome_gen_evorun_20261027_ab12cd34_002_011"
_PORTAL = "https://agentfx-liart.vercel.app"


def _aud_usd_m30(gid: str, fitness: float) -> dict:
    """A `validated_genomes` entry as the snapshot emits it."""
    return {"id": gid, "fitness": fitness, "pair": "AUD_USD", "granularity": "M30"}


def _afx38_state() -> dict:
    return {
        "as_of_utc": "2026-10-27T09:00:00+00:00",
        "paper_runs": {
            "running": 1,
            "effective_active": 1,
            "halted_in_last_7_days": 0,
            "status_counts_last_7_days": {"RUNNING": 1},
            "needs_attention_count": 0,
        },
        "evolution_runs_last_7_days": {"completed": 4, "failed": 0},
        "validated_genomes": [
            _aud_usd_m30(_GENOME_A, 1.264),
            _aud_usd_m30(_GENOME_B, 1.201),
            _aud_usd_m30(_GENOME_C, 1.150),
        ],
        "evolution_scheduling_context": {
            "allowed_pairs": ["AUD_USD"],
            "allowed_granularities": ["M30"],
            "per_pair_coverage": [
                {
                    "pair": "AUD_USD",
                    "granularity": "M30",
                    "days_since_last_completed_evolution": 0,
                    "current_best_fitness": 1.264,
                    "current_best_genome_id": _GENOME_A,
                }
            ],
            "evolutions_remaining_today": 10,
            "max_per_day": 10,
            "prior_pm_evolution_decisions": [],
        },
    }


def _send_brief_and_capture_email(brief, state=None) -> dict:
    """Drive `_write_morning_brief` end-to-end — snapshot, LLM, decision
    log and memory file stubbed — and return the kwargs PM handed to
    `send_agent_message` (plain-text `body` + `html_body`)."""
    from datetime import date

    from agentfx.agents.fleet import portfolio_manager as pm
    from agentfx.agents.fleet.llm import LLMCallResult
    from agentfx.api.models.run import Run, RunStatus

    state = state or _afx38_state()
    active = state["paper_runs"].get("active", [])
    active_ids = {row["genome_id"] for row in active}
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.count.return_value = 0
    query.filter.return_value.count.return_value = 0
    query.join.return_value.join.return_value.filter.return_value.count.return_value = 0
    query.filter.return_value.order_by.return_value.all.return_value = [
        Run(
            id=row["run_id"],
            strategy_genome_id=row["genome_id"],
            pair=row["pair"],
            status=RunStatus.RUNNING,
            parameters={"name": "Range Rebound"},
        )
        for row in active
    ]

    llm = LLMCallResult(
        output=brief,
        reasoning="",
        model="claude-haiku-4-5",
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        usd_cost=0.0,
    )
    with (
        patch.object(pm, "_snapshot_platform_state", return_value=state),
        patch.object(pm, "_recent_pm_summaries", return_value=[]),
        patch.object(pm, "_call_haiku", return_value=llm),
        patch.object(pm, "record_decision"),
        patch.object(pm, "write_memory_file") as write,
        patch.object(pm, "_resolve_owner_user_id", return_value=123),
        patch.object(
            pm,
            "list_approval_queue_for_user",
            return_value=SimpleNamespace(
                items=[
                    SimpleNamespace(id=gid, dsl_json={"name": "Range Rebound"})
                    for gid in (_GENOME_A, _GENOME_B, _GENOME_C)
                    if gid not in active_ids
                ]
            ),
        ),
        patch(
            "agentfx.notifications.email._infer_portal_base_url",
            return_value=_PORTAL,
        ),
        patch("agentfx.notifications.email.send_agent_message") as send,
        patch("agentfx.api.services.paper.evaluate_paper_run_forward_test"),
    ):
        pm._write_morning_brief(db=db, today=date(2026, 10, 27))
    send.assert_called_once()
    return dict(send.call_args.kwargs, scoreboard=write.call_args.args[1])


def _state_with_a_trading_and_b_waiting() -> dict:
    state = _afx38_state()
    state["paper_runs"]["active"] = [
        {
            "run_id": "paper-run",
            "genome_id": _GENOME_A,
            "pair": "AUD_USD",
            "granularity": "M30",
            "started_at": "2026-10-25T10:00:00Z",
            "closed_trades_count": 2,
            "pnl": 72.80,
        }
    ]
    state["validated_genomes"][0]["deployment_status"] = "trading"
    state["validated_genomes"][1]["deployment_status"] = "waiting_for_approval"
    state["approval_queue_genome_ids"] = [_GENOME_B]
    return state


class TestGenomeIdInBriefEmail:
    """Specific decisions preserve the exact approval link without raw IDs in prose."""

    def _deploy_brief(self, **rec_overrides):
        from agentfx.agents.fleet.portfolio_manager import PMBrief, PMRecommendation

        rec = dict(
            priority="now",
            headline="Try this strategy on paper",
            rationale=f"{_GENOME_A} clears Gate B with fitness 1.2640123456789012.",
            genome_id=_GENOME_A,
        )
        rec.update(rec_overrides)
        return PMBrief(
            headline="AUD_USD M30 cleared Gate B",
            summary="One candidate is ready for paper.",
            recommendations=[PMRecommendation(**rec)],
        )

    def test_deploy_recommendation_has_name_and_approval_link_not_raw_facts(self):
        email = _send_brief_and_capture_email(self._deploy_brief())
        html, body = email["html_body"], email["body"]
        url_a = f"{_PORTAL}/paper/approvals/{_GENOME_A}"

        assert f'href="{url_a}"' in html
        for visible in (re.sub(r"<[^>]+>", "", html), body):
            assert "AUD/USD 30-minute — Range Rebound" in visible
            assert _GENOME_A not in visible
            assert "fitness" not in visible
            assert "1.2640123456789012" not in visible
            assert "Gate B" not in visible
        # The other AUD_USD M30 candidates are never offered as the action.
        assert _GENOME_B not in html
        assert _GENOME_C not in html

        assert f"Open approvals: {_PORTAL}/paper/approvals" in body
        assert f"/paper/approvals/{_GENOME_B}" not in body
        assert f"/paper/approvals/{_GENOME_C}" not in body

    def test_genome_id_quoted_only_in_rationale_still_resolves(self):
        """A misplaced reference can still identify the exact approval row."""
        email = _send_brief_and_capture_email(
            self._deploy_brief(
                genome_id="",
                rationale=f"{_GENOME_A} clears Gate B with the best cohort fitness.",
            )
        )
        url_a = f"{_PORTAL}/paper/approvals/{_GENOME_A}"
        assert f'href="{url_a}"' in email["html_body"]
        assert _GENOME_A not in email["body"]

    def test_genome_id_not_in_queue_is_not_offered_as_a_decision(self):
        ghost = "genome_gen_evorun_20261001_deadbeef_000_000"
        email = _send_brief_and_capture_email(self._deploy_brief(genome_id=ghost))
        assert email["subject"] == "Morning brief, 27 Oct: nothing for you today"
        for part in (email["body"], email["html_body"]):
            assert ghost not in part
            assert "No decisions for you today." in part

    def test_recommendation_without_a_genome_links_to_where_wilson_acts(self):
        email = _send_brief_and_capture_email(
            self._deploy_brief(
                headline="Halt losing paper run",
                rationale="It has been losing money for a week.",
                destination="paper",
                genome_id="",
            )
        )
        assert "/paper/approvals/" not in email["html_body"]
        assert "/paper/approvals/" not in email["body"]
        assert f'href="{_PORTAL}/paper"' in email["html_body"]
        assert f"Open paper trading: {_PORTAL}/paper" in email["body"]

    @pytest.mark.parametrize(
        ("genome_id", "headline", "rationale"),
        [
            (_GENOME_A, "Give the winner its own practice account", "Ready now."),
            (
                _GENOME_A,
                "Paper-trade this genome in a second practice account",
                "Ready now.",
            ),
            (_GENOME_B, "Deploy the champion", f"Approve {_GENOME_A} first."),
            (
                _GENOME_B,
                "Deploy the champion to paper",
                f"{_GENOME_A} has the strongest validation results.",
            ),
            ("", "Deploy AUD_USD M30 champion to paper", "Ready now."),
            (
                _GENOME_A,
                "Instead of waiting another week, deploy the champion to paper",
                "Ready now.",
            ),
        ],
    )
    def test_already_deployed_genome_cannot_be_recommended_in_email(
        self, genome_id, headline, rationale
    ):
        from agentfx.agents.fleet.portfolio_manager import PMRecommendation

        state = _state_with_a_trading_and_b_waiting()
        brief = self._deploy_brief(
            genome_id=genome_id, headline=headline, rationale=rationale
        )
        brief.recommendations.append(
            PMRecommendation(
                priority="now", headline="Approve the runner-up", genome_id=_GENOME_B
            )
        )
        email = _send_brief_and_capture_email(brief, state)

        for part in (email["body"], email["html_body"]):
            assert headline not in part
            assert f"/paper/approvals/{_GENOME_A}" not in part
            assert "Approve the runner-up" in part
        assert f"/paper/approvals/{_GENOME_B}" in email["html_body"]
        assert "2 closed trades" in email["scoreboard"]
        assert "+72.80" in email["scoreboard"]
        assert "started 2026-10-25 UTC" in email["scoreboard"]

    @pytest.mark.parametrize(
        ("genome_id", "headline", "rationale"),
        [
            (_GENOME_A, "Halt the losing run", f"Drawdown on {_GENOME_A}."),
            (
                _GENOME_A,
                "Monitor the active run",
                f"Evaluate {_GENOME_A} again tomorrow.",
            ),
            (_GENOME_B, "Deploy the runner-up", f"Compare with active {_GENOME_A}."),
            (
                "",
                f"Approve {_GENOME_B} instead of redeploy {_GENOME_A}",
                "The second candidate is ready.",
            ),
            (
                _GENOME_B,
                f"Instead of redeploying {_GENOME_A}, approve {_GENOME_B}",
                "The second candidate is ready.",
            ),
        ],
    )
    def test_preserves_valid_advice_when_active_genome_is_named(
        self, genome_id, headline, rationale
    ):
        brief = self._deploy_brief(
            genome_id=genome_id, headline=headline, rationale=rationale
        )
        email = _send_brief_and_capture_email(
            brief, _state_with_a_trading_and_b_waiting()
        )
        expected = "Review this strategy" if "genome_" in headline else headline
        assert expected in email["body"]
        assert expected in email["html_body"]
        path = (
            "paper/paper-run"
            if genome_id == _GENOME_A
            else f"paper/approvals/{_GENOME_B}"
        )
        assert f'href="{_PORTAL}/{path}"' in email["html_body"]

    def test_evolution_action_details_stay_in_the_scoreboard(self):
        from agentfx.agents.fleet.pm_scheduler import PMEvolutionAction
        from agentfx.agents.fleet.portfolio_manager import PMBrief

        brief = PMBrief(
            headline="h",
            summary="s",
            evolution_actions=[
                PMEvolutionAction(
                    pair="AUD_USD",
                    granularity="M30",
                    priority="watch",
                    rationale=(
                        f"Champion {_GENOME_A} already clears Gate B — deploy "
                        "it to paper before spending budget on a re-run."
                    ),
                    expected_profit_impact="Paper P&L on the champion within 7d.",
                )
            ],
        )
        email = _send_brief_and_capture_email(brief)
        url_a = f"{_PORTAL}/paper/approvals/{_GENOME_A}"
        assert url_a in email["scoreboard"]
        assert _GENOME_A not in email["html_body"]
        assert _GENOME_A not in email["body"]
        assert f"/paper/approvals/{_GENOME_B}" not in email["body"]

    @pytest.mark.parametrize("active", [False, True])
    def test_search_decision_links_to_search_even_if_it_names_a_strategy(self, active):
        brief = self._deploy_brief(
            headline="Start a fresh search using this strategy as a starting point",
            destination="search",
        )
        state = _state_with_a_trading_and_b_waiting() if active else _afx38_state()
        email = _send_brief_and_capture_email(brief, state)
        for part in (email["body"], email["html_body"]):
            assert "Start a fresh search" in part
            assert "AUD/USD 30-minute — Range Rebound" in part
            assert f"{_PORTAL}/evolution" in part
            assert f"/paper/approvals/{_GENOME_A}" not in part
            assert "/paper/paper-run" not in part

    def test_several_decisions_are_capped_and_have_action_links(self):
        from agentfx.agents.fleet.portfolio_manager import PMBrief, PMRecommendation

        brief = PMBrief(
            recommendations=[
                PMRecommendation(
                    priority=priority, headline=headline, destination=destination
                )
                for priority, headline, destination in [
                    ("watch", "Keep watching", "paper"),
                    ("now", "An item with nowhere to act", ""),
                    ("now", "Review the waiting strategies", "approvals"),
                    ("this_week", "Stop the losing paper run", "paper"),
                    ("this_week", "Start a fresh search", "search"),
                    ("this_week", "A fourth decision", "search"),
                ]
            ]
        )
        email = _send_brief_and_capture_email(brief)

        assert email["subject"] == "Morning brief, 27 Oct: 3 decisions for you"
        assert email["body"].startswith("DECISIONS FOR YOU\n1. Recommended:")
        assert "<ol><li>" in email["html_body"]
        for part in (email["body"], email["html_body"]):
            assert "Keep watching" not in part
            assert "nowhere to act" not in part
            assert "A fourth decision" not in part
            assert "Review the waiting strategies" in part
            assert "Stop the losing paper run" in part
            assert "Start a fresh search" in part
        for path in ("paper/approvals", "paper", "evolution"):
            assert f'href="{_PORTAL}/{path}"' in email["html_body"]

    @pytest.mark.parametrize("accepted", [True, False])
    def test_evolution_outcomes_do_not_render_duplicate_deploy_advice(self, accepted):
        from agentfx.agents.fleet import portfolio_manager as pm
        from agentfx.agents.fleet.pm_scheduler import (
            PMEvolutionAction,
            ScheduledEvolutionResult,
        )

        rationale = f"Deploy {_GENOME_A} to paper before starting this evolution."
        brief = pm.PMBrief(
            headline="Investigate weaker performance",
            evolution_actions=[
                PMEvolutionAction(
                    pair="AUD_USD",
                    granularity="M30",
                    rationale=rationale,
                    expected_profit_impact=f"Compare with active {_GENOME_A}.",
                    priority="now",
                )
            ],
        )
        with patch.object(
            pm,
            "schedule_evolution_from_pm_action",
            return_value=ScheduledEvolutionResult(
                accepted=accepted,
                evo_run_id="evo-123" if accepted else None,
                reason="" if accepted else "rate_limited",
            ),
        ) as schedule:
            email = _send_brief_and_capture_email(
                brief, _state_with_a_trading_and_b_waiting()
            )
        assert schedule.call_args.kwargs["action"].rationale == rationale
        for part in (email["body"], email["html_body"]):
            assert rationale not in part
            assert f"/paper/approvals/{_GENOME_A}" not in part
            assert "evo-123" not in part
            assert "rate_limited" not in part
        assert ("evo-123" if accepted else "rate_limited") in email["scoreboard"]

    def test_active_genome_reference_does_not_link_to_approval_queue(self):
        from agentfx.agents.fleet.portfolio_manager import PMBrief
        from agentfx.agents.fleet.pm_scheduler import PMEvolutionAction

        brief = PMBrief(
            headline="Monitor drift",
            evolution_actions=[
                PMEvolutionAction(
                    pair="AUD_USD",
                    granularity="M30",
                    rationale=f"Evaluate {_GENOME_A}'s results before starting another run.",
                    priority="watch",
                )
            ],
        )
        email = _send_brief_and_capture_email(
            brief, _state_with_a_trading_and_b_waiting()
        )
        for part in (email["body"], email["html_body"]):
            assert _GENOME_A not in part
            assert f"/paper/approvals/{_GENOME_A}" not in part

    def test_queued_champion_outside_shortlist_keeps_approval_advice(self):
        state = _state_with_a_trading_and_b_waiting()
        state["validated_genomes"] = [
            g for g in state["validated_genomes"] if g["id"] != _GENOME_B
        ]
        state["evolution_scheduling_context"]["per_pair_coverage"].append(
            {
                "pair": "EUR_USD",
                "granularity": "H1",
                "current_best_genome_id": _GENOME_B,
            }
        )
        email = _send_brief_and_capture_email(
            self._deploy_brief(
                genome_id=_GENOME_B,
                headline="Approve the EUR/USD H1 champion",
                rationale=f"{_GENOME_B} cleared validation.",
            ),
            state,
        )
        for part in (email["body"], email["html_body"]):
            assert "Approve the EUR/USD H1 champion" in part
        assert f"/paper/approvals/{_GENOME_B}" in email["html_body"]


class TestGenomeIdResolution:
    """Unit-level contract of the resolver behind the email lines."""

    def test_snapshot_index_covers_top_genomes_and_pair_champions(self):
        from agentfx.agents.fleet.portfolio_manager import _snapshot_genome_index

        state = _afx38_state()
        champion_only = "genome_gen_evorun_20261020_0f0f0f0f_005_002"
        state["evolution_scheduling_context"]["per_pair_coverage"].append(
            {
                "pair": "EUR_USD",
                "granularity": "H1",
                "days_since_last_completed_evolution": 3,
                "current_best_fitness": 0.91,
                "current_best_genome_id": champion_only,
            }
        )
        index = _snapshot_genome_index(state)
        assert set(index) == {_GENOME_A, _GENOME_B, _GENOME_C, champion_only}
        assert index[champion_only] == {
            "pair": "EUR_USD",
            "granularity": "H1",
            "fitness": 0.91,
        }

    def test_text_match_is_token_bounded(self):
        """`..._003_01` must not match inside `..._003_017` — exact ids
        only, never fuzzy guessing that could point at the wrong row."""
        from agentfx.agents.fleet.portfolio_manager import _genome_refs

        short = "genome_gen_evorun_20261027_ab12cd34_003_01"
        index = {short: {"pair": "AUD_USD", "granularity": "M30", "fitness": 1.0}}
        longer_id_text = f"deploy {_GENOME_A}"
        assert _genome_refs(explicit_id="", texts=[longer_id_text], index=index) == []
        refs = _genome_refs(explicit_id="", texts=[f"deploy ({short})."], index=index)
        assert [r["id"] for r in refs] == [short]

    def test_explicit_id_listed_first_and_not_duplicated(self):
        from agentfx.agents.fleet.portfolio_manager import _genome_refs

        index = {g["id"]: g for g in _afx38_state()["validated_genomes"]}
        refs = _genome_refs(
            explicit_id=_GENOME_A,
            texts=[f"prefer {_GENOME_A} over {_GENOME_B}"],
            index=index,
        )
        assert [r["id"] for r in refs] == [_GENOME_A, _GENOME_B]
        assert all(r["verified"] for r in refs)


class TestPromptAndSchemaNameGenomes:
    """AFX-38: Haiku must be told to name genomes, and given the field
    + the ids to do it with."""

    def test_recommendation_schema_exposes_optional_genome_id(self):
        from agentfx.agents.fleet.portfolio_manager import PMRecommendation

        # Reaches Haiku via the structured-output JSON schema.
        assert "genome_id" in PMRecommendation.model_json_schema()["properties"]
        # Defaults like every other field (2026-10-29 partial-output
        # tolerance) — omitting it must not sink the brief.
        assert PMRecommendation.model_validate({"headline": "x"}).genome_id == ""

    def test_system_prompt_keeps_genome_reference_out_of_prose(self):
        from agentfx.agents.fleet.portfolio_manager import _SYSTEM_PROMPT

        assert "genome_id" in _SYSTEM_PROMPT
        assert "current_best_genome_id" in _SYSTEM_PROMPT
        assert "validated_genomes" in _SYSTEM_PROMPT
        assert "never in the headline or rationale" in _SYSTEM_PROMPT
        assert "quote the same full" not in _SYSTEM_PROMPT


class TestSnapshotNamesGenomes:
    """AFX-38 root cause: `StrategyGenome` has no instrument/granularity
    columns, so the snapshot's `getattr(g, "instrument", None)` always
    yielded None — PM saw ids with no pair, and pair champions with no
    id, and could not connect "AUD_USD/M30 fitness 1.264" to a genome.
    Real SQL over in-memory SQLite (same pattern as
    `test_approval_queue_meta.py`)."""

    @pytest.fixture
    def db(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from agentfx.api.core.database import Base

        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
        engine.dispose()

    def _seed(self, db):
        from agentfx.api import models

        db.add(
            models.EvolutionRun(
                id="evorun_20261027_ab12cd34",
                status=models.EvolutionRunStatus.COMPLETED,
                instrument="AUD_USD",
                granularity="M30",
                config_json={},
                stop_conditions_json={},
                current_generation=3,
                llm_cost_usd=0,
            )
        )
        db.add(
            models.Generation(
                id="gen_evorun_20261027_ab12cd34_003",
                run_id="evorun_20261027_ab12cd34",
                index=3,
            )
        )
        for gid, fitness, passed in (
            (_GENOME_A, 1.264, True),
            (_GENOME_B, 1.201, True),
            # Higher fitness but failed the validator → never offered.
            ("genome_gen_evorun_20261027_ab12cd34_003_009", 2.5, False),
        ):
            db.add(
                models.StrategyGenome(
                    id=gid,
                    generation_id="gen_evorun_20261027_ab12cd34_003",
                    dsl_json={"stub": True},
                    parent_ids=[],
                    origin=models.GenomeOrigin.SEED,
                    fitness=fitness,
                    validator_passed=passed,
                    validation_failures=[],
                )
            )
        db.commit()

    def test_top_genomes_carry_pair_and_granularity(self, db, monkeypatch):
        from agentfx.agents.fleet import pm_scheduler
        from agentfx.agents.fleet.portfolio_manager import _snapshot_platform_state

        monkeypatch.setattr(pm_scheduler.settings, "CANDLE_INSTRUMENTS", "AUD_USD")
        monkeypatch.setattr(pm_scheduler.settings, "CANDLE_GRANULARITIES", "M30")
        self._seed(db)

        state = _snapshot_platform_state(db)

        top = state["validated_genomes"]
        assert [g["id"] for g in top] == [_GENOME_A, _GENOME_B]
        assert [g["fitness"] for g in top] == [1.264, 1.201]
        # The fix: pair/granularity come from the parent EvolutionRun.
        assert all(g["pair"] == "AUD_USD" and g["granularity"] == "M30" for g in top)
        (coverage,) = state["evolution_scheduling_context"]["per_pair_coverage"]
        assert coverage["current_best_fitness"] == 1.264
        assert coverage["current_best_genome_id"] == _GENOME_A

    def test_snapshot_includes_old_deployment_and_classifies_genomes(
        self, db, monkeypatch
    ):
        from datetime import timedelta

        from agentfx.agents.fleet.portfolio_manager import _snapshot_platform_state
        from agentfx.api import models

        self._seed(db)
        now = datetime.now(UTC).replace(microsecond=0)
        start = now - timedelta(days=40)
        genome = db.get(models.StrategyGenome, _GENOME_A)
        genome.created_at = start - timedelta(days=1)
        evolution = db.get(models.EvolutionRun, "evorun_20261027_ab12cd34")
        evolution.completed_at = now - timedelta(days=4, hours=2)
        evolution.created_by = 123
        db.add_all(
            [
                models.Run(
                    id=run_id,
                    strategy_genome_id=gid,
                    user_id=123,
                    pair="AUD_USD",
                    parameters={"timeframe": "M30"},
                    environment=environment,
                    status=status,
                    started_at=start,
                    updated_at=start,
                    pnl=-12.34,
                )
                for run_id, gid, environment, status in [
                    (
                        "old-paper",
                        _GENOME_A,
                        models.RunEnvironment.PAPER,
                        models.RunStatus.ERROR,
                    ),
                    (
                        "halted",
                        _GENOME_B,
                        models.RunEnvironment.PAPER,
                        models.RunStatus.HALTED_MANUAL,
                    ),
                    (
                        "live",
                        None,
                        models.RunEnvironment.LIVE,
                        models.RunStatus.RUNNING,
                    ),
                ]
            ]
        )
        db.add(
            models.StrategyGenome(
                id=_GENOME_C,
                generation_id=genome.generation_id,
                dsl_json={},
                parent_ids=[],
                origin=models.GenomeOrigin.SEED,
                fitness=0.5,
                validator_passed=True,
                validation_failures=[],
            )
        )
        db.add_all(
            [
                models.Trade(
                    id=trade_id,
                    run_id="old-paper",
                    entry_timestamp=start,
                    exit_timestamp=exit_at,
                    entry_price=1,
                    side="buy",
                    quantity=1,
                )
                for trade_id, exit_at in [("closed", now), ("open", None)]
            ]
        )
        db.commit()
        monkeypatch.setattr(
            "agentfx.agents.fleet.pm_scheduler.settings.CANDLE_INSTRUMENTS", "AUD_USD"
        )
        monkeypatch.setattr(
            "agentfx.agents.fleet.pm_scheduler.settings.CANDLE_GRANULARITIES", "M30"
        )

        state = _snapshot_platform_state(db)

        assert state["paper_runs"]["effective_active"] == 1
        assert state["paper_runs"]["needs_attention_count"] == 1
        assert state["paper_runs"]["active"] == [
            {
                "run_id": "old-paper",
                "genome_id": _GENOME_A,
                "pair": "AUD_USD",
                "granularity": "M30",
                "status": "ERROR",
                "started_at": start.isoformat().replace("+00:00", "Z"),
                "closed_trades_count": 1,
                "pnl": -12.34,
            }
        ]
        assert {
            g["id"]: g["deployment_status"] for g in state["validated_genomes"]
        } == {
            _GENOME_A: "trading",
            _GENOME_B: "neither",
            _GENOME_C: "waiting_for_approval",
        }
        (coverage,) = state["evolution_scheduling_context"]["per_pair_coverage"]
        assert coverage["days_since_last_completed_evolution"] == 4
        assert coverage["current_best_genome_id"] == _GENOME_B

    def test_search_decision_names_a_manually_stopped_strategy(self, db):
        from agentfx.agents.fleet.pm_brief import build_morning_email
        from agentfx.agents.fleet.portfolio_manager import (
            PMRecommendation,
            _approval_queue,
            _snapshot_genome_index,
            _snapshot_platform_state,
        )
        from agentfx.api import models
        from agentfx.notifications.email import render_pm_brief_html

        self._seed(db)
        evolution = db.get(models.EvolutionRun, "evorun_20261027_ab12cd34")
        evolution.created_by = 123
        genome = db.get(models.StrategyGenome, _GENOME_A)
        genome.dsl_json = {"name": "Range Rebound"}
        db.add(
            models.Run(
                id="stopped-paper",
                strategy_genome_id=_GENOME_A,
                user_id=123,
                pair="AUD_USD",
                parameters={"name": "Range Rebound", "granularity": "M30"},
                environment=models.RunEnvironment.PAPER,
                status=models.RunStatus.HALTED_MANUAL,
            )
        )
        db.commit()
        queues = {}
        state = _snapshot_platform_state(db, approval_queues=queues)
        queue = _approval_queue(db, 123, queues)
        assert _GENOME_A not in queue
        assert state["paper_runs"]["active"] == []
        now = datetime.now(UTC)
        brief = build_morning_email(
            db,
            today=now.date(),
            state=state,
            recommendations=[
                PMRecommendation(
                    priority="now",
                    genome_id=_GENOME_A,
                    headline="Use this strategy to start a fresh search",
                    destination="search",
                )
            ],
            genome_facts=_snapshot_genome_index(state),
            owner_id=123,
            queue=queue,
            previous_brief_at=None,
            actions_through=now,
        )
        body = brief.markdown()
        for part in (body, render_pm_brief_html(brief, plaintext_body=body)):
            assert "AUD/USD 30-minute — Range Rebound" in part
            assert "Use this strategy to start a fresh search" in part
            assert _GENOME_A not in part
        assert brief.decisions[0].url.endswith("/evolution")

    def test_brief_without_decisions_or_paper_trading(self, db):
        from agentfx.agents.fleet.pm_brief import build_morning_email
        from agentfx.agents.fleet.portfolio_manager import _snapshot_platform_state
        from agentfx.notifications.email import render_pm_brief_html

        now = datetime.now(UTC)
        brief = build_morning_email(
            db,
            today=now.date(),
            state=_snapshot_platform_state(db),
            recommendations=[],
            genome_facts={},
            owner_id=123,
            queue={},
            previous_brief_at=None,
            actions_through=now,
        )
        body = brief.markdown()
        assert brief.subject.endswith(": nothing for you today")
        assert body.startswith("DECISIONS FOR YOU\nNo decisions for you today.")
        for part in (body, render_pm_brief_html(brief, plaintext_body=body)):
            assert "Trading on paper: 0 (0 up, 0 down)" in part
            assert "Closest to live: nothing trading on paper" in part
            assert "Waiting for approval: 0" in part
            assert "Live: 0" in part

    @pytest.mark.parametrize("owner_id", [None, 123])
    def test_imported_passes_do_not_count_as_new_passes(self, db, owner_id):
        from agentfx.agents.fleet.pm_brief import build_morning_email
        from agentfx.agents.fleet.portfolio_manager import _snapshot_platform_state
        from agentfx.api import models

        self._seed(db)
        evolution = db.get(models.EvolutionRun, "evorun_20261027_ab12cd34")
        evolution.created_by = 123
        evolution.imported_from_run_id = "already-validated-search"
        db.commit()
        now = datetime.now(UTC)
        brief = build_morning_email(
            db,
            today=now.date(),
            state=_snapshot_platform_state(db),
            recommendations=[],
            genome_facts={},
            owner_id=owner_id,
            queue={},
            previous_brief_at=None,
            actions_through=now,
        )
        assert brief.factory[0] == (
            "Searching: 0 strategy searches in the past 7 days; 0 new strategies passed testing"
        )
        assert "No new strategy has passed testing in the past 7 days." in brief.worries

    def test_brief_uses_queue_forward_test_and_logged_actions(self, db, monkeypatch):
        from agentfx.agents.fleet.pm_brief import build_morning_email
        from agentfx.agents.fleet.portfolio_manager import (
            _approval_queue,
            _snapshot_platform_state,
        )
        from agentfx.api import models
        from agentfx.api.models.agent_decision import AgentDecision
        from agentfx.api.services import paper as paper_service

        self._seed(db)
        now = datetime.now(UTC)
        evolution = db.get(models.EvolutionRun, "evorun_20261027_ab12cd34")
        evolution.created_by = 123
        for run_id, name, pnl, status, owner in [
            ("closest", "RSI Stoch Swing", 10, models.RunStatus.RUNNING, 123),
            ("failed", "Failed test", -1, models.RunStatus.RUNNING, 123),
            ("early", "Early test", -2, models.RunStatus.ERROR, 123),
            ("other", "Other user's test", 3, models.RunStatus.RUNNING, 456),
        ]:
            db.add(
                models.Run(
                    id=run_id,
                    user_id=owner,
                    pair="GBP_USD",
                    parameters={"name": name, "granularity": "H4"},
                    environment=models.RunEnvironment.PAPER,
                    status=status,
                    pnl=pnl,
                )
            )
        db.add(
            models.Run(
                id="live",
                user_id=123,
                pair="GBP_USD",
                parameters={},
                environment=models.RunEnvironment.LIVE,
                status=models.RunStatus.RUNNING,
            )
        )
        for index, (action, hours_ago) in enumerate(
            [
                ("started_evolution_run", 1),
                ("started_evolution_run", 2),
                ("started_evolution_run", 28),
                ("evolution_filler", 1),
            ]
        ):
            db.add(
                AgentDecision(
                    id=str(index),
                    agent_role="PM",
                    action=action,
                    decision_key=str(index),
                    created_at=now - timedelta(hours=hours_ago),
                )
            )
        db.commit()

        evaluations = {
            "closest": ("in_progress", 23),
            "failed": ("failed", 100),
            "early": ("in_progress", 4),
        }

        def evaluate(db, run):
            status, trades = evaluations[run.id]
            return SimpleNamespace(
                status=status,
                eligible_for_live=False,
                progress_pct=trades,
                trades_remaining=100 - trades,
                closed_trades=trades,
                min_closed_trades=100,
            )

        monkeypatch.setattr(paper_service, "evaluate_paper_run_forward_test", evaluate)
        queues = {}
        state = _snapshot_platform_state(db, approval_queues=queues)
        brief = build_morning_email(
            db,
            today=now.date(),
            state=state,
            recommendations=[],
            genome_facts={},
            owner_id=123,
            queue=_approval_queue(db, 123, queues),
            previous_brief_at=now - timedelta(hours=24),
            actions_through=now,
        )
        assert brief.factory == (
            "Searching: 1 strategy search in the past 7 days; 2 new strategies passed testing",
            "Waiting for approval: 2",
            "Trading on paper: 3 (1 up, 2 down; 1 not running)",
            "Closest to live: GBP/USD 4-hour — RSI Stoch Swing, 23 of 100 trades",
            "Live: 1",
        )
        assert brief.actions == "I started 2 strategy searches since the last brief."
        assert brief.worries == (
            "1 paper run is not running.",
            "2 paper runs have lost money so far.",
        )

    def test_consecutive_briefs_count_each_search_start_once(self, db, monkeypatch):
        from agentfx.agents.fleet import portfolio_manager as pm
        from agentfx.api.models.agent_decision import AgentDecision

        first_cutoff = datetime.now(UTC) + timedelta(minutes=5)
        clock = first_cutoff

        class BriefClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock

        def log_start(key, when):
            db.add(
                AgentDecision(
                    id=key,
                    agent_role="PM",
                    action="started_evolution_run",
                    decision_key=key,
                    created_at=when,
                )
            )
            db.commit()

        def schedule(**kwargs):
            if clock == first_cutoff:
                log_start("morning-start", first_cutoff - timedelta(minutes=1))
            return []

        monkeypatch.setattr(pm, "datetime", BriefClock)
        monkeypatch.setattr(
            pm,
            "_call_haiku",
            lambda *args: SimpleNamespace(output=None, skipped_reason="test"),
        )
        monkeypatch.setattr(pm, "_execute_evolution_actions", schedule)
        monkeypatch.setattr(pm, "write_memory_file", MagicMock())
        email = MagicMock()
        monkeypatch.setattr(pm, "_email_brief", email)

        pm._write_morning_brief(db=db, today=clock.date())
        assert (
            email.call_args.args[0].actions
            == "I started 1 strategy search in the past day."
        )
        assert (
            pm._recent_pm_summaries(db)[0]["actions_through_utc"]
            == first_cutoff.isoformat()
        )

        log_start("first-unreported-start", first_cutoff)
        clock += timedelta(days=1)
        pm._write_morning_brief(db=db, today=clock.date())
        assert (
            email.call_args.args[0].actions
            == "I started 1 strategy search since the last brief."
        )

    def test_snapshot_includes_queue_for_owners_outside_shortlist(
        self, db, monkeypatch
    ):
        from agentfx.agents.fleet.portfolio_manager import (
            _render_user_prompt,
            _snapshot_platform_state,
        )
        from agentfx.api import models

        self._seed(db)
        monkeypatch.setattr(
            "agentfx.agents.fleet.pm_scheduler.settings.CANDLE_INSTRUMENTS",
            "AUD_USD,EUR_USD",
        )
        monkeypatch.setattr(
            "agentfx.agents.fleet.pm_scheduler.settings.CANDLE_GRANULARITIES", "M30"
        )
        db.add_all(
            [
                models.EvolutionRun(
                    id="eur-evolution",
                    created_by=42,
                    status=models.EvolutionRunStatus.COMPLETED,
                    instrument="EUR_USD",
                    granularity="M30",
                    config_json={},
                    stop_conditions_json={},
                ),
                models.Generation(id="eur-generation", run_id="eur-evolution", index=0),
                *[
                    models.StrategyGenome(
                        id=f"aud-candidate-{i}",
                        generation_id="gen_evorun_20261027_ab12cd34_003",
                        dsl_json={},
                        parent_ids=[],
                        origin=models.GenomeOrigin.SEED,
                        fitness=2,
                        validator_passed=True,
                    )
                    for i in range(5)
                ],
                models.StrategyGenome(
                    id=_GENOME_C,
                    generation_id="eur-generation",
                    dsl_json={},
                    parent_ids=[],
                    origin=models.GenomeOrigin.SEED,
                    fitness=1,
                    validator_passed=True,
                ),
            ]
        )
        db.commit()

        state = _snapshot_platform_state(db)

        assert _GENOME_C not in {genome["id"] for genome in state["validated_genomes"]}
        assert _GENOME_C in state["approval_queue_genome_ids"]
        aud, eur = state["evolution_scheduling_context"]["per_pair_coverage"]
        assert aud["current_best_genome_deployment_status"] == "neither"
        assert eur["current_best_genome_id"] == _GENOME_C
        assert eur["current_best_genome_deployment_status"] == "waiting_for_approval"
        assert "approval_queue_genome_ids" not in _render_user_prompt(state, [])

    def test_prior_briefs_skip_scheduler_and_filler_decisions(self, db):
        from datetime import timedelta

        from agentfx.agents.fleet.portfolio_manager import _recent_pm_summaries
        from agentfx.api.models.agent_decision import AgentDecision

        now = datetime.now(UTC)
        actions = [
            ("PM", "morning_brief"),
            ("PM", "morning_brief"),
            ("PM", "started_evolution_run"),
            ("PM", "morning_brief"),
            ("PM", "morning_brief"),
            ("PM", "evolution_filler"),
            ("QA", "morning_brief"),
            ("PM", "started_evolution_run"),
        ]
        for index, (role, action) in enumerate(actions):
            db.add(
                AgentDecision(
                    id=str(index),
                    agent_role=role,
                    action=action,
                    decision_key=f"decision-{index}",
                    created_at=now + timedelta(hours=index),
                    outputs_json={"brief": {"headline": f"brief-{index}"}},
                )
            )
        db.commit()

        assert [brief["headline"] for brief in _recent_pm_summaries(db)] == [
            "brief-4",
            "brief-3",
            "brief-1",
        ]
