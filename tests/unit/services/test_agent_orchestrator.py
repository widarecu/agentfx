"""Unit tests for `agentfx.services.agent_orchestrator`.

Focus on:
- Budget accounting (daily cap + monthly alert threshold).
- Lifespan task gating (`AGENT_FLEET_ENABLED` false → no tasks).
- One-shot monthly alert (sentinel file + idempotence).

The async lifespan task itself is covered via the smaller
`register_lifespan_tasks` + `shutdown_lifespan_tasks` surface —
testing the sleep loop directly would be slow and brittle.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event, current_thread, get_ident
from unittest.mock import MagicMock, patch

import pytest

from agentfx.agents.fleet import (
    case_files,
    pe_workspace,
    platform_engineer,
    pm_factory_review,
    portfolio_manager,
    pr_reviewer,
    qa_digest,
    quant_analyst,
)
from agentfx.services import agent_orchestrator

pytestmark = pytest.mark.unit


def test_pm_tick_reserves_weekly_spend_and_does_not_block_the_daily_brief(monkeypatch):
    db = MagicMock()
    events = []

    @contextmanager
    def session():
        yield db

    def review(*, db, now, can_spend):
        assert not can_spend(0.20)
        assert can_spend(0.05)
        events.append("review")
        raise RuntimeError("review failed")

    monkeypatch.setattr(agent_orchestrator, "SessionLocal", session)
    monkeypatch.setattr(agent_orchestrator.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.00)
    monkeypatch.setattr(agent_orchestrator, "_usd_spent_on", lambda db, **_: 1.90)
    monkeypatch.setattr(pm_factory_review, "run_factory_review_if_due", review)
    monkeypatch.setattr(
        portfolio_manager,
        "run_morning_brief_if_due",
        lambda **_: events.append("brief"),
    )
    agent_orchestrator._pm_daily_tick()

    assert events == ["review", "brief"]
    db.rollback.assert_called_once()


@pytest.mark.asyncio
async def test_case_rebuild_is_dispatched_before_the_qa_report_tick(monkeypatch):
    dispatched = []

    async def dispatch(tick):
        dispatched.append(tick)

    async def sync():
        dispatched.append(agent_orchestrator._qa_case_sync_tick)

    async def stop_after_iteration(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(agent_orchestrator, "_run_fleet_tick", dispatch)
    monkeypatch.setattr(agent_orchestrator, "_run_qa_case_sync_tick", sync)
    monkeypatch.setattr(agent_orchestrator.asyncio, "sleep", stop_after_iteration)
    with pytest.raises(asyncio.CancelledError):
        await agent_orchestrator._qa_scan_loop()
    assert dispatched == [
        agent_orchestrator._qa_case_sync_tick,
        agent_orchestrator._qa_scan_tick,
    ]


@pytest.mark.parametrize(
    ("completed", "expected"),
    [
        (False, {"rebuild_seconds": 300, "max_rebuild": 100}),
        (True, {"rebuild_seconds": 30}),
    ],
)
@pytest.mark.parametrize("within_budget", [True, False])
def test_qa_case_sync_uses_longer_cold_start_window(
    monkeypatch, completed, expected, within_budget
):
    session = MagicMock()
    db = session.return_value.__enter__.return_value
    monkeypatch.setattr(agent_orchestrator, "SessionLocal", session)
    monkeypatch.setattr(agent_orchestrator.settings, "AGENT_LINEAR_ENABLED", True)
    monkeypatch.setattr(
        agent_orchestrator, "is_within_daily_budget", lambda _: within_budget
    )
    monkeypatch.setattr(case_files, "case_sync_completed", lambda _: completed)
    sync = MagicMock()
    monkeypatch.setattr(case_files, "sync_case_files", sync)
    clock = MagicMock(wraps=datetime)
    clock.now.side_effect = [
        datetime(2026, 12, 1, 12, tzinfo=UTC),
        datetime(2026, 12, 1, 12, 30, tzinfo=UTC),
    ]
    monkeypatch.setattr(agent_orchestrator, "datetime", clock)
    agent_orchestrator._qa_case_sync_tick()
    start_offset = int(datetime(2026, 12, 1, 12, tzinfo=UTC).timestamp()) // 1800
    sync.assert_called_once_with(db, start_offset=start_offset, **expected)
    agent_orchestrator._qa_case_sync_tick()
    sync.assert_called_with(db, start_offset=start_offset + 1, **expected)


# ─────────────────────────────────────────────────────────────────────
# Budget accounting
# ─────────────────────────────────────────────────────────────────────


class TestDailyBudget:
    def _db_returning(self, total: float) -> MagicMock:
        """Build a MagicMock session whose daily spend query returns
        the given scalar."""
        db = MagicMock()
        db.query.return_value.filter.return_value.filter.return_value.scalar.return_value = total  # noqa: E501
        return db

    def test_zero_spend_is_within_budget(self):
        db = self._db_returning(0.0)
        assert agent_orchestrator.is_within_daily_budget(db=db) is True

    def test_spend_below_cap_is_within_budget(self):
        db = self._db_returning(1.00)
        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.00
        ):
            assert agent_orchestrator.is_within_daily_budget(db=db) is True

    def test_spend_above_cap_is_rejected(self):
        db = self._db_returning(5.00)
        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.00
        ):
            assert agent_orchestrator.is_within_daily_budget(db=db) is False

    def test_spend_at_cap_is_rejected(self):
        """Hard cap is exclusive — spending exactly the cap halts the
        next run, so a budget breach can't start a run that pushes
        us over."""
        db = self._db_returning(2.00)
        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_DAILY_USD_CAP", 2.00
        ):
            assert agent_orchestrator.is_within_daily_budget(db=db) is False


class TestMonthlyAlert:
    def _db_returning_total(self, total: float) -> MagicMock:
        db = MagicMock()
        db.query.return_value.filter.return_value.scalar.return_value = total
        return db

    def test_below_threshold_does_not_alert(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = self._db_returning_total(5.00)
        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_MONTHLY_USD_ALERT", 20.00
        ):
            assert agent_orchestrator.should_alert_monthly_overspend(db=db) is False

    def test_crossing_threshold_fires_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = self._db_returning_total(25.00)
        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_MONTHLY_USD_ALERT", 20.00
        ):
            first = agent_orchestrator.should_alert_monthly_overspend(db=db)
            second = agent_orchestrator.should_alert_monthly_overspend(db=db)

        assert first is True
        assert second is False  # sentinel prevented double-fire

    def test_sentinel_is_per_month(self, tmp_path, monkeypatch):
        """Crossing the threshold in a new calendar month must fire
        the alert again — Wilson wants a monthly tripwire, not a
        once-per-deploy one."""
        monkeypatch.setenv("AGENT_MEMORY_ROOT", str(tmp_path))
        db = self._db_returning_total(25.00)

        oct_date = datetime(2026, 10, 15, tzinfo=UTC).date()
        nov_date = datetime(2026, 11, 15, tzinfo=UTC).date()

        with patch.object(
            agent_orchestrator.settings, "AGENT_FLEET_MONTHLY_USD_ALERT", 20.00
        ):
            fired_oct = agent_orchestrator.should_alert_monthly_overspend(
                db=db, today=oct_date
            )
            fired_oct_again = agent_orchestrator.should_alert_monthly_overspend(
                db=db, today=oct_date
            )
            fired_nov = agent_orchestrator.should_alert_monthly_overspend(
                db=db, today=nov_date
            )

        assert fired_oct is True
        assert fired_oct_again is False
        assert fired_nov is True


# ─────────────────────────────────────────────────────────────────────
# Lifespan gating
# ─────────────────────────────────────────────────────────────────────


class TestLifespanGating:
    async def test_reviewer_tick_passes_lifespan_shutdown_signal(self, monkeypatch):
        monkeypatch.setattr(agent_orchestrator, "_reviewer_stopping", Event())
        session = MagicMock()
        monkeypatch.setattr(agent_orchestrator, "SessionLocal", session)
        poll = MagicMock()
        monkeypatch.setattr(pr_reviewer, "poll_pipeline_reviews", poll)

        agent_orchestrator._pr_reviewer_poll_tick()

        poll.assert_called_once()
        assert poll.call_args.args == (session.return_value.__enter__.return_value,)
        should_stop = poll.call_args.kwargs["should_stop"]
        assert not should_stop()
        await agent_orchestrator.shutdown_lifespan_tasks()
        assert should_stop()

    def test_disabled_flag_registers_no_tasks(self):
        with patch.object(agent_orchestrator.settings, "AGENT_FLEET_ENABLED", False):
            tasks = agent_orchestrator.register_lifespan_tasks()
        assert tasks == []

    async def test_enabled_flag_starts_all_fleet_tasks(self):
        """`create_task` requires a running loop — pytest-asyncio
        `auto` mode (see conftest) provides one when the test itself
        is async. We patch all three loops to no-ops and cleanly
        shutdown so leftover pending tasks don't pollute other tests."""

        async def _noop():
            return None

        with (
            patch.object(agent_orchestrator.settings, "AGENT_FLEET_ENABLED", True),
            patch("agentfx.services.agent_orchestrator._pm_daily_loop", _noop),
            patch(
                "agentfx.services.agent_orchestrator._evolution_filler_loop",
                _noop,
            ),
            patch("agentfx.services.agent_orchestrator._qa_scan_loop", _noop),
            patch("agentfx.services.agent_orchestrator._pe_scan_loop", _noop),
            patch(
                "agentfx.services.agent_orchestrator._pe_workspace_poll_loop",
                _noop,
            ),
        ):
            tasks = agent_orchestrator.register_lifespan_tasks()
            assert len(tasks) == 5
            names = {t.get_name() for t in tasks}
            assert names == {
                "fleet_pm_daily",
                "fleet_evolution_filler",
                "fleet_qa_scan",
                "fleet_pe_scan",
                "fleet_pe_workspace_poll",
            }
            await agent_orchestrator.shutdown_lifespan_tasks()

    @pytest.mark.asyncio
    async def test_case_sync_worker_does_not_block_fleet_ticks(self, monkeypatch):
        loop = asyncio.get_running_loop()
        started = loop.create_future()
        release = Event()
        fleet_threads = []

        async def idle():
            return None

        def sync():
            loop.call_soon_threadsafe(started.set_result, current_thread().name)
            release.wait(timeout=5)

        monkeypatch.setattr(agent_orchestrator.settings, "AGENT_FLEET_ENABLED", True)
        for name in (
            "_pm_daily_loop",
            "_evolution_filler_loop",
            "_pe_scan_loop",
            "_qa_scan_loop",
            "_pe_workspace_poll_loop",
        ):
            monkeypatch.setattr(agent_orchestrator, name, idle)
        monkeypatch.setattr(agent_orchestrator, "_qa_case_sync_tick", sync)
        agent_orchestrator.register_lifespan_tasks()
        sync_task = asyncio.create_task(agent_orchestrator._run_qa_case_sync_tick())
        try:
            assert (await asyncio.wait_for(started, timeout=2)).startswith(
                "qa-case-sync"
            )
            await asyncio.wait_for(
                agent_orchestrator._run_fleet_tick(
                    lambda: fleet_threads.append(current_thread().name)
                ),
                timeout=2,
            )
            assert fleet_threads[0].startswith("fleet")
            assert not sync_task.done()
        finally:
            release.set()
            await sync_task
            await agent_orchestrator.shutdown_lifespan_tasks()
        assert agent_orchestrator._qa_case_sync_executor is None


