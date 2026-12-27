"""Read-only threshold what-if evaluation on an older untouched historical window.

For a Gate B threshold that blocks multiple candidates in the weekly factory
review, this module:

1. Audits all stored run history (evolution runs, walk-forward folds,
   validation attempts, final-test holdout evaluations, optimization jobs,
   backtest/paper/live runs, prior what-if windows, and the sealed promotion
   holdout) for the pair and timeframe to find the largest older historical
   window no run has ever touched.
2. Verifies complete candle coverage across that window using the backtester's
   coverage and quiet-bar proof checks.
3. Computes in code (never via the LLM) the current threshold (read at runtime
   from stored validation records and ``GATE_B_THRESHOLDS``), a conservative
   proposed value, failure counts and margins, how many additional candidates
   would pass, and those candidates' read-only replay results on the untouched
   window.
4. Records the used window so later searches and what-ifs treat it as seen.

Never modifies ``gates.py``, ``validation.py``, ``policy.py``, settings,
running strategies, or the sealed promotion holdout.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from agentfx.agents.fleet.memory import DecisionRecord, record_decision
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.api.models.evolution import (
    EvolutionRun,
    Generation,
    HoldoutEvaluation,
    StrategyGenome,
    ValidationAttempt,
    ValidationFold,
)
from agentfx.api.models.market_data import Candle
from agentfx.api.models.optimization import OptimizationJob
from agentfx.api.models.run import Run, RunEnvironment, RunStatus
from agentfx.core.gates import GATE_B_THRESHOLDS
from agentfx.core.validation import FINAL_HOLDOUT, split_final_holdout
from agentfx.services import backtest

logger = logging.getLogger(__name__)

WHAT_IF_WINDOW_ACTION = "threshold_what_if_window"

_DEFAULT_MIN_WINDOW = timedelta(days=90)
_DEFAULT_MIN_BLOCKED_CANDIDATES = 2
_DEFAULT_MIN_WINDOW_TRADES = 30
_MAX_NAMED_OVERLAPS = 10

GATE_B_MEASUREMENTS = {
    "sharpe_min": ("sharpe", "Sharpe", "min", "ratio"),
    "max_drawdown": ("max_drawdown", "Maximum drawdown", "max", "pct"),
    "hit_rate_min": ("hit_rate", "Win rate", "min", "pct"),
    "min_trades": ("n_trades", "Trade count", "min", "trades"),
    "min_cagr": ("cagr", "Annualised return", "min", "pct"),
}

# Threshold specifications: (metric_key, label, direction, unit, safety_bound)
# direction: "min" means metric >= threshold; "max" means abs(metric) <= threshold.
# safety_bound: floor for "min" thresholds, ceiling for "max" thresholds.
_THRESHOLD_SPECS: dict[str, tuple[str, str, str, str, float]] = {
    key: (*GATE_B_MEASUREMENTS[key], safety_bound)
    for key, safety_bound in (
        ("min_trades", 30.0),
        ("sharpe_min", 0.5),
        ("max_drawdown", 0.20),
        ("hit_rate_min", 0.35),
        ("min_cagr", 0.01),
    )
}

_FAILURE_METRIC_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    (
        "min_trades",
        re.compile(r"^Trade Count\s+(-?\d+(?:\.\d+)?)\s*<\s*(-?\d+(?:\.\d+)?)", re.I),
        1.0,
    ),
    (
        "sharpe_min",
        re.compile(r"^Sharpe\s+(-?\d+(?:\.\d+)?)\s*<\s*(-?\d+(?:\.\d+)?)", re.I),
        1.0,
    ),
    (
        "max_drawdown",
        re.compile(
            r"^Max DD\s+(-?\d+(?:\.\d+)?)%\s*>\s*cap\s*(-?\d+(?:\.\d+)?)%", re.I
        ),
        0.01,
    ),
    (
        "hit_rate_min",
        re.compile(r"^Hit Rate\s+(-?\d+(?:\.\d+)?)%\s*<\s*(-?\d+(?:\.\d+)?)%", re.I),
        0.01,
    ),
    (
        "min_cagr",
        re.compile(
            r"^CAGR\s+([+-]?\d+(?:\.\d+)?)%\s*<\s*(?:required\s+)?([+-]?\d+(?:\.\d+)?)%",
            re.I,
        ),
        0.01,
    ),
)


@dataclass(frozen=True)
class SeenInterval:
    start: datetime
    end: datetime
    source: str
    label: str


@dataclass(frozen=True)
class AuditedWindow:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class WindowAuditResult:
    window: AuditedWindow | None
    reason: str | None
    overlapping_runs: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowReplaySummary:
    candidates_replayed: int
    total_trades: int
    median_sharpe: float
    median_cagr: float
    worst_max_drawdown: float
    median_hit_rate: float
    profitable_count: int
    within_dd_cap_count: int


@dataclass(frozen=True)
class ThresholdWhatIfOutcome:
    pair: str
    timeframe: str
    threshold_key: str
    threshold_label: str
    status: str  # "evaluated" | "skipped"
    skip_reason: str | None = None
    overlapping_runs: tuple[str, ...] = ()
    window_start: str | None = None
    window_end: str | None = None
    current_value: float | None = None
    proposed_value: float | None = None
    failed_count: int = 0
    margin_min: float | None = None
    margin_median: float | None = None
    margin_max: float | None = None
    additional_passing_count: int = 0
    window_results: WindowReplaySummary | None = None
    risks: tuple[str, ...] = ()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_dt(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        return _as_utc(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return _as_utc(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def _normalize_pair(pair: str) -> str:
    cleaned = pair.strip().upper().replace("/", "_")
    compact = cleaned.replace("_", "")
    if len(compact) == 6 and "_" not in cleaned:
        return f"{compact[:3]}_{compact[3:]}"
    return cleaned


def _pair_variants(pair: str) -> tuple[str, ...]:
    oanda = _normalize_pair(pair)
    compact = oanda.replace("_", "")
    return tuple(dict.fromkeys((oanda, compact)))


def _format_threshold_value(threshold_key: str, value: float) -> str:
    unit = _THRESHOLD_SPECS[threshold_key][3]
    if unit == "trades":
        return f"{int(round(value))} trades"
    if unit == "pct":
        return f"{value * 100:.1f}%"
    return f"{value:.2f}"


def _format_margin(threshold_key: str, value: float) -> str:
    unit = _THRESHOLD_SPECS[threshold_key][3]
    if unit == "trades":
        return f"{int(round(value))} trades"
    if unit == "pct":
        return f"{value * 100:.1f} pp"
    return f"{value:.2f}"


def recorded_what_if_windows(
    db: Session, *, pair: str, timeframe: str
) -> list[SeenInterval]:
    """Return all historical windows already used by PM threshold what-ifs."""
    target_pairs = set(_pair_variants(pair))
    tf = timeframe.strip().upper()
    rows = db.scalars(
        select(AgentDecision)
        .where(
            AgentDecision.agent_role == AgentRole.PM.value,
            AgentDecision.action == WHAT_IF_WINDOW_ACTION,
        )
        .order_by(AgentDecision.created_at.asc(), AgentDecision.id.asc())
    ).all()
    intervals: list[SeenInterval] = []
    for row in rows:
        inputs = row.inputs_json if isinstance(row.inputs_json, dict) else {}
        row_pair = inputs.get("pair")
        row_tf = inputs.get("timeframe")
        if not isinstance(row_pair, str) or not isinstance(row_tf, str):
            continue
        if (
            _normalize_pair(row_pair) not in target_pairs
            or row_tf.strip().upper() != tf
        ):
            continue
        start = _parse_dt(inputs.get("window_start"))
        end = _parse_dt(inputs.get("window_end"))
        if start is not None and end is not None and start < end:
            intervals.append(
                SeenInterval(
                    start=start,
                    end=end,
                    source="what_if",
                    label=f"prior what-if {row.decision_key}",
                )
            )
    return intervals


def record_what_if_window(
    db: Session,
    *,
    pair: str,
    timeframe: str,
    window: AuditedWindow,
    review_key: str,
    threshold_key: str,
    genome_ids: Sequence[str],
    status: str,
) -> None:
    """Record a used what-if window so later searches and what-ifs treat it as seen."""
    oanda_pair = _normalize_pair(pair)
    tf = timeframe.strip().upper()
    key = (
        f"pm_what_if_window_{oanda_pair}_{tf}_"
        f"{window.start.date().isoformat()}_{window.end.date().isoformat()}"
    )
    record_decision(
        db,
        DecisionRecord(
            agent_role=AgentRole.PM,
            action=WHAT_IF_WINDOW_ACTION,
            decision_key=key,
            inputs={
                "pair": oanda_pair,
                "timeframe": tf,
                "window_start": window.start.isoformat(),
                "window_end": window.end.isoformat(),
                "review_key": review_key,
                "threshold_key": threshold_key,
            },
            outputs={
                "status": status,
                "candidates_replayed": list(genome_ids),
            },
        ),
    )
    if genome_ids:
        bind = db.get_bind()
        is_postgres = bind is not None and bind.dialect.name == "postgresql"
        insert = pg_insert if is_postgres else sqlite_insert
        attempt = ValidationAttempt
        db.execute(
            insert(attempt).on_conflict_do_nothing(
                index_elements=[
                    attempt.genome_id,
                    attempt.instrument,
                    attempt.granularity,
                    attempt.oos_start,
                    attempt.oos_end,
                ]
            ),
            [
                {
                    "genome_id": gid,
                    "instrument": oanda_pair,
                    "granularity": tf,
                    "oos_start": window.start,
                    "oos_end": window.end,
                }
                for gid in dict.fromkeys(genome_ids)
            ],
        )
    db.flush()


def subtract_intervals(
    span: tuple[datetime, datetime],
    exclusions: Sequence[SeenInterval],
    *,
    margin: timedelta = timedelta(microseconds=1),
) -> list[tuple[datetime, datetime]]:
    """Subtract ``exclusions`` from ``span`` leaving strictly non-overlapping gaps."""
    span_start, span_end = _as_utc(span[0]), _as_utc(span[1])
    if span_start >= span_end:
        return []
    clipped: list[tuple[datetime, datetime]] = []
    for item in exclusions:
        s = max(span_start, _as_utc(item.start))
        e = min(span_end, _as_utc(item.end))
        if s < e:
            clipped.append((s, e))
    if not clipped:
        return [(span_start, span_end)]
    clipped.sort()
    merged: list[tuple[datetime, datetime]] = [clipped[0]]
    for s, e in clipped[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    gaps: list[tuple[datetime, datetime]] = []
    cursor = span_start
    for s, e in merged:
        gap_end = s - margin if s > span_start else s
        if cursor < gap_end:
            gaps.append((cursor, gap_end))
        cursor = max(cursor, e + margin)
    if cursor < span_end:
        gaps.append((cursor, span_end))
    return gaps


def _collect_seen_intervals(
    db: Session,
    *,
    pair: str,
    timeframe: str,
    available: tuple[datetime, datetime],
) -> list[SeenInterval]:
    """Collect every date range touched by any stored run or holdout."""
    oldest, newest = available
    pair_variants = _pair_variants(pair)
    tf = timeframe.strip().upper()
    seen: list[SeenInterval] = []

    # 1. Always reserve the latest FINAL_HOLDOUT of available history as the
    # sealed promotion holdout, even if no run has claimed it yet.
    _, current_holdout = split_final_holdout(oldest, newest)
    if current_holdout is not None:
        seen.append(
            SeenInterval(
                start=current_holdout[0],
                end=current_holdout[1],
                source="sealed_holdout",
                label="sealed promotion holdout",
            )
        )
    else:
        seen.append(
            SeenInterval(
                start=max(oldest, newest - FINAL_HOLDOUT),
                end=newest,
                source="sealed_holdout",
                label="sealed promotion holdout",
            )
        )

    # 2. Evolution runs (search + pinned + holdout windows).
    evo_runs = db.scalars(
        select(EvolutionRun).where(
            EvolutionRun.instrument.in_(pair_variants),
            func.upper(EvolutionRun.granularity) == tf,
        )
    ).all()
    for run in evo_runs:
        cfg = run.config_json if isinstance(run.config_json, dict) else {}
        if (
            run.stop_reason == "data_window_not_covered"
            and cfg.get("effective_data_window_start") is None
        ):
            continue
        found_window = False
        for start_key, end_key, source, suffix in (
            (
                "effective_data_window_start",
                "effective_data_window_end",
                "evolution",
                "",
            ),
            ("data_window_start", "data_window_end", "evolution", ""),
            (
                "holdout_window_start",
                "holdout_window_end",
                "sealed_holdout",
                " holdout",
            ),
        ):
            s = _parse_dt(cfg.get(start_key))
            e = _parse_dt(cfg.get(end_key))
            if s is not None and e is not None and s < e:
                seen.append(
                    SeenInterval(
                        start=s,
                        end=e,
                        source=source,
                        label=f"evolution run {run.id}{suffix}",
                    )
                )
                found_window = True
        if not found_window:
            anchor = run.completed_at or run.started_at or run.created_at
            if anchor is not None:
                anchor_utc = _as_utc(anchor)
                raw_years = cfg.get("data_years")
                years = (
                    int(raw_years)
                    if isinstance(raw_years, (int, float)) and raw_years > 0
                    else 5
                )
                seen.append(
                    SeenInterval(
                        start=anchor_utc - timedelta(days=years * 365),
                        end=anchor_utc,
                        source="evolution",
                        label=f"evolution run {run.id}",
                    )
                )
            else:
                seen.append(
                    SeenInterval(
                        start=oldest,
                        end=newest,
                        source="evolution",
                        label=f"evolution run {run.id} (unbounded)",
                    )
                )

    # 3. Walk-forward validation folds.
    fold_rows = db.execute(
        select(
            EvolutionRun.id,
            func.min(ValidationFold.fold_start),
            func.max(ValidationFold.fold_end),
        )
        .select_from(ValidationFold)
        .join(StrategyGenome, StrategyGenome.id == ValidationFold.genome_id)
        .join(Generation, Generation.id == StrategyGenome.generation_id)
        .join(EvolutionRun, EvolutionRun.id == Generation.run_id)
        .where(
            EvolutionRun.instrument.in_(pair_variants),
            func.upper(EvolutionRun.granularity) == tf,
        )
        .group_by(EvolutionRun.id)
    ).all()
    for run_id, f_start, f_end in fold_rows:
        if f_start is not None and f_end is not None:
            s, e = _as_utc(f_start), _as_utc(f_end)
            if s < e:
                seen.append(
                    SeenInterval(
                        start=s,
                        end=e,
                        source="walk_forward",
                        label=f"walk-forward validation {run_id}",
                    )
                )

    # 4. Validation attempts (retained independently of deleted evolution runs).
    for attempt in db.scalars(
        select(ValidationAttempt).where(
            ValidationAttempt.instrument.in_(pair_variants),
            func.upper(ValidationAttempt.granularity) == tf,
        )
    ):
        s, e = _as_utc(attempt.oos_start), _as_utc(attempt.oos_end)
        if s < e:
            seen.append(
                SeenInterval(
                    start=s,
                    end=e,
                    source="validation_attempt",
                    label=f"validation attempt {attempt.genome_id}",
                )
            )

    # 5. Final-test holdout evaluations.
    for holdout in db.scalars(
        select(HoldoutEvaluation).where(
            HoldoutEvaluation.instrument.in_(pair_variants),
            func.upper(HoldoutEvaluation.granularity) == tf,
        )
    ):
        s, e = _as_utc(holdout.holdout_start), _as_utc(holdout.holdout_end)
        if s < e:
            seen.append(
                SeenInterval(
                    start=s,
                    end=e,
                    source="final_test",
                    label=f"final test {holdout.genome_id}",
                )
            )

    # 6. Bayesian optimization jobs.
    for job in db.scalars(
        select(OptimizationJob).where(
            OptimizationJob.pair.in_(pair_variants),
            func.upper(OptimizationJob.timeframe) == tf,
        )
    ):
        years = int(job.data_years) if job.data_years and job.data_years > 0 else 5
        if job.data_range_start is not None and job.data_range_end is not None:
            s, e = _as_utc(job.data_range_start), _as_utc(job.data_range_end)
            early_anchor = job.started_at or job.created_at
            if early_anchor is not None:
                s = min(s, _as_utc(early_anchor) - timedelta(days=years * 365))
            if s < e:
                seen.append(
                    SeenInterval(
                        start=s,
                        end=e,
                        source="optimization",
                        label=f"optimization job {job.id}",
                    )
                )
        else:
            anchor = job.completed_at or job.started_at or job.created_at
            if anchor is not None:
                anchor_utc = _as_utc(anchor)
                early_anchor = job.started_at or job.created_at or anchor
                s = min(anchor_utc, _as_utc(early_anchor)) - timedelta(days=years * 365)
                seen.append(
                    SeenInterval(
                        start=s,
                        end=anchor_utc,
                        source="optimization",
                        label=f"optimization job {job.id}",
                    )
                )
            else:
                seen.append(
                    SeenInterval(
                        start=oldest,
                        end=newest,
                        source="optimization",
                        label=f"optimization job {job.id} (unbounded)",
                    )
                )

    # 7. Backtest / dev / paper / live runs.
    for run in db.scalars(select(Run).where(Run.pair.in_(pair_variants))):
        if run.status == RunStatus.PENDING and run.started_at is None:
            continue
        params = run.parameters if isinstance(run.parameters, dict) else {}
        run_tf = params.get("granularity") or params.get("timeframe")
        if isinstance(run_tf, str) and run_tf.strip() and run_tf.strip().upper() != tf:
            continue
        env_label = (
            "backtest"
            if run.environment == RunEnvironment.DEV
            else run.environment.value
        )
        found_run_window = False
        for start_key, end_key in (
            ("start", "end"),
            ("data_window_start", "data_window_end"),
            ("backtest_start", "backtest_end"),
            ("from_time", "to_time"),
        ):
            s = _parse_dt(params.get(start_key))
            e = _parse_dt(params.get(end_key))
            if s is not None and e is not None and s < e:
                seen.append(
                    SeenInterval(
                        start=s,
                        end=e,
                        source="run",
                        label=f"{env_label} run {run.id}",
                    )
                )
                found_run_window = True
        if run.started_at is not None:
            s = _as_utc(run.started_at)
            e = _as_utc(run.completed_at) if run.completed_at is not None else newest
            if s < e:
                seen.append(
                    SeenInterval(
                        start=s,
                        end=e,
                        source="run",
                        label=f"{env_label} run {run.id}",
                    )
                )
                found_run_window = True
        if not found_run_window and run.environment == RunEnvironment.DEV:
            seen.append(
                SeenInterval(
                    start=oldest,
                    end=newest,
                    source="run",
                    label=f"backtest run {run.id} (unbounded)",
                )
            )

    # 8. Prior what-if windows.
    seen.extend(recorded_what_if_windows(db, pair=pair, timeframe=tf))
    return seen


def verify_window_candle_coverage(
    db: Session,
    *,
    pair: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    exchange: str = "oanda",
) -> tuple[bool, str | None]:
    """Verify complete candle coverage in ``db`` for ``[start, end]``."""
    oanda_pair = _normalize_pair(pair)
    tf = timeframe.strip().upper()
    start_utc, end_utc = _as_utc(start), _as_utc(end)
    candles = db.scalars(
        select(Candle)
        .where(
            Candle.exchange == exchange,
            Candle.instrument == oanda_pair,
            Candle.timeframe == tf,
            Candle.timestamp >= start_utc,
            Candle.timestamp <= end_utc,
        )
        .order_by(Candle.timestamp.asc())
    ).all()
    if not candles:
        return (
            False,
            f"no {tf} candles stored for {oanda_pair} between "
            f"{start_utc.date().isoformat()} and {end_utc.date().isoformat()}",
        )
    timestamps = pd.DatetimeIndex(
        pd.to_datetime([_as_utc(c.timestamp) for c in candles], utc=True)
    )
    try:
        backtest._check_candle_coverage(
            timestamps,
            tf,
            start_utc,
            end_utc,
            exchange=exchange,
            prove_quiet=backtest._quiet_candle_proof(
                db, exchange, oanda_pair, tf, start_utc, end_utc, list(candles)
            ),
            prove_verified_gap=None,
        )
    except backtest.IncompleteCandleWindow as exc:
        return False, str(exc)
    return True, None


def audit_untouched_window(
    db: Session,
    *,
    pair: str,
    timeframe: str,
    min_window: timedelta = _DEFAULT_MIN_WINDOW,
    exchange: str = "oanda",
    check_coverage: Callable[
        [Session, str, str, datetime, datetime], tuple[bool, str | None]
    ]
    | None = None,
) -> WindowAuditResult:
    """Audit stored run history and return the largest untouched historical window.

    Returns ``WindowAuditResult(window=None, reason=..., overlapping_runs=...)``
    if no provably untouched window of at least ``min_window`` with complete
    candle coverage exists.
    """
    oanda_pair = _normalize_pair(pair)
    tf = timeframe.strip().upper()
    pair_label = oanda_pair.replace("_", "/")

    bounds = db.execute(
        select(func.min(Candle.timestamp), func.max(Candle.timestamp)).where(
            Candle.exchange == exchange,
            Candle.instrument == oanda_pair,
            Candle.timeframe == tf,
        )
    ).one()
    oldest_raw, newest_raw = bounds
    if oldest_raw is None or newest_raw is None:
        return WindowAuditResult(
            window=None,
            reason=f"No historical candles are stored for {pair_label} {tf}.",
        )
    oldest, newest = _as_utc(oldest_raw), _as_utc(newest_raw)
    if oldest >= newest:
        return WindowAuditResult(
            window=None,
            reason=f"Insufficient candle history for {pair_label} {tf}.",
        )

    seen = _collect_seen_intervals(
        db, pair=oanda_pair, timeframe=tf, available=(oldest, newest)
    )
    overlapping_labels = tuple(
        dict.fromkeys(
            item.label
            for item in seen
            if _as_utc(item.end) > oldest and _as_utc(item.start) < newest
        )
    )
    gaps = subtract_intervals((oldest, newest), seen)
    eligible = sorted(
        (gap for gap in gaps if gap[1] - gap[0] >= min_window),
        key=lambda g: g[1] - g[0],
        reverse=True,
    )
    if not eligible:
        min_days = int(min_window.total_seconds() // 86400)
        if overlapping_labels:
            shown = ", ".join(overlapping_labels[:_MAX_NAMED_OVERLAPS])
            extra = (
                f" (and {len(overlapping_labels) - _MAX_NAMED_OVERLAPS} more)"
                if len(overlapping_labels) > _MAX_NAMED_OVERLAPS
                else ""
            )
            reason = (
                f"No untouched historical window of at least {min_days} days exists "
                f"for {pair_label} {tf}; stored history is overlapped by: {shown}{extra}."
            )
        else:
            reason = (
                f"Available candle history for {pair_label} {tf} is shorter than "
                f"{min_days} days."
            )
        return WindowAuditResult(
            window=None,
            reason=reason,
            overlapping_runs=overlapping_labels,
        )

    coverage_fn = check_coverage or (
        lambda s, p, t, st, en: verify_window_candle_coverage(
            s, pair=p, timeframe=t, start=st, end=en, exchange=exchange
        )
    )
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    bar_step = timedelta(seconds=GRANULARITY_SECONDS.get(tf, 3600))
    missing_ts_re = re.compile(
        r"missing \S+ candle at (\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\+\d{2}:\d{2}|Z)?)"
    )
    queue: list[tuple[datetime, datetime]] = list(eligible)
    coverage_errors: list[str] = []
    splits_remaining = 16
    while queue:
        queue.sort(key=lambda span: (span[1] - span[0], span[0]), reverse=True)
        gap_start, gap_end = queue.pop(0)
        ok, err = coverage_fn(db, oanda_pair, tf, gap_start, gap_end)
        if ok:
            return WindowAuditResult(
                window=AuditedWindow(start=gap_start, end=gap_end),
                reason=None,
                overlapping_runs=overlapping_labels,
            )
        coverage_errors.append(
            f"{gap_start.date().isoformat()} to {gap_end.date().isoformat()}: "
            f"{err or 'incomplete candles'}"
        )
        if err and splits_remaining > 0:
            match = missing_ts_re.search(err)
            missing_ts = _parse_dt(match.group(1)) if match else None
            if missing_ts is not None and gap_start <= missing_ts <= gap_end:
                splits_remaining -= 1
                left_end = missing_ts - timedelta(microseconds=1)
                right_start = missing_ts + bar_step
                if left_end - gap_start >= min_window:
                    queue.append((gap_start, left_end))
                if gap_end - right_start >= min_window:
                    queue.append((right_start, gap_end))

    return WindowAuditResult(
        window=None,
        reason=(
            f"Untouched historical window for {pair_label} {tf} failed candle "
            f"coverage check ({'; '.join(coverage_errors[:3])})."
        ),
        overlapping_runs=overlapping_labels,
    )


@dataclass(frozen=True)
class _RejectedCandidate:
    genome_id: str
    pair: str
    timeframe: str
    dsl_json: dict[str, Any]
    run_config: dict[str, Any]
    thresholds: dict[str, float]
    metrics: dict[str, float]
    failed_threshold_keys: frozenset[str]
    has_non_gate_b_failure: bool
    has_fold_dd_failure: bool = False
    worst_fold_dd: float | None = None


_FOLD_DD_PATTERN = re.compile(
    r"(?:OOS fold \d+/\d+:\s*)?Max DD\s+(-?\d+(?:\.\d+)?)%\s*>\s*cap\s*(-?\d+(?:\.\d+)?)%",
    re.I,
)


def _extract_candidate_record(
    genome: StrategyGenome,
    run: EvolutionRun,
    oos_folds: Sequence[ValidationFold],
) -> _RejectedCandidate | None:
    """Extract runtime thresholds, observed metrics, and failure breakdown."""
    # Start from runtime GATE_B_THRESHOLDS (never hardcoded).
    thresholds: dict[str, float] = {k: float(v) for k, v in GATE_B_THRESHOLDS.items()}
    metrics: dict[str, float] = {}
    has_non_gate_b_failure = False
    has_fold_dd_failure = False
    worst_fold_dd: float | None = None

    fold_dds = [abs(f.max_drawdown) for f in oos_folds if f.max_drawdown is not None]
    if fold_dds:
        worst_fold_dd = float(max(fold_dds))

    wf = genome.validation_walk_forward
    if isinstance(wf, dict) and isinstance(wf.get("checks"), list):
        for check in wf["checks"]:
            if not isinstance(check, dict):
                continue
            name = check.get("name")
            if name == "aggregate_oos_gate_b":
                rec_thresholds = check.get("thresholds")
                if isinstance(rec_thresholds, dict):
                    for key in _THRESHOLD_SPECS:
                        val = rec_thresholds.get(key)
                        if isinstance(val, (int, float)) and math.isfinite(val):
                            thresholds[key] = float(val)
                rec_metrics = check.get("metrics")
                if isinstance(rec_metrics, dict):
                    for key, val in rec_metrics.items():
                        if isinstance(val, (int, float)) and math.isfinite(val):
                            metrics[key] = float(val)
            elif name == "oos_fold_floor" and check.get("passed") is False:
                fold_failures = check.get("failures")
                if isinstance(fold_failures, list) and fold_failures:
                    for item in fold_failures:
                        if not isinstance(item, str):
                            has_non_gate_b_failure = True
                            continue
                        dd_match = _FOLD_DD_PATTERN.search(item.strip())
                        if dd_match:
                            has_fold_dd_failure = True
                            dd_val = abs(float(dd_match.group(1))) * 0.01
                            worst_fold_dd = (
                                max(worst_fold_dd, dd_val)
                                if worst_fold_dd is not None
                                else dd_val
                            )
                        else:
                            has_non_gate_b_failure = True
                else:
                    has_non_gate_b_failure = True

    if not metrics and oos_folds:
        sharpes = [f.sharpe for f in oos_folds if f.sharpe is not None]
        dds = [abs(f.max_drawdown) for f in oos_folds if f.max_drawdown is not None]
        hrs = [f.hit_rate for f in oos_folds if f.hit_rate is not None]
        cagrs = [f.cagr for f in oos_folds if f.cagr is not None]
        trades = [f.n_trades for f in oos_folds if f.n_trades is not None]
        if sharpes:
            metrics["sharpe"] = float(median(sharpes))
        if dds:
            metrics["max_drawdown"] = float(median(dds))
        if hrs:
            metrics["hit_rate"] = float(median(hrs))
        if cagrs:
            metrics["cagr"] = float(median(cagrs))
        if trades:
            metrics["n_trades"] = float(sum(trades))

    if (
        isinstance(genome.validation_dsr, dict)
        and genome.validation_dsr.get("passed") is False
    ):
        has_non_gate_b_failure = True
    if (
        isinstance(genome.validation_robustness, dict)
        and genome.validation_robustness.get("passed") is False
    ):
        has_non_gate_b_failure = True
    if (
        isinstance(genome.validation_holdout, dict)
        and genome.validation_holdout.get("status") == "failed"
    ):
        has_non_gate_b_failure = True

    failed_keys: set[str] = set()
    reasons = (
        genome.validation_failures
        if isinstance(genome.validation_failures, list)
        else []
    )
    for reason in reasons:
        if not isinstance(reason, str):
            continue
        lower = reason.casefold()
        if lower.startswith("oos fold "):
            dd_match = _FOLD_DD_PATTERN.search(reason.strip())
            if dd_match:
                has_fold_dd_failure = True
                dd_val = abs(float(dd_match.group(1))) * 0.01
                worst_fold_dd = (
                    max(worst_fold_dd, dd_val) if worst_fold_dd is not None else dd_val
                )
            else:
                has_non_gate_b_failure = True
            continue
        if lower.startswith(
            ("deflated sharpe", "parameter robustness", "sealed holdout")
        ):
            if not lower.startswith("deflated sharpe unavailable"):
                has_non_gate_b_failure = True
            continue
        matched = False
        for t_key, pattern, scale in _FAILURE_METRIC_PATTERNS:
            m = pattern.match(reason.strip())
            if m:
                matched = True
                failed_keys.add(t_key)
                metric_key = _THRESHOLD_SPECS[t_key][0]
                if metric_key not in metrics:
                    metrics[metric_key] = float(m.group(1)) * scale
                # Preserve recorded threshold from failure string if not in walk_forward.
                if not (isinstance(wf, dict) and wf.get("checks")):
                    thresholds[t_key] = float(m.group(2)) * scale
                break
        if not matched:
            has_non_gate_b_failure = True

    # Also evaluate metrics against runtime thresholds directly if metrics are present.
    if metrics:
        for t_key, (metric_key, _, direction, _, _) in _THRESHOLD_SPECS.items():
            if metric_key not in metrics or t_key not in thresholds:
                continue
            val = (
                abs(metrics[metric_key])
                if t_key == "max_drawdown"
                else metrics[metric_key]
            )
            thr = thresholds[t_key]
            if (direction == "min" and val < thr) or (direction == "max" and val > thr):
                failed_keys.add(t_key)

    exact_fold_dds = [
        abs(float(f.max_drawdown))
        for f in oos_folds
        if f.max_drawdown is not None and math.isfinite(f.max_drawdown)
    ]
    if has_fold_dd_failure:
        failed_keys.add("max_drawdown")
        if exact_fold_dds:
            worst_fold_dd = max(exact_fold_dds)
        if "max_drawdown" not in metrics and worst_fold_dd is not None:
            metrics["max_drawdown"] = worst_fold_dd

    if not failed_keys:
        return None
    return _RejectedCandidate(
        genome_id=genome.id,
        pair=_normalize_pair(run.instrument),
        timeframe=run.granularity.strip().upper(),
        dsl_json=genome.dsl_json if isinstance(genome.dsl_json, dict) else {},
        run_config=run.config_json if isinstance(run.config_json, dict) else {},
        thresholds=thresholds,
        metrics=metrics,
        failed_threshold_keys=frozenset(failed_keys),
        has_non_gate_b_failure=has_non_gate_b_failure,
        has_fold_dd_failure=has_fold_dd_failure,
        worst_fold_dd=worst_fold_dd,
    )


def _propose_threshold_value(
    threshold_key: str,
    current_value: float,
    near_miss_values: Sequence[float],
) -> float | None:
    """Compute a conservative proposed threshold value from near-miss candidates."""
    if not near_miss_values:
        return None
    _, _, direction, unit, safety_bound = _THRESHOLD_SPECS[threshold_key]
    if direction == "min":
        # Sort closest to current threshold first (descending).
        ordered = sorted(near_miss_values, reverse=True)
        raw = ordered[len(ordered) // 2]
        if unit == "trades":
            proposed = float(math.floor(raw))
        else:
            proposed = round(raw, 4)
        if proposed < safety_bound or proposed >= current_value:
            return None
        return proposed
    # direction == "max" (e.g. max_drawdown): sort closest to current cap first (ascending).
    ordered = sorted(abs(v) for v in near_miss_values)
    raw = ordered[len(ordered) // 2]
    proposed = round(math.ceil(raw * 1000) / 1000, 4)
    if proposed > safety_bound or proposed <= current_value:
        return None
    return proposed


def _candidate_passes_at(
    candidate: _RejectedCandidate, threshold_key: str, proposed_value: float
) -> bool:
    """True iff relaxing only ``threshold_key`` to ``proposed_value`` makes candidate pass."""
    if candidate.has_non_gate_b_failure:
        return False
    if candidate.failed_threshold_keys != {threshold_key}:
        return False
    metric_key, _, direction, _, _ = _THRESHOLD_SPECS[threshold_key]
    if metric_key not in candidate.metrics:
        return False
    val = (
        abs(candidate.metrics[metric_key])
        if threshold_key == "max_drawdown"
        else candidate.metrics[metric_key]
    )
    if direction == "min":
        return val >= proposed_value
    if (
        threshold_key == "max_drawdown"
        and candidate.worst_fold_dd is not None
        and candidate.worst_fold_dd > proposed_value + 1e-12
    ):
        return False
    return val <= proposed_value


def _candidate_margin(
    candidate: _RejectedCandidate, threshold_key: str, current_value: float
) -> float | None:
    metric_key, _, direction, _, _ = _THRESHOLD_SPECS[threshold_key]
    if metric_key not in candidate.metrics:
        return None
    val = (
        max(abs(candidate.metrics[metric_key]), candidate.worst_fold_dd or 0.0)
        if threshold_key == "max_drawdown"
        else candidate.metrics[metric_key]
    )
    return (current_value - val) if direction == "min" else (val - current_value)


def _spread_from_config(config: dict[str, Any], pair: str) -> float | None:
    per_pair = config.get("effective_spread_pips_per_pair")
    if isinstance(per_pair, dict):
        for variant in _pair_variants(pair):
            if isinstance(per_pair.get(variant), (int, float)):
                return float(per_pair[variant])
    for key in ("effective_spread_pips", "spread_pips"):
        if isinstance(config.get(key), (int, float)):
            return float(config[key])
    return None


def _build_risks(
    *,
    threshold_key: str,
    window: AuditedWindow,
    summary: WindowReplaySummary,
    dd_cap: float,
) -> tuple[str, ...]:
    risks = [
        (
            f"Regime risk: the untouched window ({window.start.date().isoformat()} to "
            f"{window.end.date().isoformat()}) is older history and may not match "
            "current market volatility or trends."
        ),
    ]
    if summary.profitable_count < summary.candidates_replayed:
        losing = summary.candidates_replayed - summary.profitable_count
        risks.append(
            f"Loss risk: {losing} of {summary.candidates_replayed} extra "
            f"{'candidate' if summary.candidates_replayed == 1 else 'candidates'} "
            "had non-positive annualised return on the untouched window."
        )
    if summary.worst_max_drawdown > dd_cap:
        risks.append(
            f"Drawdown risk: worst drawdown on the untouched window reached "
            f"{summary.worst_max_drawdown * 100:.1f}%, above the "
            f"{dd_cap * 100:.1f}% cap."
        )
    if threshold_key == "min_trades":
        risks.append(
            "Sample-size risk: lowering the minimum trade count increases the chance "
            "of lucky backtest streaks passing validation."
        )
    elif threshold_key == "max_drawdown":
        risks.append(
            "Capital-preservation risk: raising the drawdown cap admits strategies "
            "with deeper historical losses."
        )
    risks.append(
        "Scope: this is a read-only what-if; the sealed promotion holdout was not "
        "touched, and approving this proposal opens a separate Money-path ticket."
    )
    return tuple(risks)


def evaluate_threshold_what_ifs(
    db: Session,
    *,
    start: datetime,
    end: datetime,
    owner_id: int | None,
    review_key: str,
    min_window: timedelta = _DEFAULT_MIN_WINDOW,
    min_blocked_candidates: int = _DEFAULT_MIN_BLOCKED_CANDIDATES,
    min_window_trades: int = _DEFAULT_MIN_WINDOW_TRADES,
    backtest_fn: Callable[..., dict[str, Any]] | None = None,
    check_coverage: Callable[
        [Session, str, str, datetime, datetime], tuple[bool, str | None]
    ]
    | None = None,
) -> list[ThresholdWhatIfOutcome]:
    """Evaluate blocking thresholds from the review week on untouched older windows."""
    scope = [
        EvolutionRun.created_at >= start,
        EvolutionRun.created_at < end,
        EvolutionRun.imported_from_run_id.is_(None),
    ]
    if owner_id is not None:
        scope.append(EvolutionRun.created_by == owner_id)

    rows = db.execute(
        select(StrategyGenome, EvolutionRun)
        .select_from(EvolutionRun)
        .join(Generation, Generation.run_id == EvolutionRun.id)
        .join(StrategyGenome, StrategyGenome.generation_id == Generation.id)
        .where(*scope, StrategyGenome.validator_passed.is_(False))
        .order_by(EvolutionRun.instrument, EvolutionRun.granularity, StrategyGenome.id)
    ).all()
    if not rows:
        return []

    genome_ids = [genome.id for genome, _ in rows]
    folds_by_genome: dict[str, list[ValidationFold]] = {}
    for fold in db.scalars(
        select(ValidationFold).where(
            ValidationFold.genome_id.in_(genome_ids),
            ValidationFold.is_oos.is_(True),
        )
    ):
        folds_by_genome.setdefault(fold.genome_id, []).append(fold)

    grouped: dict[tuple[str, str], list[_RejectedCandidate]] = {}
    for genome, run in rows:
        record = _extract_candidate_record(
            genome, run, folds_by_genome.get(genome.id, ())
        )
        if record is not None:
            grouped.setdefault((record.pair, record.timeframe), []).append(record)

    replay_fn = backtest_fn or backtest.run_backtest_from_db
    outcomes: list[ThresholdWhatIfOutcome] = []

    for (pair, timeframe), candidates in sorted(grouped.items()):
        # Group failures by (threshold_key, exact_threshold_value) so a split
        # across different thresholds on one check never hides a valid proposal
        # on another check, and never synthesizes a median across mixed runs.
        grouped_failures: dict[tuple[str, float], list[_RejectedCandidate]] = {}
        for cand in candidates:
            for key in cand.failed_threshold_keys:
                runtime_default = float(GATE_B_THRESHOLDS[key])
                thr_val = float(cand.thresholds.get(key, runtime_default))
                grouped_failures.setdefault((key, thr_val), []).append(cand)
        eligible_groups = [
            (key, thr_val, cands)
            for (key, thr_val), cands in grouped_failures.items()
            if len(cands) >= min_blocked_candidates
        ]
        if not eligible_groups:
            continue
        eligible_groups.sort(
            key=lambda item: (
                -len(item[2]),
                not math.isclose(
                    item[1],
                    float(GATE_B_THRESHOLDS[item[0]]),
                    rel_tol=1e-9,
                    abs_tol=1e-12,
                ),
                item[0],
                -item[1],
            )
        )
        selected: (
            tuple[
                str,
                float,
                list[_RejectedCandidate],
                float,
                list[_RejectedCandidate],
            ]
            | None
        ) = None
        for cand_key, cand_current, cand_failing in eligible_groups:
            cand_metric_key = _THRESHOLD_SPECS[cand_key][0]
            near_misses = [
                c
                for c in cand_failing
                if not c.has_non_gate_b_failure
                and (cand_key == "max_drawdown" or not c.has_fold_dd_failure)
                and c.failed_threshold_keys == {cand_key}
                and cand_metric_key in c.metrics
                and bool(c.dsl_json)
            ]
            near_miss_values = [
                max(abs(c.metrics[cand_metric_key]), c.worst_fold_dd or 0.0)
                if cand_key == "max_drawdown"
                else c.metrics[cand_metric_key]
                for c in near_misses
            ]
            cand_proposed = _propose_threshold_value(
                cand_key, cand_current, near_miss_values
            )
            if cand_proposed is None:
                continue
            cand_extra = [
                c
                for c in near_misses
                if _candidate_passes_at(c, cand_key, cand_proposed)
            ]
            if not cand_extra:
                continue
            selected = (
                cand_key,
                cand_current,
                cand_failing,
                cand_proposed,
                cand_extra,
            )
            break

        if selected is None:
            top_key, top_current, top_failing = eligible_groups[0]
            top_label = _THRESHOLD_SPECS[top_key][1]
            outcomes.append(
                ThresholdWhatIfOutcome(
                    pair=pair,
                    timeframe=timeframe,
                    threshold_key=top_key,
                    threshold_label=top_label,
                    status="skipped",
                    skip_reason=(
                        f"{len(top_failing)} candidates failed {top_label} for "
                        f"{pair.replace('_', '/')} {timeframe}, but no safe relaxation "
                        "would admit additional candidates without failing other checks."
                    ),
                    current_value=top_current,
                    failed_count=len(top_failing),
                )
            )
            continue

        (
            threshold_key,
            current_value,
            failing_candidates,
            proposed_value,
            extra_candidates,
        ) = selected
        failed_count = len(failing_candidates)
        metric_key, threshold_label, _, _, _ = _THRESHOLD_SPECS[threshold_key]

        # Audit stored run history for a provably untouched older window with
        # complete candle coverage.
        audit = audit_untouched_window(
            db,
            pair=pair,
            timeframe=timeframe,
            min_window=min_window,
            check_coverage=check_coverage,
        )
        if audit.window is None:
            outcomes.append(
                ThresholdWhatIfOutcome(
                    pair=pair,
                    timeframe=timeframe,
                    threshold_key=threshold_key,
                    threshold_label=threshold_label,
                    status="skipped",
                    skip_reason=audit.reason,
                    overlapping_runs=audit.overlapping_runs,
                    current_value=current_value,
                    proposed_value=proposed_value,
                    failed_count=failed_count,
                )
            )
            continue

        window = audit.window
        margins = [
            m
            for c in failing_candidates
            if (m := _candidate_margin(c, threshold_key, current_value)) is not None
        ]

        # Replay extra candidates read-only on the audited untouched window.
        replayed_metrics: list[dict[str, Any]] = []
        replayed_ids: list[str] = []
        replay_error: str | None = None
        for cand in extra_candidates:
            spread = _spread_from_config(cand.run_config, pair)
            account_balance = float(cand.run_config.get("account_balance", 10000.0))
            leverage = int(cand.run_config.get("leverage", 30))
            try:
                res = replay_fn(
                    instrument=pair,
                    granularity=timeframe,
                    start=window.start,
                    end=window.end,
                    strategy_name="dsl",
                    strategy_params={"spec": cand.dsl_json},
                    spread_pips=spread,
                    account_balance=account_balance,
                    leverage=leverage,
                    capture_signals=True,
                    require_complete_coverage=True,
                )
            except backtest.IncompleteCandleWindow as exc:
                replay_error = (
                    f"Incomplete candle coverage on {window.start.date().isoformat()} "
                    f"to {window.end.date().isoformat()}: {exc}"
                )
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pm_threshold_whatif: replay failed for %s on %s %s: %s",
                    cand.genome_id,
                    pair,
                    timeframe,
                    exc,
                )
                continue
            metrics_dict = res.get("metrics") if isinstance(res, dict) else None
            if isinstance(metrics_dict, dict):
                replayed_metrics.append(metrics_dict)
                replayed_ids.append(cand.genome_id)

        if replay_error is not None:
            if replayed_ids:
                record_what_if_window(
                    db,
                    pair=pair,
                    timeframe=timeframe,
                    window=window,
                    threshold_key=threshold_key,
                    review_key=review_key,
                    genome_ids=replayed_ids,
                    status="skipped_partial_replay",
                )
            outcomes.append(
                ThresholdWhatIfOutcome(
                    pair=pair,
                    timeframe=timeframe,
                    threshold_key=threshold_key,
                    threshold_label=threshold_label,
                    status="skipped",
                    skip_reason=replay_error,
                    window_start=window.start.date().isoformat(),
                    window_end=window.end.date().isoformat(),
                    current_value=current_value,
                    proposed_value=proposed_value,
                    failed_count=failed_count,
                )
            )
            continue

        if not replayed_metrics:
            outcomes.append(
                ThresholdWhatIfOutcome(
                    pair=pair,
                    timeframe=timeframe,
                    threshold_key=threshold_key,
                    threshold_label=threshold_label,
                    status="skipped",
                    skip_reason=(
                        f"None of the {len(extra_candidates)} extra candidates could be "
                        f"replayed on {window.start.date().isoformat()} to "
                        f"{window.end.date().isoformat()}."
                    ),
                    window_start=window.start.date().isoformat(),
                    window_end=window.end.date().isoformat(),
                    current_value=current_value,
                    proposed_value=proposed_value,
                    failed_count=failed_count,
                )
            )
            continue

        # Once the window has been evaluated against candidates, record it so
        # later searches and what-ifs treat it as seen.
        total_trades = sum(int(m.get("n_trades", 0) or 0) for m in replayed_metrics)
        if total_trades < min_window_trades:
            record_what_if_window(
                db,
                pair=pair,
                timeframe=timeframe,
                window=window,
                review_key=review_key,
                threshold_key=threshold_key,
                genome_ids=replayed_ids,
                status="too_few_trades",
            )
            outcomes.append(
                ThresholdWhatIfOutcome(
                    pair=pair,
                    timeframe=timeframe,
                    threshold_key=threshold_key,
                    threshold_label=threshold_label,
                    status="skipped",
                    skip_reason=(
                        f"Too few trades on the untouched window "
                        f"({window.start.date().isoformat()} to "
                        f"{window.end.date().isoformat()}): {total_trades} trades "
                        f"across {len(replayed_metrics)} extra candidates "
                        f"(need at least {min_window_trades})."
                    ),
                    window_start=window.start.date().isoformat(),
                    window_end=window.end.date().isoformat(),
                    current_value=current_value,
                    proposed_value=proposed_value,
                    failed_count=failed_count,
                    additional_passing_count=len(extra_candidates),
                )
            )
            continue

        record_what_if_window(
            db,
            pair=pair,
            timeframe=timeframe,
            window=window,
            review_key=review_key,
            threshold_key=threshold_key,
            genome_ids=replayed_ids,
            status="evaluated",
        )

        dd_cap = float(
            proposed_value
            if threshold_key == "max_drawdown"
            else GATE_B_THRESHOLDS["max_drawdown"]
        )
        sharpes = [float(m.get("sharpe", 0.0) or 0.0) for m in replayed_metrics]
        cagrs = [float(m.get("cagr", 0.0) or 0.0) for m in replayed_metrics]
        dds = [abs(float(m.get("max_drawdown", 1.0) or 0.0)) for m in replayed_metrics]
        hit_rates = [float(m.get("hit_rate", 0.0) or 0.0) for m in replayed_metrics]
        profitable_count = sum(1 for c in cagrs if c > 0)
        within_dd_cap_count = sum(1 for d in dds if d <= dd_cap)

        summary = WindowReplaySummary(
            candidates_replayed=len(replayed_metrics),
            total_trades=total_trades,
            median_sharpe=round(float(median(sharpes)), 2),
            median_cagr=round(float(median(cagrs)), 4),
            worst_max_drawdown=round(float(max(dds)), 4),
            median_hit_rate=round(float(median(hit_rates)), 4),
            profitable_count=profitable_count,
            within_dd_cap_count=within_dd_cap_count,
        )
        risks = _build_risks(
            threshold_key=threshold_key,
            window=window,
            summary=summary,
            dd_cap=dd_cap,
        )
        outcomes.append(
            ThresholdWhatIfOutcome(
                pair=pair,
                timeframe=timeframe,
                threshold_key=threshold_key,
                threshold_label=threshold_label,
                status="evaluated",
                window_start=window.start.date().isoformat(),
                window_end=window.end.date().isoformat(),
                current_value=current_value,
                proposed_value=proposed_value,
                failed_count=failed_count,
                margin_min=round(min(margins), 4) if margins else None,
                margin_median=round(float(median(margins)), 4) if margins else None,
                margin_max=round(max(margins), 4) if margins else None,
                additional_passing_count=len(extra_candidates),
                window_results=summary,
                risks=risks,
            )
        )

    return outcomes


def format_what_if_review_line(outcome: ThresholdWhatIfOutcome) -> str:
    """Render one concise plain-language line for the weekly factory review."""
    pair_label = outcome.pair.replace("_", "/")
    if outcome.status != "evaluated" or outcome.window_results is None:
        return (
            f"Threshold what-if ({pair_label} {outcome.timeframe}, "
            f"{outcome.threshold_label}): not produced — "
            f"{outcome.skip_reason or 'insufficient evidence'}"
        )
    assert outcome.current_value is not None and outcome.proposed_value is not None
    cur = _format_threshold_value(outcome.threshold_key, outcome.current_value)
    prop = _format_threshold_value(outcome.threshold_key, outcome.proposed_value)
    res = outcome.window_results
    return (
        f"Threshold what-if ({pair_label} {outcome.timeframe}, "
        f"{outcome.threshold_label} {cur} → {prop}): "
        f"{outcome.failed_count} failed, {outcome.additional_passing_count} more would pass; "
        f"on untouched window {outcome.window_start} to {outcome.window_end} "
        f"({res.total_trades} trades across {res.candidates_replayed} extra candidates): "
        f"median Sharpe {res.median_sharpe:.2f}, median annualised return "
        f"{res.median_cagr * 100:+.1f}%, worst drawdown {res.worst_max_drawdown * 100:.1f}%, "
        f"{res.profitable_count}/{res.candidates_replayed} profitable."
    )


def format_what_if_ticket_body(outcome: ThresholdWhatIfOutcome) -> str:
    """Build the approve/reject Triage ticket body for an evaluated threshold what-if."""
    assert outcome.status == "evaluated"
    assert outcome.window_results is not None
    assert outcome.current_value is not None and outcome.proposed_value is not None
    pair_label = outcome.pair.replace("_", "/")
    cur = _format_threshold_value(outcome.threshold_key, outcome.current_value)
    prop = _format_threshold_value(outcome.threshold_key, outcome.proposed_value)
    res = outcome.window_results
    margin_text = ""
    if (
        outcome.margin_min is not None
        and outcome.margin_median is not None
        and outcome.margin_max is not None
    ):
        margin_text = (
            f" (margins: {_format_margin(outcome.threshold_key, outcome.margin_min)} to "
            f"{_format_margin(outcome.threshold_key, outcome.margin_max)}, "
            f"median {_format_margin(outcome.threshold_key, outcome.margin_median)})"
        )
    risk_bullets = "\n".join(f"- {risk}" for risk in outcome.risks)
    return (
        f"## Decision\n"
        f"Approve or reject changing **{outcome.threshold_label}** for "
        f"{pair_label} {outcome.timeframe} from **{cur}** to **{prop}**.\n\n"
        f"## Evidence\n"
        f"- **Audited untouched window:** {outcome.window_start} to {outcome.window_end} "
        f"(UTC) — verified unused by all stored runs and separate from the sealed promotion holdout.\n"
        f"- **Current vs proposed:** {cur} → {prop}.\n"
        f"- **Failures and margins:** {outcome.failed_count} candidates failed "
        f"{outcome.threshold_label}{margin_text}.\n"
        f"- **Additional candidates passing:** {outcome.additional_passing_count} more "
        f"would pass at {prop}.\n"
        f"- **Untouched-window results ({res.candidates_replayed} extra candidates, "
        f"{res.total_trades} trades):** median Sharpe {res.median_sharpe:.2f}, "
        f"median annualised return {res.median_cagr * 100:+.1f}%, "
        f"median win rate {res.median_hit_rate * 100:.1f}%, "
        f"worst drawdown {res.worst_max_drawdown * 100:.1f}%, "
        f"{res.profitable_count}/{res.candidates_replayed} net profitable, "
        f"{res.within_dd_cap_count}/{res.candidates_replayed} within drawdown cap.\n\n"
        f"## Risks\n"
        f"{risk_bullets}\n\n"
        f"**Suggested priority:** Medium — evidence-backed threshold decision for "
        f"{pair_label} {outcome.timeframe}.\n\n"
        f"## Out of scope\n"
        f"No threshold, setting, or running strategy changes are made here. "
        f"The sealed promotion holdout was not touched. "
        f"If approved, implementation becomes its own Money-path ticket."
    )


__all__ = [
    "WHAT_IF_WINDOW_ACTION",
    "AuditedWindow",
    "SeenInterval",
    "ThresholdWhatIfOutcome",
    "WindowAuditResult",
    "WindowReplaySummary",
    "audit_untouched_window",
    "evaluate_threshold_what_ifs",
    "format_what_if_review_line",
    "format_what_if_ticket_body",
    "record_what_if_window",
    "recorded_what_if_windows",
    "subtract_intervals",
    "verify_window_candle_coverage",
]
