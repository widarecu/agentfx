"""v0.8.x Agent Fleet orchestrator.

Scope at this phase (v0.8.0 Phase A):

- Register a FastAPI lifespan hook that spawns one asyncio task per
  active agent (currently only the Portfolio Manager daily brief).
- Enforce the daily USD cap defined in `settings.AGENT_FLEET_DAILY_USD_CAP`
  by consulting today's cumulative `usd_cost` across `agent_decisions`
  before dispatching the next run.
- Alert on monthly spend crossing `AGENT_FLEET_MONTHLY_USD_ALERT`
  (one-shot email, idempotent via `agent_memory/_alerts/`).

Everything else — QA, PE workspaces, RA, scheduling tool, auto-
approve — comes in later phases per the plan.

Why a single orchestrator and not one task per agent file?
Observability. One scheduler loop means one place to see "which
agents are armed, when do they next fire, what did they last
spend." Spreads out quickly as the fleet grows otherwise.

Why asyncio + sleep rather than APScheduler?
Zero new dependencies. The ingestion worker already uses the same
pattern (loop with sleep inside the FastAPI lifespan — see
`candle_ingestion.py`). Keeps v0.8.0 Phase A at the smallest
possible blast radius; APScheduler can land later if real cron
semantics are needed (e.g. "exactly 09:00 UTC regardless of
drift").
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from agentfx.agents.fleet.log_buffer import get_global_buffer
from agentfx.agents.fleet.memory import agent_memory_root, write_memory_file
from agentfx.api.core.config import settings
from agentfx.api.core.database import SessionLocal
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.services.platform_warnings import FundingEvent

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Budget accounting
# ─────────────────────────────────────────────────────────────────────


def _usd_spent_on(db: Session, *, day: date) -> float:
    """Sum of `usd_cost` across all agent_decisions created on `day`."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    end = start + timedelta(days=1)
    total = (
        db.query(func.coalesce(func.sum(AgentDecision.usd_cost), 0.0))
        .filter(AgentDecision.created_at >= start)
        .filter(AgentDecision.created_at < end)
        .scalar()
    )
    return float(total or 0.0)


def _usd_spent_month_to_date(db: Session, *, today: date) -> float:
    """Sum of `usd_cost` across all agent_decisions this calendar month."""
    start = datetime(today.year, today.month, 1, tzinfo=UTC)
    total = (
        db.query(func.coalesce(func.sum(AgentDecision.usd_cost), 0.0))
        .filter(AgentDecision.created_at >= start)
        .scalar()
    )
    return float(total or 0.0)


def is_within_daily_budget(
    db: Session,
    *,
    today: date | None = None,
    max_fraction: float = 1.0,
    reserve_usd: float = 0.0,
) -> bool:
    """Return True iff today's cumulative fleet spend is under the cap.

    The cap is `settings.AGENT_FLEET_DAILY_USD_CAP` scaled by `max_fraction`.
    Callers can use a smaller fraction to leave headroom for other work
    or reserve the estimated cost of the next call.
    """
    today = today or datetime.now(UTC).date()
    spent = _usd_spent_on(db, day=today)
    return spent + reserve_usd < settings.AGENT_FLEET_DAILY_USD_CAP * max_fraction


def _log_daily_cap_skip(job: str) -> None:
    logger.info(
        "agent_orchestrator: %s skipped until fleet budget is available (UTC day %s)",
        job,
        datetime.now(UTC).date(),
        extra=FundingEvent.DAILY_CAP.log_extra,
    )


def should_alert_monthly_overspend(db: Session, *, today: date | None = None) -> bool:
    """Return True iff month-to-date spend crossed the alert threshold
    AND the one-shot sentinel for this month has not been written.

    Writes the sentinel on True so the next call returns False — the
    alert is one-shot per calendar month.
    """
    today = today or datetime.now(UTC).date()
    spent = _usd_spent_month_to_date(db, today=today)
    if spent < settings.AGENT_FLEET_MONTHLY_USD_ALERT:
        return False

    sentinel_rel = f"_alerts/monthly_overspend_{today.strftime('%Y-%m')}.marker"
    sentinel_abs = agent_memory_root() / sentinel_rel
    if sentinel_abs.exists():
        return False

    # Fire — write sentinel so this won't fire again this month.
    write_memory_file(
        sentinel_rel,
        f"Fired at {datetime.now(UTC).isoformat()} UTC after month-to-date "
        f"spend ${spent:.2f} crossed ${settings.AGENT_FLEET_MONTHLY_USD_ALERT:.2f}.\n",
    )
    return True