@pytest.mark.parametrize(
    ("agent_module", "entry_point", "result"),
    [
        (portfolio_manager, "run_morning_brief_if_due", None),
        (portfolio_manager, "run_evolution_filler", 0),
        (quant_analyst, "scan_and_run_reports", 0),
        (platform_engineer, "scan_and_dispatch", (0, 0)),
        (pe_workspace, "poll_running_dispatches", {}),
    ],
)
async def test_fleet_tick_keeps_event_loop_responsive(
    monkeypatch, agent_module, entry_point, result
):
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    heartbeat = loop.create_future()
    release = Event()
    db = object()
    opened_in = []
    called_in = []
    closed_in = []

    @contextmanager
    def session():
        opened_in.append(get_ident())
        try:
            yield db
        finally:
            closed_in.append(get_ident())

    def block(db_arg):
        assert db_arg is db
        called_in.append(get_ident())
        loop.call_soon_threadsafe(lambda: heartbeat.set_result(not closed_in))
        release.wait(timeout=0.1 if get_ident() == loop_thread else 5)
        return result

    monkeypatch.setattr(agent_module, entry_point, lambda db, **_: block(db))
    monkeypatch.setattr(
        pm_factory_review, "run_factory_review_if_due", lambda **_: None
    )
    monkeypatch.setattr(agent_orchestrator, "SessionLocal", session)
    monkeypatch.setattr(agent_orchestrator, "is_within_daily_budget", lambda db: True)
    monkeypatch.setattr(agent_orchestrator.settings, "AGENT_FLEET_ENABLED", True)
    monkeypatch.setattr(
        agent_orchestrator.settings,
        "AGENT_PE_WORKSPACE_ENABLED",
        agent_module is pe_workspace,
    )
    monkeypatch.setattr(
        quant_analyst, "scan_for_technical_anomalies", lambda *, db, can_spend: False
    )
    monkeypatch.setattr(qa_digest, "deliver_qa_emails", lambda *, db: 0)

    async def idle():
        return None

    task_for_entry_point = {
        "run_morning_brief_if_due": "_pm_daily_loop",
        "run_evolution_filler": "_evolution_filler_loop",
        "scan_and_run_reports": "_qa_scan_loop",
        "scan_and_dispatch": "_pe_scan_loop",
        "poll_running_dispatches": "_pe_workspace_poll_loop",
    }
    for loop_name in task_for_entry_point.values():
        if loop_name != task_for_entry_point[entry_point]:
            monkeypatch.setattr(agent_orchestrator, loop_name, idle)

    agent_orchestrator.register_lifespan_tasks()
    try:
        assert await asyncio.wait_for(asyncio.shield(heartbeat), timeout=5)
        assert opened_in == called_in
        assert called_in[0] != loop_thread
    finally:
        release.set()
        await agent_orchestrator.shutdown_lifespan_tasks()

    assert called_in == closed_in
