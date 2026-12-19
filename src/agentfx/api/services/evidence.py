"""Bounded paper-run reads shared by QA and future evidence endpoints."""

import asyncio
import base64
import binascii
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from heapq import nsmallest
from math import isfinite
from threading import BoundedSemaphore, Event, Lock
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import String, cast, func, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, load_only, selectinload

from agentfx.agents.fleet.pm_threshold_whatif import (
    _FAILURE_METRIC_PATTERNS,
    GATE_B_MEASUREMENTS,
)
from agentfx.api.core.config import settings
from agentfx.api.models import (
    AgentDecision,
    DecisionLog,
    EvidenceCall,
    EvolutionRun,
    Generation,
    Order,
    PaperEquitySnapshot,
    PlatformLogEvent,
    Run,
    RunEnvironment,
    RunStatus,
    StrategyGenome,
    Trade,
    ValidationAttempt,
    ValidationFold,
)
from agentfx.api.models.evolution import EvolutionRunStatus, GenomeOrigin
from agentfx.api.services.revalidation import eligible_genome_ids, fidelity_lines
from agentfx.core.dsl.grammar import StrategySpec
from agentfx.core.stop_attribution import BrokerStopKind, StopApplied, attribute_stop
from agentfx.integrations import deployment_history
from agentfx.integrations.revalidation_output import (
    REVALIDATION_BATCH_SIZE,
    REVALIDATION_HEARTBEAT,
)
from agentfx.services.log_redaction import redact
from agentfx.services.paper_runner import _count_bars_since, pip_size_for_pair
from agentfx.services.platform_warnings import LOG_RETENTION

Agent = Literal["qa", "pe", "devin", "claude-laptop"]
ExitReason = Literal[
    "stop", "target", "max_hold", "opposite_flip", "user_kill", "broker_other"
]
Outcome = Literal["ok", "not_found", "refused"]
Endpoint = Literal[
    "whoami",
    "runs",
    "run",
    "trades",
    "trade",
    "orders",
    "equity",
    "decisions",
    "logs",
    "deployments",
    "revalidation",
    "searches",
    "candidates",
    "search_summary",
]
LogLevel = Literal["INFO", "WARNING", "ERROR", "CRITICAL"]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_RANGE = timedelta(days=90)
_DEPLOY_READERS = BoundedSemaphore(2)
_BACKEND_DEPLOY_FAILURES = {
    "railway_config_failed": "Railway service configuration could not be applied.",
    "railway_guard_failed": "The deploy guard refused an older or invalid commit.",
    "railway_start_failed": "Railway did not accept the deployment upload.",
    "railway_status_unavailable": "Railway did not return deployment status.",
    "railway_timeout": "Railway did not report a terminal deploy status before the deadline.",
    "railway_failed": "Railway reported a failed build or deployment.",
    "railway_crashed": "Railway reported that the backend crashed during deployment.",
    "railway_removed": "The deployment was removed before it went live.",
    "railway_removing": "The deployment was being removed before it went live.",
    "railway_skipped": "Railway skipped the deployment.",
    "railway_needs_approval": "Railway required approval for the deployment.",
}
_CLOSE_LOG_WINDOW = timedelta(minutes=1)
_FOLD_FLOOR_FLAG_START = datetime(2026, 12, 6, tzinfo=UTC)
_REVALIDATION_LOCK = Lock()
_REVALIDATION_HEARTBEAT_SECONDS = 10
_EXIT_REASONS = (
    "stop",
    "target",
    "max_hold",
    "opposite_flip",
    "user_kill",
    "broker_other",
)


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchCounts(EvidenceItem):
    candidates_generated: int = 0
    candidates_backtested: int = 0
    candidates_sent_to_validation: int = 0
    validation_completed: int = 0
    candidates_validated: int = 0


class StrategySearch(EvidenceItem):
    id: str
    pair: str
    timeframe: str
    data_window_start: datetime | None
    data_window_end: datetime | None
    data_window_source: Literal["effective", "requested"] | None
    population_size: int | None
    max_generations: int | None
    spread_pips: float | None
    leverage: float | None
    min_cagr_pct: float | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    status: EvolutionRunStatus
    stop_reason: str | None
    counts: SearchCounts


class CandidateBacktest(EvidenceItem):
    fitness: float | None
    sharpe: float | None
    max_drawdown: float | None
    hit_rate: float | None
    n_trades: int | None
    cagr: float | None
    passes_gate_b: bool | None
    compiler_rejected: bool


class SearchCheck(EvidenceItem):
    name: Literal[
        "aggregate_oos_gate_b",
        "oos_fold_floor",
        "deflated_sharpe",
        "parameter_robustness",
        "sealed_holdout",
        "legacy_validation_failure",
    ]
    metric: str
    unit: Literal["ratio", "fraction", "trades", "variants"] | None
    comparison: Literal[">=", ">", "<="] | None
    threshold: float | None
    value: float | None
    passed: bool | None
    margin: float | None
    check_status: Literal["passed", "failed", "unavailable", "blocked", "error"]
    fold_index: int | None = None
    fold_number: int | None = None
    parameter_index: int | None = None
    direction: Literal["up", "down"] | None = None


class SearchCandidate(EvidenceItem):
    id: str
    generation: int
    strategy: StrategySpec | None
    origin: GenomeOrigin
    parent_ids: list[str]
    backtest: CandidateBacktest
    sent_to_validation: bool | None
    validator_passed: bool | None
    checks: list[SearchCheck]
    drop_reason: str | None


class SearchFailures(EvidenceItem):
    discarded_before_backtest: int = 0
    backtest_rejected: int = 0
    not_sent_to_validation: int = 0
    validation_incomplete: int = 0
    validation_rejected: int = 0
    validation_dispatch_unknown: int = 0


class SearchCheckFailures(EvidenceItem):
    name: str
    failed: int = 0
    unavailable: int = 0


class CloseCandidate(EvidenceItem):
    id: str
    search_id: str
    pair: str
    timeframe: str
    distance: float
    checks: list[SearchCheck]


class SearchSummary(EvidenceItem):
    from_at: datetime
    to_at: datetime
    searches: int
    counts: SearchCounts
    stage_failures: SearchFailures
    check_failures: list[SearchCheckFailures]
    closest_candidates: list[CloseCandidate]


T = TypeVar("T", bound=EvidenceItem)


class EvidenceAnswer(EvidenceItem, Generic[T]):
    environment: Literal["staging"] = "staging"
    agent: Agent
    as_of: datetime
    items: list[T]
    next_cursor: str | None = None
    evidence_ids: list[str]


class Coverage(EvidenceItem):
    requested_from: datetime | None
    requested_to: datetime | None
    queried_from: datetime | None
    queried_to: datetime | None
    retention_days: int
    oldest_available: datetime | None
    incomplete: bool


class WindowedEvidenceAnswer(EvidenceAnswer[T]):
    coverage: Coverage


class PlatformLog(EvidenceItem):
    id: str
    timestamp: datetime
    level: LogLevel
    component: str
    message: str


class Deployment(EvidenceItem):
    id: str
    started_at: datetime
    commit: str
    status: Literal["success", "failure"]
    reason: str | None


def _log_level(level: int) -> LogLevel:
    if level >= logging.CRITICAL:
        return "CRITICAL"
    if level >= logging.ERROR:
        return "ERROR"
    if level >= logging.WARNING:
        return "WARNING"
    return "INFO"


def _deployment_item(run: dict, result: dict) -> Deployment:
    reasons = []
    if result["outcome"] == "failure":
        if result["backend"] == "failed":
            detail = result.get("backend_detail", "")
            if detail.startswith("Migration head check failed"):
                reasons.append("Migration head check failed before deploy.")
            else:
                reasons.append(
                    _BACKEND_DEPLOY_FAILURES.get(
                        detail, "The backend deployment job failed."
                    )
                )
        if result["frontend"] == "failed":
            reasons.append("The frontend deployment job failed.")
        if result["verify"] == "failed":
            reasons.append("Staging did not pass the source and health checks.")
        if not reasons:
            reasons.append(
                "The workflow did not finish planning, deploying, or recording staging."
            )
    return Deployment(
        id=f"deploy_{run['id']}_{run['run_attempt']}",
        started_at=deployment_history.run_start_time(run),
        commit=result["sha"],
        status=result["outcome"],
        reason=" ".join(reasons) or None,
    )


class Identity(EvidenceItem):
    agent: Agent


class RunSummary(EvidenceItem):
    run_id: str
    pair: str | None
    granularity: str | None
    status: RunStatus | None
    stop_reason: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime | None
    trade_count: int
    closed_trades_count: int
    pnl: float | None


class PaperDeployment(RunSummary):
    genome_id: str | None


class DeployedStrategy(EvidenceItem):
    genome_id: str | None
    genome_created_at: datetime | None
    fitness: float | None
    validator_passed: bool | None
    validation_time: datetime | None
    stop_pips: int | None
    target_pips: int | None
    min_hold_bars: int | None
    max_hold_bars: int | None
    stop_mode: Literal["close", "wick"] | None
    opposite_signal: bool | None
    risk_pct: float | None


class FoldEvidence(EvidenceItem):
    id: str
    fold_index: int
    is_oos: bool
    fold_start: datetime
    fold_end: datetime
    sharpe: float | None
    max_drawdown: float | None
    hit_rate: float | None
    n_trades: int | None
    cagr: float | None
    passed_gate_b: bool
    flag_rule: Literal[
        "earlier_rule_not_comparable", "oos_fold_floor", "training_only", "unknown"
    ]
    recorded_at: datetime | None


class ValidationCheck(EvidenceItem):
    name: Literal[
        "aggregate_oos_gate_b",
        "oos_fold_floor",
        "deflated_sharpe",
        "parameter_robustness",
        "sealed_holdout",
    ]
    status: Literal["passed", "failed", "not_run", "not_recorded"]
    fold_index: int | None = None
    reason: str | None = None
    failures: list[str] = Field(default_factory=list)
    thresholds: dict[str, float] = Field(default_factory=dict)
    metrics: dict[str, float] = Field(default_factory=dict)


class ValidationOverride(EvidenceItem):
    passed: bool
    reason: str | None
    recorded_at: datetime | None