# ─────────────────────────────────────────────────────────────────────
# Lifespan task
# ─────────────────────────────────────────────────────────────────────


_fleet_executor: ThreadPoolExecutor | None = None
_qa_case_sync_executor: ThreadPoolExecutor | None = None
_reviewer_stopping = Event()


async def _run_fleet_tick(tick: Callable[[], None]) -> None:
    assert _fleet_executor is not None
    await asyncio.get_running_loop().run_in_executor(_fleet_executor, tick)


async def _run_qa_case_sync_tick() -> None:
    assert _qa_case_sync_executor is not None
    await asyncio.get_running_loop().run_in_executor(
        _qa_case_sync_executor, _qa_case_sync_tick
    )


def _pm_daily_tick() -> None:
    from agentfx.agents.fleet.pm_factory_review import run_factory_review_if_due
    from agentfx.agents.fleet.portfolio_manager import run_morning_brief_if_due

    with SessionLocal() as db:
        now = datetime.now(UTC)
        try:
            run_factory_review_if_due(
                db=db,
                now=now,
                can_spend=lambda reserve: is_within_daily_budget(
                    db, today=now.date(), reserve_usd=reserve
                ),
            )
        except Exception:
            logger.exception("agent_orchestrator: PM weekly factory review failed")
            db.rollback()

        if not is_within_daily_budget(db):
            _log_daily_cap_skip("PM run")
        else:
            run_morning_brief_if_due(db=db)


async def _pm_daily_loop() -> None:
    """Poll for the Portfolio Manager daily brief and weekly factory review.

    Simple sleep loop — on wake, checks whether today's brief has
    been written yet, and if not, invokes the PM. On error, logs and
    continues (the alert goes out to Wilson via the standard
    notification path when PM email send fails).

    Lazy imports keep the orchestrator module importable without the
    full fleet surface loaded (useful for the no-op `register`
    path when `AGENT_FLEET_ENABLED=False`).
    """
    logger.info("agent_orchestrator: PM daily loop armed")
    while True:
        try:
            await _run_fleet_tick(_pm_daily_tick)
        except Exception:  # noqa: BLE001 — the orchestrator must never crash
            logger.exception("agent_orchestrator: PM loop iteration failed")

        # Sleep ~1h; wake up to re-check at least that often. The PM
        # itself handles "is it 09:00 UTC yet" — this is just a
        # polling cadence for the time check.
        await asyncio.sleep(60 * 60)


# Evolution filler cadence — top up the daily evolution budget
# throughout the day so the morning brief isn't the only trigger
# (Wilson 2026-10-22: "I'd even say to keep trying evolutions one
# after other until we clear at least one"). 2h strikes a balance:
# frequent enough to use the full daily cap of 10 if warranted,
# bounded enough that Haiku filler costs stay under ~$0.20/day.
_EVOLUTION_FILLER_SECONDS = 60 * 60 * 2


def _evolution_filler_tick() -> None:
    from agentfx.agents.fleet.portfolio_manager import run_evolution_filler

    with SessionLocal() as db:
        if not is_within_daily_budget(db):
            _log_daily_cap_skip("filler")
        else:
            fired = run_evolution_filler(db=db)
            if fired:
                logger.info("agent_orchestrator: filler fired %d evolution(s)", fired)


async def _evolution_filler_loop() -> None:
    """Top-up filler for the daily evolution budget. Runs every
    _EVOLUTION_FILLER_SECONDS between morning briefs. Never raises.
    """
    logger.info(
        "agent_orchestrator: evolution filler loop armed (cadence=%ds)",
        _EVOLUTION_FILLER_SECONDS,
    )
    while True:
        try:
            await _run_fleet_tick(_evolution_filler_tick)
        except Exception:
            logger.exception("agent_orchestrator: filler loop iteration failed")
        await asyncio.sleep(_EVOLUTION_FILLER_SECONDS)


# PE scan cadence — 15 min, so Wilson's "promote to Ready" expectations
# match reality (end-to-end latency: Opus 5 forms proposal → scan →
# dispatch, all inside ~15 min). Spend stays bounded because
# `is_within_daily_budget` gates the scan body and `_proposal_key_for`
# dedupes repeat work orders, so a 15-min scan does zero LLM work
# unless there's genuinely new QA output. The earlier 24h cadence
# combined with Railway's frequent deploys (which restart the sleep
# clock) meant the only scan that EVER fired was the one on boot;
# fine when the fleet idled for days, bug when the fleet is active.
_PE_SCAN_SECONDS = 60 * 15

# PE workspace poll cadence — managed-agents sessions typically take
# minutes to tens of minutes to terminate. 10 min keeps the status
# dashboard fresh without hammering the API.
_PE_WORKSPACE_POLL_SECONDS = 60 * 10


def _pe_workspace_poll_tick() -> None:
    from agentfx.agents.fleet.pe_workspace import (
        pe_workspace_operation_lock,
        poll_running_dispatches,
    )

    with pe_workspace_operation_lock, SessionLocal() as db:
        counts = poll_running_dispatches(db)
        if counts.get("checked"):
            logger.info(
                "agent_orchestrator: PE workspace poll "
                "checked=%d pr_open=%d tests_failed=%d failed=%d completed_no_pr=%d",
                counts.get("checked", 0),
                counts.get("pr_open", 0),
                counts.get("tests_failed", 0),
                counts.get("failed", 0),
                counts.get("completed_no_pr", 0),
            )


async def _pe_workspace_poll_loop() -> None:
    """Poll running Managed Agents workspace sessions; transition
    terminated ones to PR_OPEN / TESTS_FAILED / WORKSPACE_FAILED.
    Only runs when the workspace flag is on. Never raises."""
    enabled = bool(getattr(settings, "AGENT_PE_WORKSPACE_ENABLED", False))
    logger.info(
        "agent_orchestrator: PE workspace poll loop armed (cadence=%ds, enabled=%s)",
        _PE_WORKSPACE_POLL_SECONDS,
        enabled,
    )
    while True:
        try:
            if getattr(settings, "AGENT_PE_WORKSPACE_ENABLED", False):
                await _run_fleet_tick(_pe_workspace_poll_tick)
        except Exception:
            logger.exception("agent_orchestrator: PE workspace poll iteration failed")
        await asyncio.sleep(_PE_WORKSPACE_POLL_SECONDS)


def _pr_reviewer_poll_tick() -> None:
    from agentfx.agents.fleet.pr_reviewer import poll_pipeline_reviews

    with SessionLocal() as db:
        poll_pipeline_reviews(db, should_stop=_reviewer_stopping.is_set)


async def _pr_reviewer_poll_loop() -> None:
    """Review pipeline PRs on the reviewer's independent cadence."""
    while True:
        try:
            await _run_fleet_tick(_pr_reviewer_poll_tick)
        except Exception:
            logger.exception("agent_orchestrator: pipeline review iteration failed")
        await asyncio.sleep(settings.AGENT_REVIEWER_POLL_SECONDS)


def _pe_scan_tick() -> None:
    from agentfx.agents.fleet.pe_workspace import pe_workspace_operation_lock
    from agentfx.agents.fleet.platform_engineer import scan_and_dispatch

    with pe_workspace_operation_lock, SessionLocal() as db:
        if not is_within_daily_budget(db):
            _log_daily_cap_skip("PE scan")
        else:
            _, attempted = scan_and_dispatch(db=db)
            if attempted:
                logger.info(
                    "agent_orchestrator: PE attempted %d workspace dispatch(es)",
                    attempted,
                )