class ValidationRecord(EvidenceItem):
    validated_at: datetime | None
    passed: bool | None
    failures: list[str]
    checks: list[ValidationCheck]
    override: ValidationOverride | None = None


class RunDetail(RunSummary):
    name: str | None
    updated_at: datetime | None
    initial_balance: float | None
    current_balance: float | None
    strategy: DeployedStrategy
    validation: ValidationRecord
    validation_folds: list[FoldEvidence]


class TradeEvidence(EvidenceItem):
    trade_id: str
    run_id: str
    side: Literal["buy", "sell"] | None
    entry_time: datetime | None
    exit_time: datetime | None
    entry_price: float | None
    exit_price: float | None
    pnl: float | None
    exit_reason: ExitReason | None
    configured_stop_pips: int | None
    min_hold_bars: int | None
    stop_mode: Literal["close", "wick"] | None
    bars_held: int | None
    broker_stop_pips: float | None
    broker_stop_kind: BrokerStopKind | None
    exit_distance_pips: float | None
    stop_applied: StopApplied
    explanation: str
    follows_configuration: bool | None
    evidence_ids: list[str]
    log_timestamps: dict[str, datetime]


class OrderEvidence(EvidenceItem):
    order_id: str
    side: Literal["buy", "sell"] | None
    size: float | None
    status: str
    fill_price: float | None
    fill_time: datetime | None


class EquityEvidence(EvidenceItem):
    id: str
    timestamp: datetime
    balance: float | None
    unrealized_pnl: float | None


class RunnerDecision(EvidenceItem):
    id: str
    timestamp: datetime
    action: str
    trade_id: str | None
    signed_units: float | None
    fill_price: float | None
    broker_stop_pips: float | None
    broker_stop_kind: BrokerStopKind | None
    stop_loss_price: float | None
    take_profit_price: float | None
    exit_reason: ExitReason | None
    exit_price: float | None
    hold_end_market_close: bool