async def _pe_scan_loop() -> None:
    """15-min scan: Linear-driven PE dispatch. Lists Ready AFX
    issues the fleet filed, applies the retry gate, dispatches
    eligible ones to the Managed Agents workspace. Never raises.

    2026-11-01: Phase 1 (`scan_and_propose`) is removed — the
    Managed Agents session now does its own code reasoning inside
    the sandbox from the Linear ticket description, so there is no
    Opus-generated proposal step.

    When `AGENT_PE_WORKSPACE_ENABLED=false`, the dispatch call is a
    no-op (the adapter resolver returns a stub that records intent
    but never dispatches), so this loop is safe to run with the
    flag off.
    """
    logger.info(
        "agent_orchestrator: PE scan loop armed (cadence=%ds, workspace=%s)",
        _PE_SCAN_SECONDS,
        bool(getattr(settings, "AGENT_PE_WORKSPACE_ENABLED", False)),
    )
    while True:
        try:
            await _run_fleet_tick(_pe_scan_tick)
        except Exception:
            logger.exception("agent_orchestrator: PE scan iteration failed")

        await asyncio.sleep(_PE_SCAN_SECONDS)


# QA scan cadence. 30 min balances two concerns:
# - A new fill on paper should be analysed in roughly the same hour
#   it happens; 30 min keeps the signal fresh.
# - Each scan is cheap (DB-only count queries) until it finds a
#   candidate; too-frequent scans still cost near-nothing.
_QA_SCAN_SECONDS = 60 * 30
_QA_CASE_REBUILD_SECONDS = 30
_QA_CASE_COLD_REBUILD_SECONDS = 300
_QA_CASE_COLD_MAX_REBUILD = 100


def _qa_scan_tick() -> None:
    from agentfx.agents.fleet.case_files import track_qa_run_changes
    from agentfx.agents.fleet.qa_digest import deliver_qa_emails
    from agentfx.agents.fleet.quant_analyst import (
        scan_and_run_reports,
        scan_for_technical_anomalies,
    )

    with track_qa_run_changes(), SessionLocal() as db:

        def can_spend(reserve: float) -> bool:
            if is_within_daily_budget(db, reserve_usd=reserve):
                return True
            _log_daily_cap_skip("QA model call")
            return False

        if not is_within_daily_budget(db):
            _log_daily_cap_skip("QA analysis")
        else:
            produced = scan_and_run_reports(db=db, can_spend=can_spend)
            if produced:
                logger.info(
                    "agent_orchestrator: QA stored %d divergence report(s)", produced
                )
            # Tech-health scan is idempotent per day; this
            # call is a no-op once the day's report exists.
            if scan_for_technical_anomalies(db=db, can_spend=can_spend):
                logger.info("agent_orchestrator: QA produced tech-health report")
        emails = deliver_qa_emails(db=db)
        if emails:
            logger.info("agent_orchestrator: QA sent %d email(s)", emails)


def _qa_case_sync_tick() -> None:
    if not settings.AGENT_LINEAR_ENABLED:
        return
    from agentfx.agents.fleet.case_files import case_sync_completed, sync_case_files

    with SessionLocal() as db:
        start_offset = int(datetime.now(UTC).timestamp()) // _QA_SCAN_SECONDS
        if case_sync_completed(db):
            sync_case_files(
                db, rebuild_seconds=_QA_CASE_REBUILD_SECONDS, start_offset=start_offset
            )
        else:
            sync_case_files(
                db,
                rebuild_seconds=_QA_CASE_COLD_REBUILD_SECONDS,
                max_rebuild=_QA_CASE_COLD_MAX_REBUILD,
                start_offset=start_offset,
            )


async def _qa_scan_loop() -> None:
    """Scan paper runs for QA divergence reports every 30 minutes,
    AND fire the daily technical-health scan once per day.

    QA runs event-triggered — the scan finds paper runs with
    meaningful new activity since their last report (or any
    terminal stop_reason within the day) and dispatches a Sonnet 5
    call per run. The tech-health scan is independent of paper
    activity (the two feed different Reflexion grades) and fires
    at most once per calendar day; it analyses the backend's
    WARNING+ log buffer for anomalies the UI doesn't surface.
    """
    logger.info(
        "agent_orchestrator: QA scan loop armed (cadence=%ds)", _QA_SCAN_SECONDS
    )
    while True:
        try:
            await _run_qa_case_sync_tick()
        except Exception:
            logger.exception("agent_orchestrator: QA case sync iteration failed")

        try:
            await _run_fleet_tick(_qa_scan_tick)
        except Exception:
            logger.exception("agent_orchestrator: QA scan iteration failed")

        await asyncio.sleep(_QA_SCAN_SECONDS)


# Set from `register_lifespan_tasks`; retained so tests can inspect
# or cancel the running tasks explicitly.
_active_tasks: list[asyncio.Task[Any]] = []


def register_lifespan_tasks() -> list[asyncio.Task[Any]]:
    """Spawn the active agent lifespan tasks. Called from FastAPI
    lifespan startup only when `settings.AGENT_FLEET_ENABLED` is True.

    Returns the list of asyncio Tasks so the caller can cancel them
    on shutdown. If the feature flag is False, the function is a
    no-op and returns an empty list (NOT raise — the import must
    stay cheap for every environment, especially tests).
    """
    global _active_tasks, _fleet_executor, _qa_case_sync_executor
    if not settings.AGENT_FLEET_ENABLED:
        logger.info("agent_orchestrator: AGENT_FLEET_ENABLED=False — fleet is off")
        return []

    logger.info(
        "agent_orchestrator: starting fleet (PM=%s, QA=%s, PE=%s, daily_cap=$%.2f)",
        settings.AGENT_PM_MODEL,
        settings.AGENT_QA_MODEL,
        settings.AGENT_PE_MODEL,
        settings.AGENT_FLEET_DAILY_USD_CAP,
    )

    # Attach the process-wide log buffer BEFORE the agent loops start
    # so QA sees anything the loops themselves emit on their first
    # iteration. Idempotent — safe to call across lifespan restarts.
    get_global_buffer().attach_global_handler()
    logger.info("agent_orchestrator: log capture buffer attached")

    _fleet_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet")
    _qa_case_sync_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="qa-case-sync"
    )
    _reviewer_stopping.clear()
    _active_tasks = [
        asyncio.create_task(_pm_daily_loop(), name="fleet_pm_daily"),
        asyncio.create_task(_evolution_filler_loop(), name="fleet_evolution_filler"),
        asyncio.create_task(_qa_scan_loop(), name="fleet_qa_scan"),
        asyncio.create_task(_pe_scan_loop(), name="fleet_pe_scan"),
        asyncio.create_task(_pe_workspace_poll_loop(), name="fleet_pe_workspace_poll"),
    ]
    if settings.AGENT_REVIEWER_ENABLED:
        _active_tasks.append(
            asyncio.create_task(_pr_reviewer_poll_loop(), name="fleet_pr_reviewer_poll")
        )
    return _active_tasks


async def shutdown_lifespan_tasks() -> None:
    """Stop fleet scheduling and wait for any in-flight tick to finish."""
    global _fleet_executor, _qa_case_sync_executor
    _reviewer_stopping.set()
    for task in _active_tasks:
        task.cancel()
    executors = [
        executor
        for executor in (_fleet_executor, _qa_case_sync_executor)
        if executor is not None
    ]
    for executor in executors:
        executor.shutdown(wait=False, cancel_futures=True)
    for task in _active_tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 — shutdown must be best-effort
            logger.exception(
                "agent_orchestrator: task %s raised on shutdown", task.get_name()
            )
    _active_tasks.clear()
    await asyncio.gather(
        *(asyncio.to_thread(executor.shutdown) for executor in executors)
    )
    _fleet_executor = _qa_case_sync_executor = None


__all__ = [
    "AgentRole",
    "is_within_daily_budget",
    "should_alert_monthly_overspend",
    "register_lifespan_tasks",
    "shutdown_lifespan_tasks",
]