class AgentDecisionEvidence(EvidenceItem):
    id: str
    timestamp: datetime
    agent_role: str
    action: str
    classifications: list[str]
    finding_ids: list[str]


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _number(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if isfinite(value) else None
    except OverflowError:
        return None


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def run_granularity(run: Run) -> str | None:
    parameters = _mapping(getattr(run, "parameters", None))
    value = parameters.get("granularity") or parameters.get("timeframe")
    return value if isinstance(value, str) else None


def _strategy_spec(run: Run) -> StrategySpec | None:
    payload = _mapping(run.parameters).get("dsl_json")
    try:
        return StrategySpec.from_stored_genome(payload)
    except ValidationError:
        return None


def _summary(run: Run, total: int, closed: int) -> RunSummary:
    return RunSummary(
        run_id=run.id,
        pair=run.pair,
        granularity=run_granularity(run),
        status=run.status,
        stop_reason=run.stop_reason,
        started_at=_utc(run.started_at),
        completed_at=_utc(run.completed_at),
        created_at=_utc(run.created_at),
        trade_count=total,
        closed_trades_count=closed,
        pnl=_number(run.pnl),
    )


def _counts():
    return (
        select(func.count(Trade.id))
        .where(Trade.run_id == Run.id)
        .correlate(Run)
        .scalar_subquery(),
        select(func.count(Trade.id))
        .where(Trade.run_id == Run.id, Trade.exit_timestamp.is_not(None))
        .correlate(Run)
        .scalar_subquery(),
    )


def _runs():
    return select(Run, *_counts()).where(Run.environment == RunEnvironment.PAPER)


def active_paper_deployments(db: Session) -> list[PaperDeployment]:
    """Currently deployed runs, including paused or restarting deployments."""
    active = (
        _runs()
        .where(
            Run.status.not_in(
                (
                    RunStatus.COMPLETED,
                    RunStatus.HALTED_MANUAL,
                    RunStatus.AWAITING_APPROVAL,
                )
            )
        )
        .order_by(Run.created_at.desc(), Run.id)
    )
    return [
        PaperDeployment(
            **_summary(run, total, closed).model_dump(),
            genome_id=run.strategy_genome_id,
        )
        for run, total, closed in db.execute(active)
    ]


def _paper_run(db: Session, run_id: str) -> Run | None:
    return db.scalar(
        select(Run).where(Run.id == run_id, Run.environment == RunEnvironment.PAPER)
    )


class InvalidEvidenceQuery(ValueError):
    """The filters do not describe a bounded approved question."""


class SearchNotFound(LookupError):
    """The requested native search does not exist."""


def _encode_cursor(scope: str, when: datetime, row_id: str) -> str:
    return base64.urlsafe_b64encode(
        json.dumps([scope, _utc(when).isoformat(), row_id]).encode()
    ).decode()


def _decode_cursor(cursor: str | None, scope: str) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    try:
        if len(cursor) > 2048:
            raise ValueError
        saved_scope, when, row_id = json.loads(
            base64.b64decode(cursor, altchars=b"-_", validate=True)
        )
        if saved_scope != scope or not isinstance(row_id, str) or not row_id:
            raise ValueError
        return _utc(datetime.fromisoformat(when)), row_id
    except (ValueError, TypeError, binascii.Error):
        raise InvalidEvidenceQuery("Invalid evidence cursor.") from None


def _page(db, query, when, row_id, *, limit, position, scope):
    if position:
        last_time, last_id = position
        query = query.where(
            (when < last_time) | ((when == last_time) & (row_id < last_id))
        )
    rows = db.execute(
        query.add_columns(when, row_id)
        .order_by(when.desc(), row_id.desc())
        .limit(limit + 1)
    ).all()
    cursor = _encode_cursor(scope, *rows[limit - 1][-2:]) if len(rows) > limit else None
    return [row[:-2] for row in rows[:limit]], cursor


def _window(date_from: datetime | None, date_to: datetime | None):
    start, end = _utc(date_from), _utc(date_to)
    try:
        if start is not None and end is None:
            end = start + _MAX_RANGE
        elif end is not None and start is None:
            start = end - _MAX_RANGE
        if (
            start is not None
            and end is not None
            and not timedelta(0) <= end - start <= _MAX_RANGE
        ):
            raise InvalidEvidenceQuery(
                "Date ranges must be ordered and at most 90 days."
            )
    except OverflowError:
        raise InvalidEvidenceQuery("Date range is out of bounds.") from None
    return start, end


def _within(query, column, start, end):
    if start is not None:
        query = query.where(column >= start)
    if end is not None:
        query = query.where(column <= end)
    return query


def _time_bounds(
    date_from: datetime | None,
    date_to: datetime | None,
    now: datetime,
    retention: timedelta,
) -> tuple[datetime, datetime]:
    start, end = _utc(date_from), _utc(date_to)
    if start is not None and end is not None:
        _window(start, end)
    return max(start or now - retention, now - retention), min(end or now, now)


@contextmanager
def _read_session(engine: Engine, *, replay: bool = False) -> Iterator[Session]:
    if engine.dialect.name == "postgresql":
        with Session(engine) as db, db.begin():
            if replay:
                db.execute(
                    text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
                )
                db.execute(text("SET LOCAL statement_timeout = '60s'"))
            else:
                db.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                db.execute(text("SET LOCAL statement_timeout = '3s'"))
            yield db
    elif engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            original = connection.exec_driver_sql("PRAGMA query_only").scalar_one()
            connection.exec_driver_sql("PRAGMA query_only = ON")
            connection.commit()
            try:
                with Session(connection) as db:
                    yield db
            finally:
                connection.exec_driver_sql(f"PRAGMA query_only = {int(original)}")
                connection.commit()
    else:
        raise RuntimeError("Evidence reads require a supported read-only transaction.")


def _audit(
    engine: Engine,
    *,
    agent: Agent | Literal["unknown"],
    endpoint: Endpoint,
    filters: dict,
    run_id: str | None,
    count: int,
    evidence_ids: list[str],
    result: Outcome,
    outcome: dict | None = None,
) -> None:
    question = {"endpoint": endpoint, "filters": filters}
    if outcome is not None:
        question["outcome"] = outcome
    with Session(engine) as db, db.begin():
        db.add(
            EvidenceCall(
                agent=agent,
                question=question,
                run_id=run_id,
                item_count=count,
                evidence_ids=evidence_ids[:10],
                result=result,
            )
        )


def record_refusal(
    engine: Engine, endpoint: Endpoint, *, agent: Agent | Literal["unknown"] = "unknown"
) -> None:
    """Record a refused request without retaining unvalidated caller data."""
    _audit(
        engine,
        agent=agent,
        endpoint=endpoint,
        filters={},
        run_id=None,
        count=0,
        evidence_ids=[],
        result="refused",
    )


def _broker_stop(outputs: dict) -> tuple[float | None, BrokerStopKind | None]:
    catastrophic = _number(outputs.get("catastrophic_sl_pips"))
    if catastrophic is not None and catastrophic > 0:
        return catastrophic, "catastrophic"
    failsafe = _number(outputs.get("broker_failsafe_sl_pips"))
    if failsafe is not None and failsafe > 0:
        return failsafe, "failsafe"
    return None, None


def _runner_logs(run_id: str):
    return select(DecisionLog).where(
        DecisionLog.agent_type == "PAPER_RUNNER",
        DecisionLog.outputs_json["paper_run_id"].as_string() == run_id,
    )


def _hold_close_reason(outputs: dict) -> ExitReason | None:
    reason = outputs.get("close_reason")
    if not isinstance(reason, str):
        return None
    match = re.fullmatch(
        r"min_hold ended with price \d+\.\d+ already past (stop|target) level \d+\.\d+",
        reason,
    )
    return match[1] if match else None


def _walk_close_reason(outputs: dict) -> ExitReason | None:
    reason = outputs.get("close_reason")
    if not isinstance(reason, str):
        return None
    walk_exit = re.fullmatch(
        r"walk-driven exit at bar ([^ ]+): (stop|target|max_hold|opposite_flip)",
        reason,
    )
    flip = re.fullmatch(r"walk-driven opposite_flip at bar ([^ ]+)", reason)
    match = walk_exit or flip
    if match is None:
        return None
    try:
        datetime.fromisoformat(match[1])
    except ValueError:
        return None
    return walk_exit[2] if walk_exit else "opposite_flip"


def _strategy_close_log(
    db: Session, trade: Trade, exit_time: datetime
) -> DecisionLog | None:
    # The market-close event has no trade ID; only use a unique single-trade
    # close in the runner's synchronous exit window, never a nearest-log guess.
    end = exit_time + _CLOSE_LOG_WINDOW
    start = exit_time - _CLOSE_LOG_WINDOW
    exits = db.scalars(
        select(Trade.id)
        .where(Trade.run_id == trade.run_id, Trade.exit_timestamp.between(start, end))
        .limit(2)
    ).all()
    if exits != [trade.id]:
        return None
    matches = db.scalars(
        _runner_logs(trade.run_id)
        .where(
            DecisionLog.action == "USER_POSITION_CLOSED",
            DecisionLog.created_at.between(start, end),
            cast(DecisionLog.outputs_json["closed_trade_count"].as_string(), String)
            == "1",
        )
        .limit(2)
    ).all()
    if len(matches) == 1:
        return matches[0]
    return None


def _trade_items(db: Session, run: Run, trades: list[Trade]) -> list[TradeEvidence]:
    spec = _strategy_spec(run)
    exit_rules = spec.exit if spec else None
    granularity = run_granularity(run)
    broker_ids = {t.broker_trade_id for t in trades if t.broker_trade_id}
    entry_logs = {}
    replacement_logs: dict[str, list[DecisionLog]] = {}
    if broker_ids:
        broker_key = cast(
            DecisionLog.outputs_json["broker_trade_id"].as_string(), String
        )
        logs = db.scalars(
            _runner_logs(run.id)
            .where(
                DecisionLog.action.in_(
                    ("USER_ORDER_PLACED", "USER_EXIT_ORDERS_PLACED")
                ),
                broker_key.in_(broker_ids),
            )
            .order_by(DecisionLog.created_at.desc(), DecisionLog.id.desc())
        )
        for log in logs:
            broker_trade_id = str(log.outputs_json["broker_trade_id"])
            if log.action == "USER_ORDER_PLACED":
                entry_logs.setdefault(broker_trade_id, log)
            elif log.outputs_json.get("stop_loss_order_id"):
                replacement_logs.setdefault(broker_trade_id, []).append(log)

    items = []
    for trade in trades:
        entry_time, exit_time = _utc(trade.entry_timestamp), _utc(trade.exit_timestamp)
        bars_held = (
            _count_bars_since(
                db=db,
                instrument=run.pair,
                granularity=granularity,
                entry_ts=entry_time,
                now_utc=exit_time,
            )
            if granularity
            and run.pair
            and entry_time
            and exit_time
            and entry_time <= exit_time
            else None
        )
        side = trade.side if trade.side in ("buy", "sell") else None
        entry_price, exit_price = _number(trade.entry_price), _number(trade.exit_price)
        distance = (
            round(
                (entry_price - exit_price)
                * (1 if side == "buy" else -1)
                / pip_size_for_pair(run.pair),
                6,
            )
            if side and run.pair and entry_price is not None and exit_price is not None
            else None
        )
        entry_log = entry_logs.get(trade.broker_trade_id)
        broker_pips, broker_kind = (
            _broker_stop(_mapping(entry_log.outputs_json))
            if entry_log
            else (None, None)
        )
        close_log = (
            _strategy_close_log(db, trade, exit_time)
            if exit_time
            and exit_rules
            and trade.exit_reason in ("stop", "target", "max_hold", "opposite_flip")
            else None
        )
        outputs = _mapping(close_log.outputs_json) if close_log else {}
        hold_end = bool(outputs and _hold_close_reason(outputs) == trade.exit_reason)
        walk_exit = bool(outputs and _walk_close_reason(outputs) == trade.exit_reason)
        replacement = None
        if (
            not hold_end
            and exit_rules
            and exit_rules.eval_mode == "wick"
            and trade.exit_reason == "stop"
            and entry_time
            and exit_time
        ):
            replacement = next(
                (
                    log
                    for log in replacement_logs.get(trade.broker_trade_id, ())
                    if _replacement_matches_exit(log, entry_time, exit_time)
                ),
                None,
            )
        logs = [
            log
            for log in (
                entry_log,
                close_log if hold_end or walk_exit else None,
                replacement,
            )
            if log is not None
        ]
        facts = dict(
            configured_stop_pips=exit_rules.stop_pips if exit_rules else None,
            min_hold_bars=exit_rules.min_hold_bars if exit_rules else None,
            stop_mode=exit_rules.eval_mode if exit_rules else None,
            bars_held=bars_held,
            broker_stop_pips=broker_pips,
            broker_stop_kind=broker_kind,
            exit_distance_pips=distance,
        )
        attribution = attribute_stop(
            exit_reason=trade.exit_reason,
            is_closed=exit_time is not None,
            hold_end_market_close=hold_end,
            strategy_stop_replaced=replacement is not None,
            walk_exit=walk_exit,
            target_pips=exit_rules.target_pips if exit_rules else None,
            max_hold_bars=exit_rules.max_hold_bars if exit_rules else None,
            opposite_signal=exit_rules.opposite_signal if exit_rules else None,
            **facts,
        )
        items.append(
            TradeEvidence(
                trade_id=trade.id,
                run_id=run.id,
                side=side,
                entry_time=entry_time,
                exit_time=exit_time,
                entry_price=entry_price,
                exit_price=exit_price,
                pnl=_number(trade.pnl),
                exit_reason=trade.exit_reason
                if trade.exit_reason in _EXIT_REASONS
                else None,
                stop_applied=attribution.stop_applied,
                explanation=attribution.explanation,
                follows_configuration=attribution.follows_configuration,
                evidence_ids=[trade.id, *(log.id for log in logs)],
                log_timestamps={
                    log.id: _utc(log.created_at) for log in logs if log.created_at
                },
                **facts,
            )
        )
    return items


def _replacement_matches_exit(
    log: DecisionLog, entry: datetime, exit: datetime
) -> bool:
    placed = _utc(log.created_at)
    if placed is None or placed < entry:
        return False
    if placed <= exit:
        return True
    # An immediate broker fill can predate the runner's placement log.
    return (
        log.outputs_json.get("filled_immediately") is True
        and placed - exit <= _CLOSE_LOG_WINDOW
    )


def _messages(value: object) -> list[str]:
    return [message for message in _list(value) if isinstance(message, str)]


def _measurements(value: object, keys: tuple[str, ...]) -> dict[str, float]:
    data = _mapping(value)
    return {
        key: number for key in keys if (number := _number(data.get(key))) is not None
    }


_GATE_B_FIELDS = tuple(GATE_B_MEASUREMENTS)
_OOS_METRICS = ("sharpe", "max_drawdown", "hit_rate", "n_trades", "cagr")


def _recorded_walk_forward(genome: StrategyGenome):
    for item in _list(_mapping(genome.validation_walk_forward).get("checks")):
        check = _mapping(item)
        if (
            check.get("name")
            in (
                "aggregate_oos_gate_b",
                "oos_fold_floor",
            )
            and type(check.get("passed")) is bool
        ):
            yield check


def _validation_record(
    db: Session,
    genome: StrategyGenome | None,
    folds: list[ValidationFold],
    *,
    native_run: str | None,
) -> ValidationRecord:
    validated_at = max(
        (_utc(f.created_at) for f in folds if f.created_at), default=None
    )
    if genome is None:
        return ValidationRecord(
            validated_at=validated_at, passed=None, failures=[], checks=[]
        )

    record = _mapping(genome.validation_walk_forward)
    if isinstance(record.get("validated_at"), str):
        try:
            validated_at = _utc(datetime.fromisoformat(record["validated_at"]))
        except ValueError:
            pass

    persisted_passed = record.get("passed")
    passed = (
        persisted_passed if type(persisted_passed) is bool else genome.validator_passed
    )
    override = None
    if native_run is not None:
        overrides = select(DecisionLog).where(
            DecisionLog.run_id == native_run,
            DecisionLog.generation_id == genome.generation_id,
            DecisionLog.agent_type == "USER",
            DecisionLog.action == "USER_VALIDATOR_OVERRIDE",
            DecisionLog.outputs_json["genome_id"].as_string() == genome.id,
        )
        if validated_at is not None:
            overrides = overrides.where(DecisionLog.created_at >= validated_at)
        order = (DecisionLog.created_at, DecisionLog.id)
        latest = db.scalar(
            overrides.order_by(*(column.desc() for column in order)).limit(1)
        )
        if latest is not None:
            outputs = _mapping(latest.outputs_json)
            effective = outputs.get("new_value")
            if type(effective) is bool and effective == genome.validator_passed:
                if type(persisted_passed) is not bool:
                    first = db.scalar(overrides.order_by(*order).limit(1))
                    previous = _mapping(first.outputs_json).get("previous_value")
                    passed = previous if type(previous) is bool else None
                reason = outputs.get("reason")
                override = ValidationOverride(
                    passed=effective,
                    reason=reason if isinstance(reason, str) else None,
                    recorded_at=_utc(latest.created_at),
                )
    if passed is None and not record:
        return ValidationRecord(
            validated_at=validated_at,
            passed=None,
            failures=[],
            checks=[],
            override=override,
        )
    checks = []
    for check in _recorded_walk_forward(genome):
        name, result = check["name"], check["passed"]
        index = check.get("fold_index")
        checks.append(
            ValidationCheck(
                name=name,
                status="passed" if result else "failed",
                fold_index=index if type(index) is int else None,
                failures=_messages(check.get("failures")),
                thresholds=_measurements(
                    check.get("thresholds"), (*_GATE_B_FIELDS, "cagr_strictly_above")
                ),
                metrics=_measurements(check.get("metrics"), _OOS_METRICS),
            )
        )
    has_walk_forward = bool(checks)
    if not has_walk_forward:
        for name in ("aggregate_oos_gate_b", "oos_fold_floor"):
            checks.append(ValidationCheck(name=name, status="not_recorded"))

    for name, persisted in (
        ("deflated_sharpe", genome.validation_dsr),
        ("parameter_robustness", genome.validation_robustness),
        ("sealed_holdout", genome.validation_holdout),
    ):
        data = _mapping(persisted)
        result = (
            data.get("passed")
            if name == "deflated_sharpe"
            else (
                data["status"] == "passed"
                if data.get("status")
                in ("passed", "failed", "error", "blocked", "unavailable")
                else None
            )
        )
        if type(result) is not bool:
            checks.append(
                ValidationCheck(
                    name=name,
                    status="not_run"
                    if has_walk_forward and not data
                    else "not_recorded",
                )
            )
            continue
        reason = data.get("reason")
        thresholds, metrics = {}, {}
        if name == "deflated_sharpe":
            thresholds = _measurements(data, ("threshold", "sharpe_bar"))
            metrics = _measurements(data, ("trial_count", "probability", "raw_sharpe"))
        elif name == "parameter_robustness":
            thresholds = _measurements(
                data, ("perturbation", "min_retention", "max_drawdown_cap")
            )
        else:
            thresholds = _measurements(
                data.get("thresholds"), _GATE_B_FIELDS
            ) or _measurements(data, ("min_trades",))
            metrics = _measurements(data.get("metrics"), _OOS_METRICS)
        checks.append(
            ValidationCheck(
                name=name,
                status="passed" if result else "failed",
                reason=reason if isinstance(reason, str) else None,
                failures=_messages(data.get("failures")),
                thresholds=thresholds,
                metrics=metrics,
            )
        )
    return ValidationRecord(
        validated_at=validated_at,
        passed=passed,
        failures=_messages(genome.validation_failures)
        if native_run is not None
        else [],
        checks=checks,
        override=override,
    )


def _compare_search_metric(
    name, metric, unit, comparison, threshold, value, status, **context
) -> SearchCheck:
    threshold, value = _number(threshold), _number(value)
    margin = passed = None
    if threshold is not None and value is not None:
        difference = threshold - value if comparison == "<=" else value - threshold
        margin = _number(difference)
        passed = difference > 0 if comparison == ">" else difference >= 0
    return SearchCheck(
        name=name,
        metric=metric,
        unit=unit,
        comparison=comparison,
        threshold=threshold,
        value=value,
        passed=passed,
        margin=margin,
        check_status=status,
        **context,
    )


def _drawdown(value: object) -> float | None:
    number = _number(value)
    return abs(number) if number is not None else None


def _search_gate_checks(name, thresholds, metrics, status):
    for key, (metric, _, direction, unit) in GATE_B_MEASUREMENTS.items():
        value = metrics.get(metric)
        yield _compare_search_metric(
            name,
            metric,
            "fraction" if unit == "pct" else unit,
            "<=" if direction == "max" else ">=",
            thresholds.get(key),
            _drawdown(value) if direction == "max" else value,
            status,
        )


def _robustness_checks(robustness: dict):
    name = "parameter_robustness"
    status = robustness.get("status")
    if status not in ("passed", "failed", "error"):
        return
    retention = _number(robustness.get("min_retention"))
    baseline = _mapping(robustness.get("baseline"))
    cap = robustness.get("max_drawdown_cap")
    base_sharpe, base_cagr = (
        _number(baseline.get("sharpe")),
        _number(baseline.get("cagr")),
    )
    variants = 0
    for index, entry in enumerate(_list(robustness.get("parameters"))):
        for item in _list(_mapping(entry).get("variants")):
            variant = _mapping(item)
            verdict = variant.get("status")
            if verdict not in ("passed", "failed", "error"):
                continue
            variants += 1
            direction = variant.get("direction")
            context = {
                "parameter_index": index,
                "direction": direction if direction in ("up", "down") else None,
            }
            metrics = _mapping(variant.get("metrics"))
            yield _compare_search_metric(
                name,
                "cagr",
                "fraction",
                ">",
                0,
                metrics.get("cagr"),
                verdict,
                **context,
            )
            yield _compare_search_metric(
                name,
                "worst_fold_drawdown",
                "fraction",
                "<=",
                cap,
                _drawdown(metrics.get("worst_fold_drawdown")),
                verdict,
                **context,
            )
            for metric, unit, base in (
                ("sharpe", "ratio", base_sharpe),
                ("cagr", "fraction", base_cagr),
            ):
                threshold = (
                    base * retention
                    if base is not None and retention is not None
                    else None
                )
                yield _compare_search_metric(
                    name,
                    metric,
                    unit,
                    ">=",
                    threshold,
                    metrics.get(metric),
                    verdict,
                    **context,
                )
    if not variants:
        yield _compare_search_metric(
            name,
            "failed_variants",
            "variants",
            "<=",
            0,
            0 if status == "passed" else None,
            status,
        )


_LEGACY_FOLD_FAILURE = re.compile(r"^OOS fold ([0-9]{1,9})/[0-9]{1,9}:\s*", re.I)
_LEGACY_FOLD_CAGR = re.compile(r"^CAGR ([+-]?\d+(?:\.\d+)?)% is not profitable$", re.I)


def _legacy_search_checks(
    failures: object, structured_names: set[str]
) -> Iterator[SearchCheck]:
    for reason in _messages(failures):
        reason = reason.strip()
        if not reason:
            continue
        fold = _LEGACY_FOLD_FAILURE.match(reason)
        name = "oos_fold_floor" if fold else "aggregate_oos_gate_b"
        fold_number = int(fold[1]) if fold else None
        if fold:
            reason = reason[fold.end() :]
            cagr = _LEGACY_FOLD_CAGR.match(reason)
            if cagr:
                yield _compare_search_metric(
                    name,
                    "cagr",
                    "fraction",
                    ">",
                    0,
                    float(cagr[1]) * 0.01,
                    "failed",
                    fold_number=fold_number,
                ).model_copy(update={"passed": False})
                continue
        for key, pattern, scale in _FAILURE_METRIC_PATTERNS:
            match = pattern.match(reason)
            if match:
                metric, _, direction, unit = GATE_B_MEASUREMENTS[key]
                value = float(match[1]) * scale
                yield _compare_search_metric(
                    name,
                    metric,
                    "fraction" if unit == "pct" else unit,
                    "<=" if direction == "max" else ">=",
                    float(match[2]) * scale,
                    abs(value) if direction == "max" else value,
                    "failed",
                    fold_number=fold_number,
                ).model_copy(update={"passed": False})
                break
        else:
            if not fold:
                name = "legacy_validation_failure"
                for prefix, check in (
                    ("deflated sharpe", "deflated_sharpe"),
                    ("parameter robustness", "parameter_robustness"),
                    ("sealed holdout", "sealed_holdout"),
                ):
                    if reason.casefold().startswith(prefix):
                        name = check
                        break
            if name not in structured_names:
                yield SearchCheck(
                    name=name,
                    metric="unparsed",
                    unit=None,
                    comparison=None,
                    threshold=None,
                    value=None,
                    passed=None,
                    margin=None,
                    check_status="failed",
                    fold_number=fold_number,
                )


def _search_checks(genome: StrategyGenome) -> Iterator[SearchCheck]:
    folds = {fold.fold_index: fold for fold in genome.validation_folds if fold.is_oos}
    walk_forward = list(_recorded_walk_forward(genome))
    for check in walk_forward:
        name = check["name"]
        status = "passed" if check["passed"] else "failed"
        thresholds = _mapping(check.get("thresholds"))
        metrics = _mapping(check.get("metrics"))
        if name == "aggregate_oos_gate_b":
            yield from _search_gate_checks(name, thresholds, metrics, status)
            continue
        index = check.get("fold_index")
        index = index if type(index) is int else None
        fold = folds.get(index) if index is not None else None
        yield _compare_search_metric(
            name,
            "cagr",
            "fraction",
            ">",
            thresholds.get("cagr_strictly_above"),
            metrics.get("cagr", fold.cagr if fold else None),
            status,
            fold_index=index,
        )
        yield _compare_search_metric(
            name,
            "max_drawdown",
            "fraction",
            "<=",
            thresholds.get("max_drawdown"),
            _drawdown(metrics.get("max_drawdown", fold.max_drawdown if fold else None)),
            status,
            fold_index=index,
        )

    dsr = _mapping(genome.validation_dsr)
    structured_names = set()
    if type(dsr.get("passed")) is bool:
        structured_names.add("deflated_sharpe")
        probability = _number(dsr.get("probability"))
        status = (
            "unavailable"
            if probability is None
            else "passed"
            if dsr["passed"]
            else "failed"
        )
        yield _compare_search_metric(
            "deflated_sharpe",
            "probability",
            "fraction",
            ">=",
            dsr.get("threshold"),
            probability,
            status,
        )
    robustness = _mapping(genome.validation_robustness)
    if robustness.get("status") in ("passed", "failed", "error"):
        structured_names.add("parameter_robustness")
    yield from _robustness_checks(robustness)

    holdout = _mapping(genome.validation_holdout)
    status = holdout.get("status")
    if status in ("passed", "failed", "blocked", "error", "unavailable"):
        structured_names.add("sealed_holdout")
        thresholds = _mapping(holdout.get("thresholds")) or {
            "min_trades": holdout.get("min_trades")
        }
        yield from _search_gate_checks(
            "sealed_holdout", thresholds, _mapping(holdout.get("metrics")), status
        )
    if not walk_forward:
        yield from _legacy_search_checks(genome.validation_failures, structured_names)


def _fold_evidence(fold: ValidationFold) -> FoldEvidence:
    recorded_at = _utc(fold.created_at)
    if recorded_at is None:
        flag_rule = "unknown"
    elif recorded_at < _FOLD_FLOOR_FLAG_START:
        flag_rule = "earlier_rule_not_comparable"
    else:
        flag_rule = "oos_fold_floor" if fold.is_oos else "training_only"
    return FoldEvidence(
        id=fold.id,
        fold_index=fold.fold_index,
        fold_start=_utc(fold.fold_start),
        fold_end=_utc(fold.fold_end),
        is_oos=fold.is_oos,
        sharpe=_number(fold.sharpe),
        max_drawdown=_number(fold.max_drawdown),
        hit_rate=_number(fold.hit_rate),
        n_trades=fold.n_trades,
        cagr=_number(fold.cagr),
        passed_gate_b=fold.passed_gate_b,
        flag_rule=flag_rule,
        recorded_at=recorded_at,
    )


def _run_detail(db: Session, run: Run, total: int, closed: int) -> RunDetail:
    spec = _strategy_spec(run)
    name = _mapping(run.parameters).get("name")
    genome_id = run.strategy_genome_id
    genome = (
        db.get(
            StrategyGenome,
            genome_id,
            options=[
                load_only(
                    StrategyGenome.created_at,
                    StrategyGenome.generation_id,
                    StrategyGenome.fitness,
                    StrategyGenome.validator_passed,
                    StrategyGenome.validation_failures,
                    StrategyGenome.validation_walk_forward,
                    StrategyGenome.validation_dsr,
                    StrategyGenome.validation_robustness,
                    StrategyGenome.validation_holdout,
                )
            ],
        )
        if genome_id
        else None
    )
    folds = (
        db.scalars(
            select(ValidationFold)
            .where(ValidationFold.genome_id == genome_id)
            .order_by(ValidationFold.fold_index)
        ).all()
        if genome_id
        else []
    )
    native_run = (
        db.scalar(
            select(EvolutionRun.id)
            .join(Generation, Generation.run_id == EvolutionRun.id)
            .where(
                Generation.id == genome.generation_id,
                EvolutionRun.imported_from_email.is_(None),
                EvolutionRun.imported_from_run_id.is_(None),
            )
        )
        if genome
        else None
    )
    validation = _validation_record(db, genome, folds, native_run=native_run)
    strategy = DeployedStrategy(
        genome_id=genome_id,
        genome_created_at=_utc(genome.created_at) if genome else None,
        fitness=_number(genome.fitness) if genome else None,
        validator_passed=genome.validator_passed if genome else None,
        validation_time=validation.validated_at,
        stop_pips=spec.exit.stop_pips if spec else None,
        target_pips=spec.exit.target_pips if spec else None,
        min_hold_bars=spec.exit.min_hold_bars if spec else None,
        max_hold_bars=spec.exit.max_hold_bars if spec else None,
        stop_mode=spec.exit.eval_mode if spec else None,
        opposite_signal=spec.exit.opposite_signal if spec else None,
        risk_pct=spec.size.risk_pct if spec else None,
    )
    return RunDetail(
        **_summary(run, total, closed).model_dump(),
        name=name if isinstance(name, str) else None,
        updated_at=_utc(run.updated_at),
        initial_balance=_number(run.initial_balance),
        current_balance=_number(run.current_balance),
        strategy=strategy,
        validation=validation,
        validation_folds=[_fold_evidence(fold) for fold in folds],
    )


def _runner_item(log: DecisionLog) -> RunnerDecision:
    outputs = _mapping(log.outputs_json)
    broker_pips, broker_kind = _broker_stop(outputs)
    exit_reason = outputs.get("exit_reason")
    hold_reason = None
    if log.action == "USER_POSITION_CLOSED":
        hold_reason = _hold_close_reason(outputs)
        if exit_reason not in _EXIT_REASONS:
            exit_reason = hold_reason or _walk_close_reason(outputs)
    trade_id = outputs.get("trade_id")
    return RunnerDecision(
        id=log.id,
        timestamp=_utc(log.created_at),
        action=log.action,
        trade_id=trade_id
        if isinstance(trade_id, str) and trade_id.startswith("tr_")
        else None,
        signed_units=_number(outputs.get("signed_units")),
        fill_price=_number(outputs.get("fill_price")),
        broker_stop_pips=broker_pips,
        broker_stop_kind=broker_kind,
        stop_loss_price=_number(outputs.get("stop_loss_price")),
        take_profit_price=_number(outputs.get("take_profit_price")),
        exit_reason=exit_reason if exit_reason in _EXIT_REASONS else None,
        exit_price=_number(outputs.get("exit_price")),
        hold_end_market_close=hold_reason is not None,
    )


def _agent_item(log: AgentDecision) -> AgentDecisionEvidence:
    outputs = _mapping(log.outputs_json)
    categories = (
        "cost_model",
        "execution_timing",
        "indicator_handling",
        "regime_shift",
        "validator_weakness",
        "novel_finding",
        "no_divergence",
    )
    classifications = [
        category
        for item in _list(_mapping(outputs.get("report")).get("classifications"))
        if (category := _mapping(item).get("category")) in categories
    ]
    identifiers = [
        identifier
        for item in _list(outputs.get("findings"))
        if isinstance(identifier := _mapping(item).get("identifier"), str)
        and re.fullmatch(r"AFX-\d+", identifier)
    ]
    return AgentDecisionEvidence(
        id=log.id,
        timestamp=_utc(log.created_at),
        agent_role=log.agent_role,
        action=log.action,
        classifications=classifications,
        finding_ids=identifiers,
    )


def _ids(item: EvidenceItem) -> list[str]:
    if isinstance(item, TradeEvidence):
        return item.evidence_ids
    if isinstance(item, RunDetail):
        return [
            item.run_id,
            *([item.strategy.genome_id] if item.strategy.genome_id else []),
            *(fold.id for fold in item.validation_folds),
        ]
    if isinstance(item, RunSummary):
        return [item.run_id]
    if isinstance(item, OrderEvidence):
        return [item.order_id]
    if isinstance(item, SearchSummary):
        return list(
            dict.fromkeys(
                id_
                for candidate in item.closest_candidates
                for id_ in (candidate.search_id, candidate.id)
            )
        )
    if isinstance(item, Identity):
        return []
    return [item.id]


def _search_window(date_from, date_to):
    if date_from is None and date_to is None:
        date_to = datetime.now(UTC)
    return _window(date_from, date_to)


def _native_searches():
    return select(EvolutionRun).where(EvolutionRun.imported_from_run_id.is_(None))


def _search_date(data: dict, key: str) -> datetime | None:
    value = data.get(key)
    if isinstance(value, str):
        try:
            return _utc(datetime.fromisoformat(value))
        except (ValueError, OverflowError):
            pass
    return None


def _int(value: object) -> int | None:
    return value if type(value) is int else None


def _search_item(run: EvolutionRun, counts: SearchCounts) -> StrategySearch:
    config = _mapping(run.config_json)
    start = _search_date(config, "effective_data_window_start")
    end = _search_date(config, "effective_data_window_end")
    source = "effective"
    if start is None or end is None:
        start = _search_date(config, "data_window_start")
        end = _search_date(config, "data_window_end")
        source = "requested"
    spread = _number(config.get("effective_spread_pips"))
    return StrategySearch(
        id=run.id,
        pair=run.instrument,
        timeframe=run.granularity,
        data_window_start=start,
        data_window_end=end,
        data_window_source=source if start or end else None,
        population_size=_int(config.get("population_size")),
        max_generations=_int(_mapping(run.stop_conditions_json).get("max_generations")),
        spread_pips=spread
        if spread is not None
        else _number(config.get("spread_pips")),
        leverage=_number(config.get("leverage")),
        min_cagr_pct=_number(config.get("min_cagr_pct")),
        started_at=_utc(run.started_at),
        completed_at=_utc(run.completed_at),
        created_at=_utc(run.created_at),
        status=run.status,
        stop_reason=run.stop_reason,
        counts=counts,
    )


@dataclass
class _SearchDecisions:
    dispatch_recorded: bool = False
    selected: set[str] | None = None
    sent: set[str] = field(default_factory=set)
    errors: set[str] = field(default_factory=set)
    discarded: int = 0
    original_verdicts: dict[str, bool | None] = field(default_factory=dict)


def _search_decisions(db, search_ids):
    decisions = {}
    rows = db.execute(
        select(DecisionLog.run_id, DecisionLog.action, DecisionLog.outputs_json)
        .where(
            DecisionLog.run_id.in_(search_ids),
            or_(
                (DecisionLog.agent_type == "validator")
                & DecisionLog.action.in_(
                    (
                        "validation_selection",
                        "validation_started",
                        "validation_error",
                        "validate",
                    )
                ),
                (DecisionLog.agent_type == "ga")
                & (DecisionLog.action == "discard_before_backtest"),
                (DecisionLog.agent_type == "USER")
                & (DecisionLog.action == "USER_VALIDATOR_OVERRIDE"),
                (DecisionLog.agent_type == "orchestrator")
                & (DecisionLog.action == "run_started"),
            ),
        )
        .order_by(DecisionLog.created_at, DecisionLog.id)
    )
    for run_id, action, payload in rows:
        data = _mapping(payload)
        decision = decisions.setdefault(run_id, _SearchDecisions())
        genome_id = data.get("genome_id")
        if action == "discard_before_backtest":
            decision.discarded += max(_int(data.get("count")) or 0, 0)
        elif action == "run_started":
            decision.dispatch_recorded |= bool(
                _int(data.get("search_evidence_version"))
            )
        elif action == "validation_selection" and isinstance(
            data.get("genome_ids"), list
        ):
            decision.dispatch_recorded = True
            if decision.selected is None:
                decision.selected = set()
            decision.selected.update(_messages(data["genome_ids"]))
            decision.errors.update(_messages(data.get("error_ids")))
            decision.sent.update(_messages(data.get("attempted_ids")))
            decision.sent.update(decision.errors)
        elif isinstance(genome_id, str):
            if action in ("validation_started", "validate"):
                decision.sent.add(genome_id)
            elif action == "validation_error":
                decision.errors.add(genome_id)
                decision.sent.add(genome_id)
            elif action == "USER_VALIDATOR_OVERRIDE":
                previous = data.get("previous_value")
                decision.original_verdicts.setdefault(
                    genome_id, previous if type(previous) is bool else None
                )
    return decisions


def _backtest_reached():
    return or_(
        StrategyGenome.fitness.is_not(None),
        cast(StrategyGenome.metrics_json, String).not_in(("null", "{}")),
    )


def _compiler_rejected():
    return StrategyGenome.metrics_json["compiler_error"].as_string().is_not(None)


def _validation_attempted():
    return (
        select(ValidationAttempt.id)
        .where(ValidationAttempt.genome_id == StrategyGenome.id)
        .exists()
    )


def _search_counts(db, search_ids, decisions):
    runs = {}
    rows = db.execute(
        select(
            Generation.run_id,
            func.count().label("generated"),
            func.count().filter(_backtest_reached()).label("backtested"),
            func.count().filter(_compiler_rejected()).label("compiler_rejected"),
        )
        .join(StrategyGenome, StrategyGenome.generation_id == Generation.id)
        .where(Generation.run_id.in_(search_ids))
        .group_by(Generation.run_id)
    )
    for run_id, generated, backtested, rejected in rows:
        runs[run_id] = (
            SearchCounts(
                candidates_generated=generated,
                candidates_backtested=backtested,
            ),
            SearchFailures(backtest_rejected=rejected),
        )
    for run_id, decision in decisions.items():
        counts, failures = runs.setdefault(run_id, (SearchCounts(), SearchFailures()))
        counts.candidates_generated += decision.discarded
        failures.discarded_before_backtest += decision.discarded
    return runs


def _validation_verdict(
    row: StrategyGenome, decisions: _SearchDecisions
) -> bool | None:
    recorded = _mapping(row.validation_walk_forward).get("passed")
    if type(recorded) is bool:
        return recorded
    if str(row.id) in decisions.original_verdicts:
        return decisions.original_verdicts[str(row.id)]
    current = row.validator_passed
    return current if type(current) is bool else None


def _search_validation_rows(search_ids, decisions):
    sent_ids = {
        genome_id for decision in decisions.values() for genome_id in decision.sent
    }
    # Per candidate, infer legacy dispatch only from actual recorded validation
    # evidence, not training fitness or a human override alone.
    return (
        select(StrategyGenome, Generation.run_id, _validation_attempted())
        .join(Generation, Generation.id == StrategyGenome.generation_id)
        .where(
            Generation.run_id.in_(search_ids),
            or_(
                StrategyGenome.validator_passed.is_not(None),
                _validation_attempted(),
                StrategyGenome.id.in_(sent_ids),
            ),
        )
    )


def _count_validation(row, attempted, decision, counts, failures):
    verdict = _validation_verdict(row, decision)
    sent = verdict is not None or attempted or row.id in decision.sent
    if sent:
        counts.candidates_sent_to_validation += 1
    if verdict is not None:
        counts.validation_completed += 1
        if verdict:
            counts.candidates_validated += 1
        else:
            failures.validation_rejected += 1
    return verdict, sent


def _candidate_backtest(row: StrategyGenome) -> CandidateBacktest:
    metrics = _mapping(row.metrics_json)
    passes = metrics.get("passes_gate_b")
    return CandidateBacktest(
        fitness=_number(row.fitness),
        sharpe=_number(metrics.get("sharpe")),
        max_drawdown=_number(metrics.get("max_drawdown")),
        hit_rate=_number(metrics.get("hit_rate")),
        n_trades=_int(metrics.get("n_trades")),
        cagr=_number(metrics.get("cagr")),
        passes_gate_b=passes if type(passes) is bool else None,
        compiler_rejected=metrics.get("compiler_error") is not None,
    )


def _search_candidate(row, index, attempted, decisions, status) -> SearchCandidate:
    try:
        strategy = StrategySpec.from_stored_genome(row.dsl_json)
        json.dumps(strategy.model_dump(), allow_nan=False)
    except (ValidationError, ValueError, RecursionError):
        strategy = None
    backtest = _candidate_backtest(row)
    verdict = _validation_verdict(row, decisions)
    sent = (
        True if verdict is not None or attempted or row.id in decisions.sent else None
    )
    drop_reason = None
    if verdict is None:
        if row.id in decisions.errors:
            drop_reason = "validator_error"
        elif sent:
            drop_reason = (
                "validation_in_progress"
                if status == EvolutionRunStatus.RUNNING
                else "no_validation_verdict"
            )
        elif decisions.selected is not None:
            sent = False
            drop_reason = (
                "selected_not_dispatched"
                if row.id in decisions.selected
                else "compiler_rejected"
                if backtest.compiler_rejected
                else "not_selected_among_top_unique_training_strategies"
            )
        elif status in (EvolutionRunStatus.QUEUED, EvolutionRunStatus.RUNNING):
            drop_reason = "search_not_finished"
        elif decisions.dispatch_recorded:
            sent = False
            drop_reason = "search_ended_before_validation_selection"
        else:
            drop_reason = "validation_dispatch_not_recorded"
    return SearchCandidate(
        id=row.id,
        generation=index,
        strategy=strategy,
        origin=row.origin,
        parent_ids=[
            id_
            for id_ in _messages(row.parent_ids)
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", id_)
        ],
        backtest=backtest,
        sent_to_validation=sent,
        validator_passed=verdict,
        checks=list(_search_checks(row)),
        drop_reason=drop_reason,
    )


def _passing_distance(checks: list[SearchCheck]) -> float | None:
    failed_checks = {check.name for check in checks if check.check_status == "failed"}
    if not failed_checks or any(
        check.check_status not in ("passed", "failed") or check.metric == "unparsed"
        for check in checks
    ):
        return None
    deficits: dict[tuple[str, str, str], float] = {}
    measured = set()
    for check in checks:
        if (
            check.check_status != "failed"
            or check.passed is not False
            or check.margin is None
            or check.threshold is None
            or check.comparison is None
        ):
            continue
        scale = abs(check.threshold) or 1.0
        deficit = _number(-check.margin / scale)
        if deficit is None:
            return None
        key = (check.name, check.metric, check.comparison)
        deficits[key] = max(deficits.get(key, 0.0), deficit)
        measured.add(check.name)
    return _number(sum(deficits.values())) if measured == failed_checks else None


def _requested_dates(date_from, date_to):
    return {
        "from": date_from.isoformat() if date_from is not None else None,
        "to": date_to.isoformat() if date_to is not None else None,
    }


def _add_counts(model, values):
    counts = Counter()
    for value in values:
        counts.update(value.model_dump())
    return model(**counts)


class EvidenceQueries:
    def __init__(self, engine: Engine, *, agent: Agent):
        self._engine = engine
        self._agent = agent

    def revalidation_ids(self) -> list[str]:
        with _read_session(self._engine, replay=True) as db:
            ids = eligible_genome_ids(db)
        _audit(
            self._engine,
            agent=self._agent,
            endpoint="revalidation",
            filters={},
            run_id=None,
            count=len(ids),
            evidence_ids=ids,
            result="ok",
            outcome={"result": "listed"},
        )
        return ids

    def _audit_replay(self, genome_ids: list[str], counts: Counter[str], status: str):
        _audit(
            self._engine,
            agent=self._agent,
            endpoint="revalidation",
            filters={"genome_ids": genome_ids},
            run_id=None,
            count=counts["processed"],
            evidence_ids=[],
            result="ok" if status == "ok" else "refused",
            outcome={"result": status, "errors": counts["error"]},
        )

    async def revalidation(self, genome_ids: list[str]) -> AsyncIterator[str]:
        if not 1 <= len(genome_ids) <= REVALIDATION_BATCH_SIZE:
            raise ValueError("Expected a bounded batch of revalidation IDs")
        if not _REVALIDATION_LOCK.acquire(blocking=False):
            await asyncio.to_thread(self._audit_replay, genome_ids, Counter(), "busy")
            yield "Replay not started: another fidelity run is in progress.\n"
            return

        loop = asyncio.get_running_loop()
        lines: asyncio.Queue[str | None] = asyncio.Queue()
        disconnected = Event()

        def send(line: str | None):
            if not disconnected.is_set():
                loop.call_soon_threadsafe(lines.put_nowait, line)

        def replay():
            counts: Counter[str] = Counter()
            status = "incomplete"
            summary = None
            try:
                with _read_session(self._engine, replay=True) as db:
                    for line in fidelity_lines(db, genome_ids, counts=counts):
                        if disconnected.is_set():
                            break
                        if line.startswith("Dry run:"):
                            summary = line
                        else:
                            send(line)
                if summary and not disconnected.is_set():
                    status = "error" if counts["error"] else "ok"
            except Exception as exc:
                send(f"Replay interrupted ({type(exc).__name__}).")
            finally:
                try:
                    self._audit_replay(genome_ids, counts, status)
                    if status in ("ok", "error"):
                        send(summary)
                except Exception as exc:
                    send(f"Replay audit failed ({type(exc).__name__}).")
                finally:
                    _REVALIDATION_LOCK.release()
                    send(None)

        worker = asyncio.create_task(asyncio.to_thread(replay))
        try:
            yield "Read-only validation fidelity replay started.\n"
            while True:
                try:
                    line = await asyncio.wait_for(
                        lines.get(), timeout=_REVALIDATION_HEARTBEAT_SECONDS
                    )
                except TimeoutError:
                    yield REVALIDATION_HEARTBEAT + "\n"
                    continue
                if line is None:
                    await worker
                    break
                yield line + "\n"
        finally:
            disconnected.set()

    def _answer(
        self,
        shape: type[T],
        endpoint: Endpoint,
        query: Callable[..., tuple[list[T], str | None] | None],
        *,
        run_id: str | None = None,
        filters: dict | None = None,
        limit: int = 50,
        cursor: str | None = None,
        paged: bool = False,
        database: bool = True,
        missing_is_error: bool = False,
    ) -> EvidenceAnswer[T]:
        filters = filters or {}
        scope = json.dumps([endpoint, run_id, filters], sort_keys=True)
        as_of = datetime.now(UTC)
        try:
            if len(run_id or "") > 120:
                raise InvalidEvidenceQuery("Run ID is too long.")
            options = {}
            if paged:
                if type(limit) is not int or not 1 <= limit <= 200:
                    raise InvalidEvidenceQuery("Limit must be between 1 and 200.")
                options = dict(
                    limit=limit, position=_decode_cursor(cursor, scope), scope=scope
                )
            if database:
                with _read_session(self._engine) as db:
                    result = query(db, **options)
            else:
                result = query(None, **options)
        except (InvalidEvidenceQuery, deployment_history.DeploymentHistoryUnavailable):
            record_refusal(self._engine, endpoint, agent=self._agent)
            raise
        items, next_cursor = result if result is not None else ([], None)
        ids = list(
            dict.fromkeys(evidence_id for item in items for evidence_id in _ids(item))
        )
        if run_id is None and len(items) == 1 and isinstance(items[0], TradeEvidence):
            run_id = items[0].run_id
        if paged:
            filters = filters | {"limit": limit, "cursor": cursor}
        _audit(
            self._engine,
            agent=self._agent,
            endpoint=endpoint,
            filters=filters,
            run_id=run_id,
            count=len(items),
            evidence_ids=ids,
            result="not_found" if result is None else "ok",
        )
        if result is None and missing_is_error:
            raise SearchNotFound
        return EvidenceAnswer[shape](
            agent=self._agent,
            as_of=as_of,
            items=items,
            next_cursor=next_cursor,
            evidence_ids=ids,
        )

    def whoami(self) -> EvidenceAnswer[Identity]:
        return self._answer(
            Identity, "whoami", lambda db: ([Identity(agent=self._agent)], None)
        )

    def logs(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        level: LogLevel | None = None,
        component: str | None = None,
        text: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> WindowedEvidenceAnswer[PlatformLog]:
        now = datetime.now(UTC)
        try:
            start, end = _time_bounds(date_from, date_to, now, LOG_RETENTION)
            if level not in (None, "INFO", "WARNING", "ERROR", "CRITICAL"):
                raise InvalidEvidenceQuery("Invalid log level.")
            if component and (len(component) > 160 or redact(component) != component):
                raise InvalidEvidenceQuery("Invalid log component.")
            if text and (len(text) > 200 or redact(text) != text):
                raise InvalidEvidenceQuery("Invalid log text filter.")
        except InvalidEvidenceQuery:
            record_refusal(self._engine, "logs", agent=self._agent)
            raise

        available_from = now - LOG_RETENTION
        table = PlatformLogEvent
        coverage: Coverage | None = None

        def select_logs(db, *, limit, position, scope):
            nonlocal coverage
            available = select(table).where(table.created_at >= available_from)
            oldest = db.scalar(
                available.with_only_columns(func.min(table.created_at)).where(
                    table.message.is_not(None)
                )
            )
            gaps = db.scalar(
                _within(
                    available.with_only_columns(table.id).where(
                        table.incomplete.is_(True)
                    ),
                    table.created_at,
                    start,
                    end,
                ).limit(1)
            )
            coverage = Coverage(
                requested_from=_utc(date_from),
                requested_to=_utc(date_to),
                queried_from=start if start <= end else None,
                queried_to=end if start <= end else None,
                retention_days=LOG_RETENTION.days,
                oldest_available=_utc(oldest),
                incomplete=(
                    start > end
                    or oldest is None
                    or start < _utc(oldest)
                    or gaps is not None
                    or (date_from is not None and _utc(date_from) < available_from)
                    or (date_to is not None and _utc(date_to) > now)
                ),
            )
            query = _within(available, table.created_at, start, end).where(
                table.incomplete.is_(False),
                table.message.is_not(None),
                table.component.is_not(None),
                table.level.is_not(None),
            )
            if level:
                query = query.where(table.level >= getattr(logging, level))
            if component:
                query = query.where(table.component == component)
            if text:
                query = query.where(table.message.icontains(text, autoescape=True))
            if position:
                last_time, last_id = position
                try:
                    row_id = int(last_id)
                    if not 0 < row_id < 2**31:
                        raise ValueError
                except ValueError:
                    raise InvalidEvidenceQuery("Invalid evidence cursor.") from None
                query = query.where(
                    (table.created_at < last_time)
                    | ((table.created_at == last_time) & (table.id < row_id))
                )
            rows = db.scalars(
                query.order_by(table.created_at.desc(), table.id.desc()).limit(
                    limit + 1
                )
            ).all()
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = _encode_cursor(scope, last.created_at, str(last.id))
            return [
                PlatformLog(
                    id=f"log_{row.id}",
                    timestamp=_utc(row.created_at),
                    level=_log_level(row.level),
                    component=redact(row.component),
                    message=redact(row.message),
                )
                for row in rows[:limit]
            ], next_cursor

        filters = _date_filters(_utc(date_from), _utc(date_to))
        if level:
            filters["level"] = level
        if component:
            filters["component"] = component
        if text:
            filters["text_sha256"] = sha256(text.encode()).hexdigest()
        answer = self._answer(
            PlatformLog,
            "logs",
            select_logs,
            filters=filters,
            limit=limit,
            cursor=cursor,
            paged=True,
        )
        assert coverage is not None
        return WindowedEvidenceAnswer[PlatformLog](
            **answer.model_dump(), coverage=coverage
        )

    def deployments(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> WindowedEvidenceAnswer[Deployment]:
        retention = timedelta(days=deployment_history.DEPLOY_RETENTION_DAYS)
        now = datetime.now(UTC)
        coverage: Coverage | None = None

        def query(_, *, limit, position, scope):
            nonlocal coverage
            snapshot, page, offset = now, 1, 0
            if position:
                snapshot, raw = position
                try:
                    page, offset = map(int, raw.split(":"))
                    if not (
                        now - retention <= snapshot <= now
                        and 1 <= page <= 1000 // deployment_history.PAGE_SIZE
                        and 0 <= offset < deployment_history.PAGE_SIZE
                    ):
                        raise ValueError
                except ValueError:
                    raise InvalidEvidenceQuery("Invalid evidence cursor.") from None
            start, end = _time_bounds(date_from, date_to, snapshot, retention)
            records, next_position, incomplete = [], None, False
            if start <= end:
                if not _DEPLOY_READERS.acquire(blocking=False):
                    raise deployment_history.DeploymentHistoryUnavailable
                try:
                    records, next_position, incomplete = deployment_history.read_page(
                        settings.EVIDENCE_GITHUB_ACTIONS_TOKEN.get_secret_value(),
                        start=start,
                        end=end,
                        page=page,
                        offset=offset,
                        limit=min(limit, deployment_history.PAGE_SIZE),
                    )
                    items = [_deployment_item(run, record) for run, record in records]
                except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                    raise deployment_history.DeploymentHistoryUnavailable from None
                finally:
                    _DEPLOY_READERS.release()
            else:
                items = []
            coverage = Coverage(
                requested_from=_utc(date_from),
                requested_to=_utc(date_to),
                queried_from=start if start <= end else None,
                queried_to=end if start <= end else None,
                retention_days=retention.days,
                oldest_available=None,
                incomplete=(
                    incomplete
                    or start > end
                    or (date_from is not None and _utc(date_from) < start)
                    or (date_to is not None and _utc(date_to) > end)
                ),
            )
            next_cursor = None
            if next_position:
                next_cursor = _encode_cursor(
                    scope, snapshot, f"{next_position[0]}:{next_position[1]}"
                )
            return items, next_cursor

        answer = self._answer(
            Deployment,
            "deployments",
            query,
            filters=_date_filters(_utc(date_from), _utc(date_to)),
            limit=limit,
            cursor=cursor,
            paged=True,
            database=False,
        )
        assert coverage is not None
        return WindowedEvidenceAnswer[Deployment](
            **answer.model_dump(), coverage=coverage
        )

    def runs(
        self,
        *,
        status: RunStatus | None = None,
        pair: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[RunSummary]:
        def query(db, **page):
            stmt = _runs()
            if status is not None:
                if status not in tuple(RunStatus):
                    raise InvalidEvidenceQuery("Unknown run status.")
                stmt = stmt.where(Run.status == status)
            if pair is not None:
                if not re.fullmatch(r"[A-Za-z]{3}_?[A-Za-z]{3}", pair):
                    raise InvalidEvidenceQuery("Invalid currency pair.")
                normalize = func.replace(func.upper(Run.pair), "_", "")
                stmt = stmt.where(normalize == pair.upper().replace("_", ""))
            rows, next_cursor = _page(
                db, stmt, func.coalesce(Run.created_at, _EPOCH), Run.id, **page
            )
            return [_summary(*row) for row in rows], next_cursor

        return self._answer(
            RunSummary,
            "runs",
            query,
            filters={"status": status, "pair": pair},
            limit=limit,
            cursor=cursor,
            paged=True,
        )

    def run(self, run_id: str) -> EvidenceAnswer[RunDetail]:
        def query(db):
            row = db.execute(_runs().where(Run.id == run_id)).one_or_none()
            return ([_run_detail(db, *row)], None) if row is not None else None

        return self._answer(RunDetail, "run", query, run_id=run_id)

    def searches(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        pair: str | None = None,
        status: EvolutionRunStatus | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[StrategySearch]:
        def query(db, **page):
            start, end = _search_window(date_from, date_to)
            stmt = _within(_native_searches(), EvolutionRun.created_at, start, end)
            if pair is not None:
                if not re.fullmatch(r"[A-Za-z]{3}_?[A-Za-z]{3}", pair):
                    raise InvalidEvidenceQuery("Invalid currency pair.")
                normalize = func.replace(func.upper(EvolutionRun.instrument), "_", "")
                stmt = stmt.where(normalize == pair.upper().replace("_", ""))
            if status is not None:
                if status not in tuple(EvolutionRunStatus):
                    raise InvalidEvidenceQuery("Unknown search status.")
                stmt = stmt.where(EvolutionRun.status == status)
            rows, next_cursor = _page(
                db, stmt, EvolutionRun.created_at, EvolutionRun.id, **page
            )
            search_ids = [row.id for (row,) in rows]
            if not search_ids:
                return [], next_cursor
            decisions = _search_decisions(db, search_ids)
            counts = _search_counts(db, search_ids, decisions)
            validations = _search_validation_rows(search_ids, decisions).options(
                load_only(
                    StrategyGenome.validator_passed,
                    StrategyGenome.validation_walk_forward,
                )
            )
            for genome, search_id, attempted in db.execute(validations):
                run_counts, failures = counts[search_id]
                _count_validation(
                    genome,
                    attempted,
                    decisions.get(search_id, _SearchDecisions()),
                    run_counts,
                    failures,
                )
            return [
                _search_item(
                    row, counts[row.id][0] if row.id in counts else SearchCounts()
                )
                for (row,) in rows
            ], next_cursor

        return self._answer(
            StrategySearch,
            "searches",
            query,
            filters=_requested_dates(date_from, date_to)
            | {"pair": pair, "status": status},
            limit=limit,
            cursor=cursor,
            paged=True,
        )

    def candidates(
        self, search_id: str, *, limit: int = 50, cursor: str | None = None
    ) -> EvidenceAnswer[SearchCandidate]:
        def query(db, **page):
            status = db.scalar(
                _native_searches()
                .with_only_columns(EvolutionRun.status)
                .where(EvolutionRun.id == search_id)
            )
            if status is None:
                return None
            stmt = (
                select(StrategyGenome, Generation.index, _validation_attempted())
                .join(Generation, Generation.id == StrategyGenome.generation_id)
                .where(Generation.run_id == search_id, _backtest_reached())
                .options(selectinload(StrategyGenome.validation_folds))
            )
            rows, next_cursor = _page(
                db, stmt, StrategyGenome.created_at, StrategyGenome.id, **page
            )
            decisions = _search_decisions(db, [search_id]).get(
                search_id, _SearchDecisions()
            )
            return [
                _search_candidate(row, index, attempted, decisions, status)
                for row, index, attempted in rows
            ], next_cursor

        return self._answer(
            SearchCandidate,
            "candidates",
            query,
            run_id=search_id,
            limit=limit,
            cursor=cursor,
            paged=True,
            missing_is_error=True,
        )

    def search_summary(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> EvidenceAnswer[SearchSummary]:
        def query(db):
            start, end = _search_window(date_from, date_to)
            scope = _within(_native_searches(), EvolutionRun.created_at, start, end)
            search_ids = scope.with_only_columns(EvolutionRun.id)
            searches = {
                row.id: row
                for row in db.execute(
                    scope.with_only_columns(
                        EvolutionRun.id,
                        EvolutionRun.status,
                        EvolutionRun.instrument,
                        EvolutionRun.granularity,
                    )
                )
            }
            decisions = _search_decisions(db, search_ids)
            totals = _search_counts(db, search_ids, decisions)
            check_counts: dict[str, SearchCheckFailures] = {}
            sent_after_backtest: Counter[str] = Counter()
            validations = (
                _search_validation_rows(search_ids, decisions)
                .add_columns(_backtest_reached(), _compiler_rejected())
                .options(
                    load_only(
                        StrategyGenome.validator_passed,
                        StrategyGenome.validation_walk_forward,
                        StrategyGenome.validation_dsr,
                        StrategyGenome.validation_robustness,
                        StrategyGenome.validation_holdout,
                    ),
                    selectinload(StrategyGenome.validation_folds),
                )
                .execution_options(yield_per=200)
            )

            def ranked():
                empty_decision = _SearchDecisions()
                for (
                    genome,
                    search_id,
                    attempted,
                    backtested,
                    compiler_rejected,
                ) in db.execute(validations):
                    decision = decisions.get(search_id, empty_decision)
                    counts, failures = totals[search_id]
                    verdict, sent = _count_validation(
                        genome, attempted, decision, counts, failures
                    )
                    if sent and backtested and not compiler_rejected:
                        sent_after_backtest[search_id] += 1
                    search = searches[search_id]
                    if (
                        sent
                        and verdict is None
                        and (
                            genome.id in decision.errors
                            or search.status
                            not in (
                                EvolutionRunStatus.QUEUED,
                                EvolutionRunStatus.RUNNING,
                            )
                        )
                    ):
                        failures.validation_incomplete += 1

                    checks = list(_search_checks(genome))
                    failed, unavailable = set(), set()
                    for check in checks:
                        if check.check_status == "failed":
                            failed.add(check.name)
                        elif check.check_status in ("blocked", "unavailable", "error"):
                            unavailable.add(check.name)
                    if verdict is False and not failed and not unavailable:
                        failed.add("not_recorded")
                    for name in failed:
                        check_counts.setdefault(
                            name, SearchCheckFailures(name=name)
                        ).failed += 1
                    for name in unavailable - failed:
                        check_counts.setdefault(
                            name, SearchCheckFailures(name=name)
                        ).unavailable += 1
                    distance = _passing_distance(checks) if verdict is False else None
                    if distance is not None:
                        yield CloseCandidate(
                            id=genome.id,
                            search_id=search_id,
                            pair=search.instrument,
                            timeframe=search.granularity,
                            distance=distance,
                            checks=checks,
                        )

            closest = nsmallest(10, ranked(), key=lambda item: (item.distance, item.id))
            for search_id, (counts, failures) in totals.items():
                if searches[search_id].status in (
                    EvolutionRunStatus.QUEUED,
                    EvolutionRunStatus.RUNNING,
                ):
                    continue
                missing = (
                    counts.candidates_backtested
                    - failures.backtest_rejected
                    - sent_after_backtest[search_id]
                )
                if search_id in decisions and decisions[search_id].dispatch_recorded:
                    failures.not_sent_to_validation = missing
                else:
                    failures.validation_dispatch_unknown = missing
            items = [
                SearchSummary(
                    from_at=start,
                    to_at=end,
                    searches=len(searches),
                    counts=_add_counts(
                        SearchCounts, (counts for counts, _ in totals.values())
                    ),
                    stage_failures=_add_counts(
                        SearchFailures, (failures for _, failures in totals.values())
                    ),
                    check_failures=[
                        check_counts[name] for name in sorted(check_counts)
                    ],
                    closest_candidates=closest,
                )
            ]
            return items, None

        return self._answer(
            SearchSummary,
            "search_summary",
            query,
            filters=_requested_dates(date_from, date_to),
        )

    def trades(
        self,
        run_id: str,
        *,
        exit_reason: ExitReason | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[TradeEvidence]:
        def query(db, **page):
            start, end = _window(date_from, date_to)
            if exit_reason is not None and exit_reason not in _EXIT_REASONS:
                raise InvalidEvidenceQuery("Unknown exit reason.")
            run = _paper_run(db, run_id)
            if run is None:
                return None
            stmt = select(Trade).where(Trade.run_id == run_id)
            when = func.coalesce(Trade.exit_timestamp, Trade.entry_timestamp)
            stmt = _within(stmt, when, start, end)
            if exit_reason is not None:
                stmt = stmt.where(Trade.exit_reason == exit_reason)
            rows, next_cursor = _page(db, stmt, when, Trade.id, **page)
            return _trade_items(db, run, [row[0] for row in rows]), next_cursor

        return self._answer(
            TradeEvidence,
            "trades",
            query,
            run_id=run_id,
            filters={"exit_reason": exit_reason, **_date_filters(date_from, date_to)},
            limit=limit,
            cursor=cursor,
            paged=True,
        )

    def trade(self, trade_id: str) -> EvidenceAnswer[TradeEvidence]:
        def query(db):
            if len(trade_id) > 200:
                raise InvalidEvidenceQuery("Trade ID is too long.")
            row = db.execute(
                select(Trade, Run)
                .join(Run, Run.id == Trade.run_id)
                .where(
                    Trade.id == trade_id,
                    Run.environment == RunEnvironment.PAPER,
                )
            ).one_or_none()
            return (_trade_items(db, row[1], [row[0]]), None) if row else None

        return self._answer(
            TradeEvidence, "trade", query, filters={"trade_id": trade_id}
        )

    def orders(
        self,
        run_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[OrderEvidence]:
        def query(db, **page):
            if _paper_run(db, run_id) is None:
                return None
            stmt = select(Order).where(Order.run_id == run_id)
            rows, next_cursor = _page(
                db, stmt, func.coalesce(Order.created_at, _EPOCH), Order.id, **page
            )
            return [
                OrderEvidence(
                    order_id=row.id,
                    side=row.side if row.side in ("buy", "sell") else None,
                    size=_number(row.quantity),
                    status=row.status,
                    fill_price=_number(row.average_fill_price),
                    fill_time=_utc(row.filled_at),
                )
                for (row,) in rows
            ], next_cursor

        return self._answer(
            OrderEvidence,
            "orders",
            query,
            run_id=run_id,
            limit=limit,
            cursor=cursor,
            paged=True,
        )

    def equity(
        self,
        run_id: str,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[EquityEvidence]:
        def query(db, **page):
            start, end = _window(date_from, date_to)
            if _paper_run(db, run_id) is None:
                return None
            model = PaperEquitySnapshot
            stmt = _within(
                select(model).where(model.run_id == run_id), model.timestamp, start, end
            )
            rows, next_cursor = _page(db, stmt, model.timestamp, model.id, **page)
            return [
                EquityEvidence(
                    id=row.id,
                    timestamp=_utc(row.timestamp),
                    balance=_number(row.balance),
                    unrealized_pnl=_number(row.unrealized_pnl),
                )
                for (row,) in rows
            ], next_cursor

        return self._answer(
            EquityEvidence,
            "equity",
            query,
            run_id=run_id,
            filters=_date_filters(date_from, date_to),
            limit=limit,
            cursor=cursor,
            paged=True,
        )

    def decisions(
        self,
        run_id: str,
        *,
        source: Literal["runner", "agents"],
        limit: int = 50,
        cursor: str | None = None,
    ) -> EvidenceAnswer[RunnerDecision] | EvidenceAnswer[AgentDecisionEvidence]:
        def query(db, **page):
            if source not in ("runner", "agents"):
                raise InvalidEvidenceQuery("Decision source must be runner or agents.")
            if _paper_run(db, run_id) is None:
                return None
            if source == "runner":
                rows, next_cursor = _page(
                    db,
                    _runner_logs(run_id),
                    DecisionLog.created_at,
                    DecisionLog.id,
                    **page,
                )
                return [_runner_item(row) for (row,) in rows], next_cursor
            stmt = select(AgentDecision).where(
                AgentDecision.inputs_json["run_id"].as_string() == run_id
            )
            rows, next_cursor = _page(
                db, stmt, AgentDecision.created_at, AgentDecision.id, **page
            )
            return [_agent_item(row) for (row,) in rows], next_cursor

        return self._answer(
            RunnerDecision if source == "runner" else AgentDecisionEvidence,
            "decisions",
            query,
            run_id=run_id,
            filters={"source": source},
            limit=limit,
            cursor=cursor,
            paged=True,
        )


def _date_filters(start: datetime | None, end: datetime | None) -> dict:
    return {
        "from": start.isoformat() if start else None,
        "to": end.isoformat() if end else None,
    }
