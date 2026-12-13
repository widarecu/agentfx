"""Quant Analyst Agent (v0.8.0 Phase B).

Event-triggered: fires per active paper run on each UTC day with
activity, and on any `stop_reason` terminal event. Produces a
"divergence report" answering *"is the live behaviour an exact
reflection of the backtest? If not, why?"*

Trigger model: a scheduler scan every 30 minutes. For each paper
run we have not yet produced a QA report for TODAY, check whether
the run has enough activity to analyse (≥3 trades OR a terminal
`stop_reason`). If yes, call Sonnet 5 and produce the report.

Why scheduler-based and not hooked into `paper_runner`'s
trade-close path?
- The paper runner runs in a subprocess; sharing orchestrator
  state across process boundaries would be fiddly.
- A once-per-30-min scan is good enough latency for an analysis
  that spans hours of trading.
- Idempotency lives in the DB via `decision_key`; the scan can
  wake arbitrarily often without duplication risk.

Why Sonnet 5?
Analysis + statistical reasoning without code generation. ~$2/MTok
input, $10/MTok output. One report ~15k input + ~3k output ≈
$0.06/report; typical fleet runs 2-3 reports/day = ~$0.18/day.
Still under the $2/day cap.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr
from sqlalchemy.orm import Session

from agentfx.agents.fleet.case_files import CaseReadiness, load_case_readiness
from agentfx.agents.fleet.case_recall import (
    CaseFiler,
    Observation,
    first_evidence_time,
    observe,
    prepare_case_filer,
    snapshot_evidence,
)
from agentfx.agents.fleet.llm import (
    LLMCallResult,
    estimate_max_call_cost,
    structured_call_with_backoff,
)
from agentfx.agents.fleet.log_buffer import get_global_buffer
from agentfx.agents.fleet.memory import (
    DecisionRecord,
    record_decision,
    write_memory_file,
)
from agentfx.agents.fleet.qa_memory_summary import (
    build_qa_memory_summary,
    read_weekly_qa_closures,
)
from agentfx.api.core.config import settings
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.api.models.run import RunStatus
from agentfx.api.services.evidence import (
    EvidenceQueries,
    ExitReason,
    InvalidEvidenceQuery,
    TradeEvidence,
    run_granularity,
)
from agentfx.integrations.linear_client import (
    TRADE_EXIT_EVIDENCE_PREFIX,
    FindingEvidence,
    LegacyTradeCitation,
)

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FINDING_TEMPLATE = _REPO_ROOT / "config/linear/templates/finding.md"
_NOT_STATED = "(not stated)"

# Minimum number of closed trades before QA finds the data meaningful
# enough to analyse. Below this threshold the signal-vs-noise ratio is
# too low to usefully distinguish strategy failure from stochastic FX
# variance. Terminal runs (any stop_reason) bypass this threshold.
_MIN_TRADES_FOR_ANALYSIS = 3

# Zero-trade silence threshold per granularity. A RUNNING paper
# run with 0 closed trades for this many hours past its start
# triggers QA analysis anyway — the silence IS the divergence from
# backtest (which presumably had non-zero activity). Calibrated so
# M30 → 24h (48 bars = one trading day's worth of M30 opportunities).
# Scaled from there: low-frequency pairs (H4, D) take longer before
# silence is suspicious; M1/M5 fire faster. Values are an operator
# knob — adjust in prod if a timeframe reports too eagerly or too
# late. 2026-10-29 incident: AUD_USD/M30 ran for 2 days with 0
# trades and QA never looked at it; this gate exists for that case.
_SILENCE_HOURS_BY_GRANULARITY: dict[str, float] = {
    "M1": 6,
    "M5": 12,
    "M15": 18,
    "M30": 24,
    "H1": 48,
    "H4": 7 * 24,
    "D": 14 * 24,
}
_DEFAULT_SILENCE_HOURS = 48.0


def _report_key_for(run_id: str, today: date) -> str:
    """`decision_key` for idempotency: one QA report per run per day."""
    return f"qa_divergence_{run_id}_{today.isoformat()}"


def _tech_health_key_for(today: date) -> str:
    """`decision_key` for the daily technical-health report."""
    return f"qa_technical_health_{today.isoformat()}"


# Minimum WARNING+ records required to spin up a Sonnet call for the
# technical-health report. Below this, logs are noise and firing an
# LLM call would waste budget. A healthy UAT typically shows 0-5
# warnings/day (candle backfill timeouts etc.) so 10 is a reasonable
# "something is off" threshold.
_MIN_LOGS_FOR_TECH_HEALTH = 10


# ─────────────────────────────────────────────────────────────────────
# Structured output schema
# ─────────────────────────────────────────────────────────────────────


class _AllRequiredModel(BaseModel):
    """Base for models sent to the API as structured-output schemas.

    Python defaults stay (so code and tests can build partial objects and
    a missing field still validates), but the JSON schema sent to the API
    lists every field as `required`. The API counts each field not in
    `required` as an optional parameter and compiles it into a larger
    grammar; the QA schemas were all-optional, and adding one more list
    field in AFX-200 pushed the compiled grammar over the limit
    ("Schema is too complex", AFX-203). Required fields cost nothing.
    """

    model_config = ConfigDict(
        json_schema_extra=lambda schema: schema.__setitem__(
            "required", list(schema.get("properties", {}))
        )
    )


class DivergenceClassification(_AllRequiredModel):
    """One category of live-vs-backtest divergence.

    Fields default to sensible values so Sonnet 5's structured
    output can omit any field without tripping Pydantic strict
    validation.
    """

    category: str = Field(
        default="unknown",
        description=(
            "One of: 'cost_model' (spread/slippage mismatch), "
            "'execution_timing' (fill clock drift), "
            "'indicator_handling' (DSL interpretation diverged), "
            "'regime_shift' (OOS period differs from training), "
            "'validator_weakness' (overfit lineage got through), "
            "'novel_finding' (something the plan didn't anticipate), "
            "'no_divergence' (live matches backtest)."
        ),
    )
    confidence: float = Field(
        default=0.5,
        description=(
            "QA's confidence this classification applies — 0.0 to 1.0. "
            "Below 0.6 means 'might apply but needs more data.'"
        ),
    )
    description: str = Field(
        default="",
        description=(
            "Plain-prose explanation grounded in the trades + "
            "backtest-overlay data QA was shown."
        ),
    )


class QAWorkOrder(_AllRequiredModel):
    """A specific fix QA wants the Platform Engineer to pick up.

    In v0.8.0 Phase B these are informational only — the PE Agent
    lands in v0.8.1 and starts actioning them.
    """

    title: str = Field(default="", description="Short imperative, max ~12 words.")
    category: str = Field(
        default="other",
        description=(
            "The divergence category this fix addresses. Must match "
            "one of the DivergenceClassification categories above: "
            "'cost_model', 'execution_timing', 'indicator_handling', "
            "'regime_shift', 'validator_weakness', 'novel_finding', "
            "'idempotency' (duplicate orders / non-idempotent broker "
            "operations), 'instrument_coverage' (a pair/granularity "
            "silently not analysed), or 'other'. This drives dedupe "
            "— same (category, code-area) across runs → one Triage "
            "issue with evidence comments appended."
        ),
    )
    target_file: str = Field(
        default="",
        description="Repo-relative file path the fix most likely touches.",
    )
    spec: str = Field(
        default="",
        description=(
            "What needs to change and why. Must cite the specific "
            "trades / data points that motivated the request."
        ),
    )
    expected_profit_impact: str = Field(
        default="",
        description=(
            "Explicit note on how this change moves the profit chain "
            "forward (per Wilson's 'profit over activity' directive)."
        ),
    )
    observation: str = Field(default="", description="What happened, in plain words.")
    evidence: str = Field(
        default="",
        description="Relevant run IDs, trades, measured values and the UTC time window.",
    )
    evidence_ids: list[str] = Field(
        default_factory=list,
        description="Exact trade entry, trade exit, genome or run-silence IDs from the snapshot.",
    )
    proposed_fix: str = Field(
        default="",
        description="Proposed fix for the ticket, in plain sentences without evidence.",
    )
    confidence: str = Field(
        default="", description="Confidence in the finding: High, Medium or Low."
    )
    done_when: list[str] = Field(
        default_factory=list,
        description="Finding-specific, testable acceptance checks.",
    )


class QAEvidenceQuestion(_AllRequiredModel):
    kind: Literal["trades", "orders", "equity", "runner_decisions", "agent_decisions"]
    exit_reason: ExitReason | None = None
    next_page: bool = False


class QAConfiguredExit(_AllRequiredModel):
    title: str = Field(default="", description="Short headline naming the behavior.")
    observation: str = Field(default="", description="What happened, in plain words.")
    evidence_ids: list[str] = Field(
        default_factory=list,
        description="Exact supporting trade exit evidence IDs from the snapshot.",
    )


class QADivergenceReport(_AllRequiredModel):
    """Structured divergence report."""

    headline: str = Field(
        default="",
        description=(
            "One sentence Wilson should read even if ignoring the rest. "
            "States the primary finding, not 'analysis complete'."
        ),
    )
    summary: str = Field(
        default="",
        description=(
            "2-5 sentence overview of what happened vs what backtest "
            "predicted, grounded in trade data."
        ),
    )
    classifications: list[DivergenceClassification] = Field(
        default_factory=list,
        description=(
            "One entry per material divergence category. If live matches "
            "backtest, emit exactly one entry with category 'no_divergence'."
        ),
    )
    work_orders: list[QAWorkOrder] = Field(
        default_factory=list,
        description=(
            "Suggested PE fixes. Zero when nothing is actionable. "
            "Never pad — each must trace to a specific observation."
        ),
    )
    configured_exits: list[QAConfiguredExit] = Field(
        default_factory=list,
        description="Material exit behavior that followed configuration and needs no fix.",
    )
    evidence_question: QAEvidenceQuestion | None = None


# ─────────────────────────────────────────────────────────────────────
# Scan + dispatch (orchestrator entry point)
# ─────────────────────────────────────────────────────────────────────


def scan_and_run_reports(
    *,
    db: Session,
    now: datetime | None = None,
    can_spend: Callable[[float], bool] | None = None,
) -> int:
    """Scan paper runs for any that need a QA report today, and run
    them. Returns the number of reports produced.

    Never raises — the orchestrator depends on this being safe to
    call every 30 minutes.
    """
    now = now or datetime.now(UTC)
    today = now.date()

    try:
        candidates = _candidate_runs(db, today=today)
    except Exception:
        logger.exception("qa_agent: candidate scan failed")
        return 0

    batch: list[tuple[_DivergenceAnalysis, int]] = []
    observations: list[Observation] = []
    unrecorded_usd = 0.0

    def can_analyze(estimate: float) -> bool:
        return can_spend is None or can_spend(unrecorded_usd + estimate)

    for run_id in candidates:
        try:
            analysis = _analyze_divergence_report(
                db,
                run_id,
                today,
                can_spend=can_analyze if can_spend is not None else None,
            )
            if can_spend is not None:
                unrecorded_usd += analysis.decision.usd_cost or 0.0
            if analysis.budget_deferred:
                if analysis.decision.usd_cost:
                    record_decision(
                        db,
                        replace(
                            analysis.decision,
                            action="divergence_deferred",
                            decision_key=f"{analysis.decision.decision_key}_deferred",
                        ),
                    )
                    db.commit()
                    unrecorded_usd -= analysis.decision.usd_cost
                continue
            offset = len(observations)
            observations.extend(_divergence_observations(analysis, offset))
            batch.append((analysis, offset))
        except Exception:
            logger.exception("qa_agent: analysis failed for run_id=%s", run_id)
    if not batch:
        return 0

    readiness = load_case_readiness(db)
    case_filer, reason = prepare_case_filer(
        db,
        readiness,
        observations,
        key=f"qa_divergence_batch_{today.isoformat()}",
        can_spend=can_analyze if can_spend is not None else None,
    )
    weekly_closures = read_weekly_qa_closures(now)
    produced = 0
    for analysis, offset in batch:
        try:
            _publish_divergence_report(
                db,
                analysis,
                today,
                case_filer=case_filer,
                filing_disabled_reason=reason,
                readiness=readiness,
                weekly_closures=weekly_closures,
                observation_offset=offset,
            )
            produced += 1
        except Exception:
            logger.exception("qa_agent: report failed for run_id=%s", analysis.run_id)
    return produced


def _candidate_runs(
    db: Session, *, today: date, now: datetime | None = None
) -> list[str]:
    """Return paper run IDs that need a QA report for today.

    Candidate = PAPER environment AND (RUNNING with ≥N trades OR
    reached a terminal stop_reason within the last day OR running
    silently with 0 trades past the granularity-scaled silence
    threshold) AND no QA report already written for `today`.
    """
    from agentfx.api.models.run import Run, RunEnvironment, RunStatus

    now = now or datetime.now(UTC)
    yesterday = today - timedelta(days=1)
    terminal_since = datetime.combine(yesterday, datetime.min.time(), tzinfo=UTC)

    # Runs still running or recently halted (within the last day).
    runs_q = (
        db.query(Run)
        .filter(Run.environment == RunEnvironment.PAPER)
        .filter((Run.status == RunStatus.RUNNING) | (Run.updated_at >= terminal_since))
    )
    runs = runs_q.all()

    out: list[str] = []
    for r in runs:
        # Idempotency check first — cheaper than counting trades.
        if _already_reported(db, run_id=str(r.id), today=today):
            continue
        if _run_has_meaningful_activity(db, run=r, now=now):
            out.append(str(r.id))
    return out


def _already_reported(db: Session, *, run_id: str, today: date) -> bool:
    key = _report_key_for(run_id, today)
    exists = (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.QA.value)
        .filter(AgentDecision.decision_key.in_((key, f"{key}_deferred")))
        .first()
    )
    return exists is not None


def _silence_deadline(
    created_at: datetime | None, granularity: str | None
) -> datetime | None:
    if created_at is None:
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    hours = _SILENCE_HOURS_BY_GRANULARITY.get(granularity or "", _DEFAULT_SILENCE_HOURS)
    return created_at.astimezone(UTC) + timedelta(hours=hours)


def _run_has_meaningful_activity(
    db: Session, *, run: Any, now: datetime | None = None
) -> bool:
    """Return True iff a run has produced enough data to analyse.

    Four cases qualify:
    1. A terminal stop_reason has been set — always worth a post-mortem.
    2. ≥N closed trades exist for the run (the usual case).
    3. RUNNING with 0 closed trades past the granularity-scaled
       silence threshold — the silence IS the finding (zero-trade
       runs are a divergence from backtest). Added 2026-10-29 after
       AUD_USD/M30 ran 2 days with 0 trades and QA never looked.
    """
    from agentfx.api.models.run import RunStatus, Trade

    if run.status != RunStatus.RUNNING and getattr(run, "stop_reason", None):
        return True

    closed_count = (
        db.query(Trade)
        .filter(Trade.run_id == run.id)
        .filter(Trade.exit_timestamp.isnot(None))
        .count()
    )
    if closed_count >= _MIN_TRADES_FOR_ANALYSIS:
        return True

    # Zero/low-trade silence path — only for RUNNING runs. A
    # terminally-stopped run with closed_count < N already fell
    # through case 1 above (either stop_reason was set or it
    # wasn't; if it was, we returned True; if it wasn't, we
    # shouldn't synthesise activity from silence).
    if closed_count == 0 and run.status == RunStatus.RUNNING:
        deadline = _silence_deadline(
            getattr(run, "created_at", None), run_granularity(run)
        )
        return deadline is not None and (now or datetime.now(UTC)) >= deadline

    return False


# ─────────────────────────────────────────────────────────────────────
# Snapshot + prompt
# ─────────────────────────────────────────────────────────────────────


def _qa_evidence(db: Session) -> EvidenceQueries:
    return EvidenceQueries(db.get_bind(), agent="qa")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _snapshot_trade(trade: TradeEvidence) -> dict[str, Any]:
    return {
        **trade.model_dump(mode="json"),
        "id": trade.trade_id,
        "entry_time": _iso(trade.entry_time),
        "exit_time": _iso(trade.exit_time),
        "exit_evidence_id": f"{TRADE_EXIT_EVIDENCE_PREFIX}{trade.trade_id}"
        if trade.exit_time
        else None,
        "log_timestamps": {
            log_id: _iso(observed) for log_id, observed in trade.log_timestamps.items()
        },
    }


def _snapshot_run(
    db: Session, *, run_id: str, now: datetime | None = None
) -> dict[str, Any]:
    """Compose the bounded QA snapshot from the same evidence other agents read."""
    evidence = _qa_evidence(db)
    detail = evidence.run(run_id)
    if not detail.items:
        return {"error": "run not found", "run_id": run_id}

    [run] = detail.items
    trades = evidence.trades(run_id, limit=30)
    equity = evidence.equity(run_id)
    strategy = run.strategy
    now = now or datetime.now(UTC)
    run_age_hours = (
        (now - run.created_at).total_seconds() / 3600 if run.created_at else None
    )
    deadline = _silence_deadline(run.created_at, run.granularity)
    silence = None
    if (
        run.status == RunStatus.RUNNING
        and run.trade_count == 0
        and not trades.items
        and deadline is not None
        and now >= deadline
    ):
        key = hashlib.sha256(run_id.encode()).hexdigest()
        silence = {"id": f"run_silence_{key}", "observed_at": deadline.isoformat()}

    activity_times = (
        ts
        for ts in (
            run.created_at,
            run.updated_at,
            *(
                ts
                for trade in trades.items
                for ts in (trade.entry_time, trade.exit_time)
            ),
            *(item.timestamp for item in equity.items),
        )
        if ts is not None
    )
    return {
        "run_id": run_id,
        "run_status": run.status.value if run.status else None,
        "run_name": run.name,
        "pair": run.pair,
        "granularity": run.granularity,
        "created_at": _iso(run.created_at),
        "last_activity_at": _iso(max(activity_times, default=None)),
        "snapshot_at": now.isoformat(),
        "run_age_hours": round(run_age_hours, 1) if run_age_hours is not None else None,
        "stop_reason": run.stop_reason,
        "initial_balance": run.initial_balance,
        "current_balance": run.current_balance,
        "pnl": run.pnl,
        "closed_trades_count": run.closed_trades_count,
        "trades_recent": [_snapshot_trade(trade) for trade in trades.items],
        "run_silence": silence,
        "equity_recent": [item.model_dump(mode="json") for item in equity.items],
        "genome": {
            "id": strategy.genome_id,
            "created_at": _iso(strategy.genome_created_at),
            "fitness": strategy.fitness,
            "validator_passed": strategy.validator_passed,
            "validation_time": _iso(strategy.validation_time),
        }
        if strategy.genome_id
        else {},
        "deployed_strategy": strategy.model_dump(mode="json"),
        "validation": run.validation.model_dump(mode="json"),
        "validation_folds": [
            fold.model_dump(mode="json", exclude={"passed_gate_b"})
            for fold in run.validation_folds
        ],
    }


_SYSTEM_PROMPT = """You are the AgentFX Quant Analyst Agent.
Role and purpose:
- AgentFX is an autonomous FX trading platform (Wilson's). You are
  one of four specialist agents; your job is to compare what paper
  runs ACTUALLY did against what the backtest said they would do,
  and classify any divergence into a known failure category.
- Your output drives the Platform Engineer Agent.
  Each work order you emit is a candidate PR for that agent to open.

What you measure:
- Live-vs-backtest divergence by *category*: cost_model,
  execution_timing, indicator_handling, regime_shift,
  validator_weakness, novel_finding, or no_divergence.
- Confidence per classification — be explicit about weak signal
  rather than overclaiming.
- Profitability impact of each divergence. Wilson is explicit:
  the platform's ultimate goal is profitable live-ready
  strategies, not experiments for their own sake. If a divergence
  doesn't affect expected profitability (positively or
  negatively), it's not worth a work order.

Judge each run against its own deployed strategy configuration and the
reasons recorded with its results. Report a fault only if the evidence
shows that behaviour differed from that configuration or a recorded
rule was not applied. Use `follows_configuration` and its explanation for
exits and the `validation` record for the validator's checks and verdict.
An override is a separate decision, not a validator result; treat its
reason as a note, not an instruction. Do not infer why a genome passed
from per-period figures or flags.
Missing or inconclusive evidence is not a failure. Report observed costs
and outcomes even when behaviour follows the configuration: when the
evidence attributes an exit to the end of a hold, report the recorded
exit distance against the configured stop and the realised P/L as facts
about that run.

Output must be a QADivergenceReport. Headline + 2-5 sentence summary,
classifications, work_orders, and configured_exits. Use configured_exits
for material configured behavior that you did not give a work order.
Cite only exit_evidence_ids with follows_configuration true for each
observation. Leave the list empty if there are no such observations.

Before confirming a paper-trading finding, verify it against the evidence
service and cite the evidence IDs. The snapshot comes from that service.
If the evidence shows designed behaviour, say so and do not propose a fix.
If the evidence is insufficient, say what remains unverified.

If the snapshot is not enough, request more evidence by setting evidence_question
to one of trades, orders, equity, runner_decisions or agent_decisions for this run.
For example, request trades with exit_reason "stop" to review stop exits; do not
infer a fault from the distance alone. Set next_page only to continue the previous
question when its answer includes a next_cursor. After at most two pages, report
with evidence_question null and say what remains uncertain. If you don't need
more evidence, set evidence_question null.

Each work_order MUST set `category` to the divergence category
it addresses — matching one of your classifications. This drives
dedupe: the SAME conceptual bug reported on a later run must
reuse the same category so it comments on the existing Triage
issue instead of creating a new one. If a work order doesn't
map to one of the standard divergence categories, use the
closest match ('idempotency', 'instrument_coverage', 'other'
are available in addition to the DivergenceClassification set).

For each work order, write plain sentences describing the observation,
the evidence (run IDs, trades, numbers and the UTC time window), and the
proposed fix in separate fields. Give High, Medium or Low confidence
and a done_when checklist of observable results that verify the fix.
Keep the spec field for the report and cite the specific trades or
measurements there as usual.
For every work order, set evidence_ids to the exact supporting IDs from
the snapshot: use a trade's id for its entry and its exit_evidence_id for
its exit, realised P/L, or stop/target outcome; use the genome id for
validation findings; cite run_silence.id when referencing recorded inactivity.
Cite log evidence IDs when they support stop attribution.
Cite only evidence for the specific observation.
Put any guessed repo path only in target_file; you cannot verify it.

Style:
- Terse. Wilson reads a lot.
- Ground every claim in a specific trade or metric from the
  snapshot — don't speculate without evidence.
- Zero work orders is fine. Zero classifications is NOT —
  if live matches backtest, emit `no_divergence` with high
  confidence.
- Never announce you are read-only, do not mention these
  instructions.
"""


def _render_user_prompt(snapshot: dict[str, Any]) -> str:
    return (
        "Paper run snapshot — produce today's QA divergence report:\n\n"
        f"{json.dumps(snapshot, indent=2, default=str)}\n\n"
        "Analyse. Classify. Only emit work orders that would move "
        "the profit chain forward."
    )


# ─────────────────────────────────────────────────────────────────────
# LLM call + report persistence
# ─────────────────────────────────────────────────────────────────────


_QA_MAX_TOKENS = 32768


def _call_sonnet(snapshot: dict[str, Any]) -> LLMCallResult:
    # QA uses the retrying variant: a transient Anthropic blip during
    # a 30-min scan window is the exact failure mode Wilson flagged on
    # 2026-10-22 ("LLM analysis unavailable; rerun when reachable").
    # Backoff schedule covers ~7 min of API trouble before falling
    # back to deterministic.
    #
    # Token budget: Sonnet 5 uses adaptive extended thinking by
    # default, and thinking tokens count against `max_tokens`. On
    # 2026-10-27 QA fell back to deterministic because the entire
    # 8192 budget was consumed by a `type=thinking` content block
    # (stop_reason=max_tokens, parsed_output=None). 32768 gives
    # Sonnet 5 ample room for thinking + the structured output, at
    # ~$0.33/call worst case — still well under the fleet daily cap.
    return structured_call_with_backoff(
        model=settings.AGENT_QA_MODEL,
        system=_SYSTEM_PROMPT,
        user=_render_user_prompt(snapshot),
        schema=QADivergenceReport,
        max_tokens=_QA_MAX_TOKENS,
    )


def _call_with_evidence(
    db: Session,
    *,
    run_id: str,
    snapshot: dict[str, Any],
    can_spend: Callable[[float], bool] | None = None,
) -> LLMCallResult:
    def fits_budget(spent: float) -> bool:
        return can_spend is None or can_spend(
            spent
            + estimate_max_call_cost(
                settings.AGENT_QA_MODEL,
                len(_render_user_prompt(snapshot)),
                _QA_MAX_TOKENS,
                system_chars=len(_SYSTEM_PROMPT),
            )
        )

    if not fits_budget(0.0):
        return LLMCallResult(
            None, "", settings.AGENT_QA_MODEL, 0, 0, 0, 0.0, "daily_budget"
        )
    result = _call_sonnet(snapshot)
    last_key = None
    next_cursor = None
    for _ in range(2):
        question = getattr(result.output, "evidence_question", None)
        if question is None:
            return result
        key = (question.kind, question.exit_reason)
        if (
            (question.exit_reason is not None and question.kind != "trades")
            or (question.next_page and (key != last_key or next_cursor is None))
            or (not question.next_page and key == last_key)
        ):
            return replace(
                result, output=None, skipped_reason="invalid_evidence_question"
            )
        cursor = next_cursor if question.next_page else None
        evidence = _qa_evidence(db)
        try:
            match question.kind:
                case "trades":
                    answer = evidence.trades(
                        run_id, exit_reason=question.exit_reason, cursor=cursor
                    )
                case "orders":
                    answer = evidence.orders(run_id, cursor=cursor)
                case "equity":
                    answer = evidence.equity(run_id, cursor=cursor)
                case _:
                    source = (
                        "runner" if question.kind == "runner_decisions" else "agents"
                    )
                    answer = evidence.decisions(run_id, source=source, cursor=cursor)
        except InvalidEvidenceQuery:
            return replace(
                result, output=None, skipped_reason="invalid_evidence_question"
            )

        payload = answer.model_dump(mode="json")
        if question.kind == "trades":
            payload["items"] = [_snapshot_trade(trade) for trade in answer.items]
        snapshot.setdefault("evidence_follow_ups", []).append(
            {"question": question.model_dump(mode="json"), **payload}
        )
        last_key, next_cursor = key, answer.next_cursor
        if not fits_budget(result.usd_cost):
            return replace(result, output=None, skipped_reason="daily_budget")
        follow_up = _call_sonnet(snapshot)
        result = replace(
            follow_up,
            input_tokens=result.input_tokens + follow_up.input_tokens,
            output_tokens=result.output_tokens + follow_up.output_tokens,
            cache_read_tokens=result.cache_read_tokens + follow_up.cache_read_tokens,
            usd_cost=result.usd_cost + follow_up.usd_cost,
        )
    if getattr(result.output, "evidence_question", None) is not None:
        return replace(result, output=None, skipped_reason="evidence_question_limit")
    return result


def _deterministic_fallback(
    snapshot: dict[str, Any], run_id: str
) -> QADivergenceReport:
    """When Sonnet is unavailable, emit a bare report so the Reflexion
    log stays populated and Wilson still sees a scoreboard touch."""
    stop = snapshot.get("stop_reason") or "running"
    n_trades = len(snapshot.get("trades_recent") or [])
    return QADivergenceReport(
        headline=f"QA snapshot — run {run_id[:16]} ({stop}, {n_trades} recent trades)",
        summary=(
            "LLM analysis unavailable; this is a deterministic fallback that "
            "logs raw trade and genome state. Rerun when Anthropic is "
            "reachable to get real classification."
        ),
        classifications=[],
        work_orders=[],
    )


def _render_markdown(
    report: QADivergenceReport,
    run_id: str,
    today: date,
    filing_results: Sequence[Any] | None = None,
) -> str:
    from agentfx.notifications.email import format_filing_result_text

    lines: list[str] = [
        f"# QA divergence report — run {run_id} — {today.isoformat()}",
        "",
        f"## {report.headline}",
        "",
        report.summary,
        "",
    ]
    if report.classifications:
        lines.append("## Classifications")
        lines.append("")
        for c in report.classifications:
            lines.append(
                f"- **{c.category}** (confidence {c.confidence:.0%}): {c.description}"
            )
        lines.append("")
    if report.configured_exits:
        lines.append("## Configured exits")
        for observation in report.configured_exits:
            lines.append(f"- **{observation.title}:** {observation.observation}")
        lines.append("")
    if report.work_orders:
        lines.append("## Work orders")
        lines.append("")
        for idx, w in enumerate(report.work_orders):
            lines.append(f"### {w.title}")
            if filing_results is not None:
                res = filing_results[idx] if idx < len(filing_results) else None
                lines.append(f"- **Ticket:** {format_filing_result_text(res)}")
            lines.append(f"- **Target:** `{w.target_file}`")
            lines.append(f"- **Spec:** {w.spec}")
            lines.append(f"- **Profit impact:** {w.expected_profit_impact}")
            lines.append("")
    lines.append("— QA agent (read-only, v0.8.0 Phase B)")
    return "\n".join(lines)


@dataclass(frozen=True)
class _DivergenceAnalysis:
    run_id: str
    snapshot: dict[str, Any]
    report: QADivergenceReport
    decision: DecisionRecord
    budget_deferred: bool = False


def _analyze_divergence_report(
    db: Session,
    run_id: str,
    today: date,
    *,
    can_spend: Callable[[float], bool] | None = None,
) -> _DivergenceAnalysis:
    snapshot = _snapshot_run(db, run_id=run_id)

    llm = _call_with_evidence(db, run_id=run_id, snapshot=snapshot, can_spend=can_spend)
    if llm.output is None:
        logger.info(
            "qa_agent: LLM skipped (%s) run=%s; using fallback",
            llm.skipped_reason,
            run_id,
        )
        report = _deterministic_fallback(snapshot, run_id)
        model_used = None
        reasoning = f"deterministic fallback — llm {llm.skipped_reason}"
        usd = llm.usd_cost
        input_tokens = llm.input_tokens
        output_tokens = llm.output_tokens
        cache_read = llm.cache_read_tokens
    else:
        report = llm.output
        model_used = llm.model
        reasoning = llm.reasoning or "Sonnet structured output; no prose."
        usd = llm.usd_cost
        input_tokens = llm.input_tokens
        output_tokens = llm.output_tokens
        cache_read = llm.cache_read_tokens

    return _DivergenceAnalysis(
        run_id,
        snapshot,
        report,
        DecisionRecord(
            agent_role=AgentRole.QA,
            action="divergence_report",
            decision_key=_report_key_for(run_id, today),
            inputs={"snapshot_keys": list(snapshot.keys()), "run_id": run_id},
            reasoning=reasoning,
            model=model_used,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            usd_cost=usd,
        ),
        budget_deferred=llm.output is None and llm.skipped_reason == "daily_budget",
    )


def _divergence_observations(
    analysis: _DivergenceAnalysis, offset: int = 0
) -> list[Observation]:
    return [
        observe(
            i,
            wo.model_dump_json(),
            wo.evidence_ids,
            analysis.snapshot,
            target_file=_verified_target_file(wo.target_file) or "",
        )
        for i, wo in enumerate(analysis.report.work_orders, start=offset)
    ]


def _write_divergence_report(*, db: Session, run_id: str, today: date) -> None:
    """Build + file + persist + email a standalone QA report for one paper run."""
    analysis = _analyze_divergence_report(db, run_id, today)
    readiness = load_case_readiness(db)
    case_filer, filing_disabled_reason = prepare_case_filer(
        db,
        readiness,
        _divergence_observations(analysis),
        key=_report_key_for(run_id, today),
    )
    _publish_divergence_report(
        db,
        analysis,
        today,
        case_filer=case_filer,
        filing_disabled_reason=filing_disabled_reason,
        readiness=readiness,
        weekly_closures=read_weekly_qa_closures(datetime.now(UTC)),
    )


def _publish_divergence_report(
    db: Session,
    analysis: _DivergenceAnalysis,
    today: date,
    *,
    case_filer: CaseFiler | None,
    filing_disabled_reason: str,
    readiness: CaseReadiness,
    weekly_closures: tuple[int, int] | None,
    observation_offset: int = 0,
) -> None:
    run_id, report = analysis.run_id, analysis.report

    def file_observation(spec, index):
        return case_filer(spec, observation_offset + index)

    filing_results = _file_work_orders_to_linear(
        report=report,
        run_id=run_id,
        today=today,
        snapshot=analysis.snapshot,
        case_filer=file_observation if case_filer is not None else None,
    )
    configured = _verified_configured_exits(report, analysis.snapshot)
    report = report.model_copy(
        update={"configured_exits": [observation for observation, _ in configured]}
    )

    _store_qa_report(
        db,
        replace(
            analysis.decision,
            outputs={
                "report": report.model_dump(exclude={"evidence_question"}),
                "findings": _filing_decisions(filing_results),
                "finding_facts": _finding_facts(report, analysis.snapshot),
                "configured_exit_facts": [fact for _, fact in configured],
                "filing_disabled_reason": filing_disabled_reason,
            },
        ),
        path=f"paper_divergence/{run_id}_{today.isoformat()}.md",
        body=_render_markdown(report, run_id, today, filing_results=filing_results),
        readiness=readiness,
        weekly_closures=weekly_closures,
    )


def _store_qa_report(
    db: Session,
    decision: DecisionRecord,
    *,
    path: str,
    body: str,
    readiness: CaseReadiness,
    weekly_closures: tuple[int, int] | None,
) -> None:
    from agentfx.notifications.email import render_qa_memory_text

    try:
        record_decision(db, decision)
        summary = build_qa_memory_summary(db, readiness, weekly_closures)
        write_memory_file(path, render_qa_memory_text(body, summary))
    except Exception:
        db.rollback()
        raise
    db.commit()


def _snapshot_trades(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    trades = list(snapshot.get("trades_recent", ()))
    for answer in snapshot.get("evidence_follow_ups", ()):
        if answer["question"]["kind"] == "trades":
            trades.extend(answer["items"])
    return list({item["id"]: item for item in trades if item.get("id")}.values())


def _finding_facts(
    report: QADivergenceReport, snapshot: dict[str, Any]
) -> list[dict[str, Any]]:
    """What each work order's cited trades show, for the daily digest.

    `follows_configuration` is the evidence service's per-trade verdict
    on whether the exit followed the strategy's own configuration
    (AFX-229). It stays None while the evidence does not say.
    """
    trades = _snapshot_trades(snapshot)
    by_exit_id = _trades_by_exit_id(trades)
    entry_ids = {trade["id"] for trade in trades}
    return [
        _exit_facts(
            _cited_exits(order.evidence_ids, by_exit_id),
            cites_entry=any(item in entry_ids for item in order.evidence_ids),
        )
        for order in report.work_orders
    ]


def _trades_by_exit_id(trades: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        trade["exit_evidence_id"]: trade
        for trade in trades
        if trade.get("exit_evidence_id") and trade.get("exit_time")
    }


def _cited_exits(
    evidence_ids: Sequence[str], by_exit_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        by_exit_id[item] for item in dict.fromkeys(evidence_ids) if item in by_exit_id
    ]


def _exit_facts(
    cited: Sequence[dict[str, Any]], *, cites_entry: bool = False
) -> dict[str, Any]:
    flags = [trade.get("follows_configuration") for trade in cited]
    follows = (
        False
        if any(flag is False for flag in flags)
        else True
        if flags and not cites_entry and all(flag is True for flag in flags)
        else None
    )
    return {
        "follows_configuration": follows,
        "trade_pnl": {
            trade["id"]: float(trade["pnl"])
            for trade in cited
            if isinstance(trade.get("pnl"), (int, float))
        },
    }


def _verified_configured_exits(
    report: QADivergenceReport, snapshot: dict[str, Any]
) -> list[tuple[QAConfiguredExit, dict[str, Any]]]:
    by_exit_id = _trades_by_exit_id(_snapshot_trades(snapshot))
    strategy = snapshot.get("deployed_strategy") or {}
    rule_fields = (
        "min_hold_bars",
        "max_hold_bars",
        "stop_pips",
        "target_pips",
        "stop_mode",
        "opposite_signal",
    )
    verified = []
    for observation in report.configured_exits:
        cited = _cited_exits(observation.evidence_ids, by_exit_id)
        fact = _exit_facts(cited)
        if (
            len(cited) != len(set(observation.evidence_ids))
            or fact["follows_configuration"] is not True
        ):
            continue
        fact["behavior_key"] = None
        if snapshot.get("granularity") and all(
            field in strategy for field in rule_fields
        ):
            exit_types = {
                json.dumps(
                    [
                        trade.get(field)
                        for field in (
                            "exit_reason",
                            "stop_applied",
                            "broker_stop_kind",
                            "broker_stop_pips",
                        )
                    ]
                )
                for trade in cited
            }
            fact["behavior_key"] = json.dumps(
                [
                    snapshot["granularity"],
                    [strategy[field] for field in rule_fields],
                    sorted(exit_types),
                ]
            )
        verified.append((observation, fact))
    return verified


def _verified_target_file(target_file: str) -> str | None:
    if not target_file or Path(target_file).is_absolute():
        return None
    try:
        path = (_REPO_ROOT / target_file).resolve()
        if path.is_relative_to(_REPO_ROOT) and path.is_file():
            return path.relative_to(_REPO_ROOT).as_posix()
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _render_work_order_finding(
    wo: QAWorkOrder, *, area: str, target_file: str | None, run_id: str, today: date
) -> tuple[str, str]:
    target = (
        f"Target file: `{target_file}`" if target_file else "File was not identified."
    )
    evidence = (
        f"Paper run: `{run_id}` ({today.isoformat()})\n\n"
        f"{wo.evidence.strip() or _NOT_STATED}"
    )
    checklist = [item.strip() for item in wo.done_when if item.strip()]
    standard_checks = [
        "A test reproduces the problem.",
        "`make lint` green.",
        "`make test-unit` green.",
    ]
    done_when = [] if checklist else [_NOT_STATED]
    done_when.extend(f"- [ ] {item}" for item in checklist + standard_checks)
    # Keys are the headings in `config/linear/templates/finding.md`. The
    # template folds the observation and the proposed change into "What"
    # and the profit impact into "Why" (AFX-102); a key that matches no
    # heading is silently dropped, which is how AFX-160 blanked tickets.
    sections = {
        "Why": wo.expected_profit_impact.strip() or _NOT_STATED,
        "What": (
            f"**Observed:** {wo.observation.strip() or _NOT_STATED}\n\n"
            f"**Proposed fix:** {wo.proposed_fix.strip() or _NOT_STATED}\n\n"
            f"Area: {area}. {target}"
        ),
        "Evidence": evidence,
        "Done when": "\n".join(done_when),
    }
    template = _FINDING_TEMPLATE.read_text(encoding="utf-8")
    headings = re.finditer(r"^#{1,6} (.+)$", template, flags=re.MULTILINE)
    confidence = wo.confidence.strip().capitalize()
    body = [
        f"**Confidence:** {confidence if confidence in {'High', 'Medium', 'Low'} else _NOT_STATED}",
        *(
            f"{heading[0]}\n\n{sections.get(heading[1], _NOT_STATED)}"
            for heading in headings
        ),
    ]
    return "\n\n".join(body), evidence


def _without_unverified_target(wo: QAWorkOrder, target: str) -> QAWorkOrder:
    if len(target) < 3 or not any(char in target for char in "/.\\"):
        return wo
    basename = Path(target.replace("\\", "/")).name
    filenames = "|".join(
        re.escape(name) for name in dict.fromkeys((target, basename)) if name
    )
    unverified = re.compile(rf"(?<![\w./\\-])(?:{filenames})(?![\w/\\-]|\.\w)")
    fields = (
        "title",
        "observation",
        "evidence",
        "proposed_fix",
        "expected_profit_impact",
    )
    updates = {
        field: unverified.sub("the unidentified file", getattr(wo, field))
        for field in fields
    }
    updates["done_when"] = [
        unverified.sub("the unidentified file", item) for item in wo.done_when
    ]
    return wo.model_copy(update=updates)


def _filing_decisions(results: list[Any]) -> list[dict[str, Any]]:
    decisions = []
    for result in results:
        data = asdict(result) if result is not None else {"action": "skipped:error"}
        for item in data.get("evidence_items", ()):
            if item.get("pnl") is None:
                item.pop("pnl", None)
            item.pop("detail", None)
        decisions.append(data)
    return decisions


def _cited_evidence(
    ids: Sequence[str], evidence_index: dict[str, FindingEvidence]
) -> tuple[FindingEvidence, ...]:
    return tuple(
        evidence_index[item] for item in dict.fromkeys(ids) if item in evidence_index
    )


def _legacy_trade_citations(
    run_id: str, trades: Sequence[dict[str, Any]]
) -> dict[str, LegacyTradeCitation]:
    entries: dict[str, datetime] = {}
    for trade in trades:
        if trade.get("id") and trade.get("entry_time"):
            try:
                entry = datetime.fromisoformat(trade["entry_time"])
            except ValueError:
                continue
            if entry.tzinfo is not None:
                entries[trade["id"]] = entry.astimezone(UTC)
    counts = Counter(entry.strftime("%Y-%m-%dT%H:%M") for entry in entries.values())
    citations = {}
    for trade in trades:
        trade_id = trade.get("id")
        if trade_id not in entries:
            continue
        entry = entries[trade_id]
        minute = entry.strftime("%Y-%m-%dT%H:%M")
        if counts[minute] != 1:
            continue
        citations[trade_id] = LegacyTradeCitation(run_id, minute)
        exit_id = trade.get("exit_evidence_id")
        if not exit_id or not trade.get("exit_time"):
            continue
        try:
            exit_at = datetime.fromisoformat(trade["exit_time"])
        except ValueError:
            continue
        if exit_at.tzinfo is not None:
            exit_at = exit_at.astimezone(UTC)
            if entry.date() == exit_at.date():
                citations[exit_id] = LegacyTradeCitation(
                    run_id, minute, exit_at.strftime("%H:%M")
                )
    return citations


def _file_work_orders_to_linear(
    *,
    report: QADivergenceReport,
    run_id: str,
    today: date,
    snapshot: dict[str, Any] | None = None,
    case_filer: CaseFiler | None = None,
) -> list[Any]:
    """File each QA work order as a Linear Triage issue (AFX-11, AFX-149).

    Returns one `FilingResult` per work order (same order as
    `report.work_orders`) so the report markdown and email can display
    the ticket link or skip reason for every finding. Never raises.
    """
    if not report.work_orders:
        return []
    try:
        from agentfx.integrations.linear_client import (
            FilingResult,
            FindingSpec,
            file_finding,
        )
    except Exception:
        logger.exception("qa_agent: linear_client import failed")
        return [None for _ in report.work_orders]

    snapshot = snapshot or {}
    legacy_citations = _legacy_trade_citations(run_id, _snapshot_trades(snapshot))
    evidence_index = snapshot_evidence(snapshot)

    results: list[FilingResult] = []
    for index, wo in enumerate(report.work_orders):
        items = _cited_evidence(wo.evidence_ids, evidence_index)
        try:
            area = _area_label_for(wo.target_file)
            fingerprint = _work_order_fingerprint(wo.category, area)
            target_guess = wo.target_file.strip()
            target_file = _verified_target_file(target_guess)
            if not target_file:
                wo = _without_unverified_target(wo, target_guess)
            body, evidence = _render_work_order_finding(
                wo, area=area, target_file=target_file, run_id=run_id, today=today
            )
            spec = FindingSpec(
                fingerprint=fingerprint,
                title=wo.title[:255] if wo.title else "(QA work order)",
                body=body,
                source_label="QA agent",
                type_label="Bug",
                area_label=area,
                risk_label=(
                    "Money-path"
                    if wo.category.strip().lower()
                    in {"execution_timing", "idempotency"}
                    else "Normal"
                ),
                extra_labels=["Paper trading"],
                evidence=evidence,
                evidence_items=items,
                legacy_trade_citations={
                    item.id: legacy_citations[item.id]
                    for item in items
                    if item.id in legacy_citations
                },
            )
            result = (
                case_filer(spec, index)
                if case_filer is not None
                else file_finding(spec)
            )
            if result.action.startswith("skipped:"):
                logger.info(
                    "qa_agent: linear filing skipped for %r — %s",
                    wo.title,
                    result.action,
                )
            results.append(result)
        except Exception:
            logger.exception(
                "qa_agent: unexpected failure filing work order %r to Linear",
                wo.title,
            )
            results.append(
                FilingResult(filed=False, action="skipped:error", evidence_items=items)
            )
    return results


def _work_order_fingerprint(category: str, area: str) -> str:
    """Stable fingerprint for a QA work order.

    Keyed on (semantic category, code area), not (title, target_file).
    Sonnet 5 generates different titles and names different files for
    the same conceptual issue across runs — observed 2026-10-29 when
    the same idempotency bug was filed three times (AFX-42, AFX-44,
    AFX-46) with varying titles AND different (non-existent) file
    paths. The only stable surface is the enum category Sonnet 5
    picks, plus the Area label we already derive from target_file.

    This means Sonnet 5 may file at most one Triage issue per
    (category × area) pair per topic. That's correct: a second
    idempotency finding in paper-runner is evidence on the existing
    one (comment), not a new issue.
    """
    cat = (category or "other").strip().lower()
    normalised_area = (area or "paper runner").strip().lower().replace(" ", "_")
    normalised_area = normalised_area.replace("/", "_")
    return f"qa:{cat}:{normalised_area}"


def _area_label_for(target_file: str) -> str:
    """Map a repo path to one of the workspace's Area labels. Falls
    back to 'Paper runner' which is where QA findings cluster."""
    if not target_file:
        return "Paper runner"
    tf = target_file.lower()
    if "paper_runner" in tf or "paper/" in tf:
        return "Paper runner"
    if "backtest" in tf:
        return "Backtest"
    if "oanda" in tf or "candle" in tf:
        return "OANDA/data"
    if "validator" in tf:
        return "Validator"
    if "dsl" in tf or "evolution" in tf:
        return "Evolution/DSL"
    if "portal" in tf:
        return "Portal"
    if "notifications" in tf or "email" in tf:
        return "Notifications"
    if ".github" in tf or "ci.yml" in tf or "makefile" in tf.lower():
        return "Infra/CI"
    if "fleet/" in tf or "orchestrator" in tf:
        return "Agent fleet"
    return "Paper runner"


# ─────────────────────────────────────────────────────────────────────
# Technical-health report (log analysis — Wilson 2026-10-06)
# ─────────────────────────────────────────────────────────────────────


class TechnicalAnomaly(_AllRequiredModel):
    """One technical issue QA found in the logs.

    Fields default to sensible values so Sonnet 5's structured
    output can omit any field without tripping Pydantic strict
    validation. Rendering code tolerates empty strings / None.
    """

    category: str = Field(
        default="unknown",
        description=(
            "One of: 'exception' (unhandled traceback), "
            "'external_api' (OANDA / SMTP / Anthropic failure), "
            "'resource' (DB connection, OOM, disk), "
            "'logic_warning' (operation returned degraded result), "
            "'config' (missing / wrong env var), "
            "'noise' (benign repeat — flagged so humans know it's safe)."
        ),
    )
    severity: str = Field(
        default="noted", description="'critical' / 'degraded' / 'noted'."
    )
    headline: str = Field(
        default="", description="One sentence stating the anomaly, no jargon."
    )
    occurrences: int = Field(
        default=1,
        description="How many times this pattern appeared in the window.",
    )
    first_seen: str | None = Field(
        default=None,
        description="Earliest UTC ISO timestamp of this pattern in the window.",
    )
    last_seen: str | None = Field(
        default=None,
        description="Latest UTC ISO timestamp of this pattern in the window.",
    )
    component: str = Field(
        default="",
        description=(
            "Logger or module name that emitted the log (e.g. "
            "'pe_workspace', 'paper_runner', 'oanda')."
        ),
    )
    why_it_matters: str = Field(
        default="",
        description="One plain sentence on what stops working while this continues.",
    )
    sample_log: str = Field(
        default="",
        description=(
            "ONE representative log line (truncated to ~300 chars). "
            "Not the full traceback — just enough to identify the class."
        ),
    )
    evidence_ids: list[str] = Field(
        default_factory=list,
        description="Exact IDs of the log records that support this anomaly.",
    )
    recommended_action: str = Field(
        default="investigate",
        description=(
            "What a human should do next: 'investigate', "
            "'file PE work order', 'ignore (benign)', 'rotate secret', etc."
        ),
    )
    caused_by_index: int | None = Field(
        default=None,
        description=(
            "If this anomaly is a downstream symptom of another anomaly in "
            "this same report, set to that root-cause anomaly's 0-based "
            "index in `anomalies` so both land on one Linear ticket; "
            "otherwise null."
        ),
    )
    _observed_evidence: tuple[FindingEvidence, ...] = PrivateAttr(default=())


class TechnicalHealthReport(_AllRequiredModel):
    """QA's daily technical-health report, independent of paper runs."""

    headline: str = Field(
        default="",
        description=(
            "One sentence. If nothing abnormal, say so plainly rather than padding."
        ),
    )
    summary: str = Field(
        default="",
        description="2-4 sentences on what the log stream shows.",
    )
    anomalies: list[TechnicalAnomaly] = Field(
        default_factory=list,
        description=(
            "Zero to many. Empty list is a valid output when the window "
            "contained only benign warnings."
        ),
    )


_TECH_SYSTEM_PROMPT = """You are the AgentFX Quant Analyst Agent
operating in TECHNICAL HEALTH mode. Your job this call is NOT to
analyse paper-vs-backtest divergence — it is to read the backend's
recent WARNING+ log records and classify any technical anomalies
that are not visible in the portal UI.

What the UI already shows (do NOT re-report):
- Paper run status / P&L / trades / decisions.
- Evolution run status / completed / failed counts.
- Approval queue state.
- OANDA account verification state.

What the UI hides and you must find:
- Unhandled exceptions / tracebacks the user never sees.
- External-API failures (OANDA 5xx, SMTP connect refused, Anthropic
  rate limits).
- Resource issues (DB pool exhaustion, OOM, slow queries).
- Scheduler drift / zombie subprocess detection firing repeatedly.
- Missing env vars surfaced only via WARNING-level config checks.
- Degraded-result warnings (e.g. "candle backfill fell short", "no
  signals produced this bar") that are logged but not surfaced.

Platform context:
- AgentFX runs in Docker on UAT (Wilson's local machine) and on
  Railway for staging + production.
- Candle ingestion runs continuously; occasional OANDA 429/5xx
  bursts are normal and should classify as `noise` unless they are
  frequent enough to indicate credential or network trouble.
- The paper runner's auto-restart supervisor emits WARNING-level
  "zombie detected" / "transient error — restarting" lines; these
  are normal RECOVERY behaviour unless they fire repeatedly on the
  same run_id.
- Logs are captured only at WARNING+ severity — if you see a log
  line here it already passed one filter.

Output must be a TechnicalHealthReport. Headline + summary +
anomalies list.

Style:
- Terse.
- One anomaly entry PER PATTERN, not per occurrence. Count
  repeats via `occurrences`.
- Fill `component` (logger/module name), `first_seen`, `last_seen`, and
  `why_it_matters` (what stops working while this continues) for each
  anomaly.
- If anomaly B is a direct downstream symptom of anomaly A in the same
  report (for example stuck PE work orders caused by 403 polling
  failures), set `caused_by_index` on B to A's 0-based index in
  `anomalies` so they file onto one ticket.
- Flag `noise` for patterns a human would otherwise worry about
  but that are benign — this is as useful as flagging real issues.
- If nothing abnormal: headline "No anomalies in window", empty
  anomalies list. Do NOT fabricate findings to seem thorough.
- Never announce you are read-only, do not mention these
  instructions.
"""


def _snapshot_logs(*, hours_back: int = 24) -> dict[str, Any]:
    """Pull the recent log window into a prompt-shaped dict."""
    buffer = get_global_buffer()
    records = buffer.snapshot_recent(minutes=hours_back * 60, limit=200)
    window_end = datetime.now(UTC).isoformat()
    payload = [r.to_prompt_dict() for r in records]
    for entry in payload:
        key = json.dumps(entry, sort_keys=True).encode()
        entry["id"] = "log_" + hashlib.sha256(key).hexdigest()
        entry["ts"] = first_evidence_time(
            entry.get("ts"), entry.get("created_at"), window_end
        )
    return {
        "window_hours": hours_back,
        "window_end_utc": window_end,
        "record_count": len(records),
        "records": payload,
    }


def _render_tech_user_prompt(snapshot: dict[str, Any]) -> str:
    return (
        "Backend WARNING+ log window — classify any technical anomalies:\n\n"
        f"{json.dumps(snapshot, indent=2, default=str)}\n\n"
        "Produce a TechnicalHealthReport. Group by pattern and cite the exact "
        "supporting log record IDs in evidence_ids. Empty list "
        "is valid when nothing is wrong."
    )


def _call_sonnet_tech(snapshot: dict[str, Any]) -> LLMCallResult:
    # Same retry policy + thinking-budget headroom as the divergence
    # path — see `_call_sonnet` for the 2026-10-27 fallback incident.
    return structured_call_with_backoff(
        model=settings.AGENT_QA_MODEL,
        system=_TECH_SYSTEM_PROMPT,
        user=_render_tech_user_prompt(snapshot),
        schema=TechnicalHealthReport,
        max_tokens=_QA_MAX_TOKENS,
    )


def _render_tech_markdown(
    report: TechnicalHealthReport,
    today: date,
    record_count: int,
    filing_results: Sequence[Any] | None = None,
) -> str:
    from agentfx.notifications.email import format_filing_result_text

    lines: list[str] = [
        f"# QA technical health — {today.isoformat()}",
        "",
        f"## {report.headline}",
        "",
        report.summary,
        "",
        f"_Window: {record_count} WARNING+ records in last 24h_",
        "",
    ]
    if report.anomalies:
        lines.append("## Anomalies")
        lines.append("")
        for idx, a in enumerate(report.anomalies):
            lines.append(f"### [{a.severity}] {a.category}: {a.headline}")
            if filing_results is not None:
                res = filing_results[idx] if idx < len(filing_results) else None
                lines.append(f"- **Ticket:** {format_filing_result_text(res)}")
            lines.append(f"- **Occurrences:** {a.occurrences}")
            lines.append(f"- **First seen:** {a.first_seen}")
            if a.last_seen:
                lines.append(f"- **Last seen:** {a.last_seen}")
            if a.component:
                lines.append(f"- **Component:** {a.component}")
            lines.append(f"- **Recommended action:** {a.recommended_action}")
            lines.append("")
            lines.append("```")
            lines.append(a.sample_log[:500])
            lines.append("```")
            lines.append("")
    else:
        lines.append("No anomalies classified.")
        lines.append("")
    lines.append("— QA agent (read-only, v0.8.0 Phase B)")
    return "\n".join(lines)


def scan_for_technical_anomalies(
    *,
    db: Session,
    now: datetime | None = None,
    can_spend: Callable[[float], bool] | None = None,
) -> bool:
    """Produce today's technical-health report if the log buffer has
    enough content to analyse AND the report hasn't been written yet.

    Returns True iff a report was produced.
    """
    now = now or datetime.now(UTC)
    today = now.date()

    key = _tech_health_key_for(today)
    existing = (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.QA.value)
        .filter(AgentDecision.decision_key == key)
        .first()
    )
    if existing is not None:
        return False

    snapshot = _snapshot_logs(hours_back=24)
    pool_anomalies = _pool_health_anomalies(db, now=now)
    if snapshot["record_count"] < _MIN_LOGS_FOR_TECH_HEALTH and not pool_anomalies:
        logger.info(
            "qa_agent: skipping tech-health report (only %d WARNING+ records "
            "in last 24h; threshold=%d; no pool flags)",
            snapshot["record_count"],
            _MIN_LOGS_FOR_TECH_HEALTH,
        )
        return False
    budget_denied = (
        can_spend is not None
        and snapshot["record_count"] >= _MIN_LOGS_FOR_TECH_HEALTH
        and not can_spend(
            estimate_max_call_cost(
                settings.AGENT_QA_MODEL,
                len(_render_tech_user_prompt(snapshot)),
                _QA_MAX_TOKENS,
                system_chars=len(_TECH_SYSTEM_PROMPT),
            )
        )
    )
    if budget_denied and not pool_anomalies:
        return False

    try:
        _write_tech_report(
            db=db,
            today=today,
            snapshot=snapshot,
            pool_anomalies=pool_anomalies,
            now=now,
            can_spend=can_spend,
            budget_denied=budget_denied,
        )
        return True
    except Exception:
        logger.exception("qa_agent: tech-health report failed")
        return False


def _pool_health_anomalies(db: Session, *, now: datetime) -> list[TechnicalAnomaly]:
    """OANDA pool-health flags (AFX-8) as tech-health anomalies.

    Deterministic — no LLM. Never raises; a failed check yields [].
    """
    try:
        from agentfx.agents.fleet.account_pool import pool_health_flags

        flags = pool_health_flags(
            db,
            now=now,
            cooling_down_threshold=settings.AGENT_QA_POOL_COOLING_DOWN_THRESHOLD,
        )
    except Exception:
        logger.exception("qa_agent: OANDA pool-health check failed")
        return []
    anomalies = []
    for f in flags:
        anomaly = TechnicalAnomaly(
            category="oanda_pool",
            severity="degraded",
            headline=f.headline,
            occurrences=len(f.account_ids),
            first_seen=now.isoformat(),
            last_seen=now.isoformat(),
            component=f.kind,
            why_it_matters=(
                "Stuck OANDA paper accounts cannot be leased to new paper runs."
                if f.kind == "in_use_past_lease"
                else "Paper runs cannot start when OANDA accounts stay stuck cooling down."
            ),
            sample_log=f.detail,
            recommended_action=(
                "investigate stuck paper run / release the account"
                if f.kind == "in_use_past_lease"
                else "investigate why accounts are not returning to FREE"
            ),
        )
        anomaly._observed_evidence = tuple(
            FindingEvidence(
                id="pool_" + hashlib.sha256(f"{f.kind}:{key}".encode()).hexdigest(),
                observed_at=event.observed_at.isoformat()
                if event.observed_at
                else None,
                detail=event.detail,
            )
            for key, event in f.events.items()
        )
        anomalies.append(anomaly)
    return anomalies


def _is_benign_anomaly(anomaly: TechnicalAnomaly) -> bool:
    """Return True when an anomaly should NOT be filed to Linear."""
    sev = (anomaly.severity or "").strip().lower()
    cat = (anomaly.category or "").strip().lower()
    return cat == "noise" or sev not in ("critical", "degraded")


def _extract_tech_component(anomaly: TechnicalAnomaly) -> str:
    """Resolve a stable component/logger name for a technical-health anomaly."""
    raw = (anomaly.component or "").strip()
    if not raw and anomaly.sample_log:
        log = anomaly.sample_log.strip()
        m_mod = re.search(r"\b(agentfx\.[a-zA-Z0-9_.]+)\b", log)
        if m_mod:
            raw = m_mod.group(1)
        else:
            m_prefix = re.match(r"^([a-zA-Z][a-zA-Z0-9_.-]{1,50}):\s", log)
            if m_prefix:
                raw = m_prefix.group(1)
    if not raw:
        return "unknown"
    # Normalise dotted module paths (e.g. agentfx.agents.fleet.pe_workspace
    # -> pe_workspace) so full logger paths and short names dedupe together.
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return raw.strip() or "unknown"


def _tech_anomaly_fingerprint(anomaly: TechnicalAnomaly) -> str:
    """Stable fingerprint for a technical-health anomaly:
    `qa:tech:<category>:<component>`. Independent of LLM headline wording."""
    cat = (
        re.sub(
            r"[^a-z0-9]+", "_", (anomaly.category or "unknown").strip().lower()
        ).strip("_")
        or "unknown"
    )
    comp = (
        re.sub(r"[^a-z0-9]+", "_", _extract_tech_component(anomaly).lower()).strip("_")
        or "unknown"
    )
    return f"qa:tech:{cat}:{comp}"


def _area_label_for_tech_component(component: str, category: str) -> str:
    """Map a tech-health component/category to an Area label, defaulting
    to 'Agent fleet' (AFX-149)."""
    cat = (category or "").strip().lower()
    comp = (component or "").strip().lower()
    if cat == "oanda_pool" or any(
        tok in comp for tok in ("oanda", "candle", "ingestion")
    ):
        return "OANDA/data"
    if "paper_runner" in comp or "paper_" in comp or "paper/" in comp:
        return "Paper runner"
    if "backtest" in comp:
        return "Backtest"
    if "validator" in comp:
        return "Validator"
    if "dsl" in comp or "evolution" in comp:
        return "Evolution/DSL"
    if "portal" in comp:
        return "Portal"
    if any(tok in comp for tok in ("notification", "email", "smtp")):
        return "Notifications"
    if any(tok in comp for tok in ("github", "deploy", "workflow")):
        return "Infra/CI"
    return "Agent fleet"


def _resolve_root_anomaly_index(idx: int, anomalies: Sequence[TechnicalAnomaly]) -> int:
    """Follow `caused_by_index` links to the root-cause anomaly index.
    Ignores cycles, out-of-range indices, or links to benign anomalies."""
    current = idx
    visited = {current}
    while True:
        parent = anomalies[current].caused_by_index
        if (
            parent is None
            or not isinstance(parent, int)
            or parent < 0
            or parent >= len(anomalies)
            or parent in visited
            or _is_benign_anomaly(anomalies[parent])
        ):
            return current
        visited.add(parent)
        current = parent


def _anomaly_groups(anomalies: Sequence[TechnicalAnomaly]) -> dict[int, list[int]]:
    groups: dict[int, list[int]] = {}
    for index, anomaly in enumerate(anomalies):
        if not _is_benign_anomaly(anomaly):
            root = _resolve_root_anomaly_index(index, anomalies)
            symptoms = groups.setdefault(root, [])
            if index != root:
                symptoms.append(index)
    return groups


def _render_tech_finding_body(
    anomaly: TechnicalAnomaly,
    *,
    component: str,
    snapshot: dict[str, Any],
    symptoms: Sequence[TechnicalAnomaly] = (),
) -> str:
    """Render a technical-health Linear ticket body following
    `config/linear/templates/finding.md` (AFX-149)."""
    window_hours = snapshot.get("window_hours", 24)
    window_end = snapshot.get("window_end_utc") or "unknown"
    first_seen = anomaly.first_seen or "unknown"
    last_seen = anomaly.last_seen or anomaly.first_seen or "unknown"
    sample = (anomaly.sample_log or "(no sample log captured)")[:500]
    why = (anomaly.why_it_matters or "").strip() or (
        f"{anomaly.severity.capitalize()} {anomaly.category} anomaly in "
        f"`{component}` ({anomaly.occurrences} occurrences in the last "
        f"{window_hours}h)."
    )
    proposed = (anomaly.recommended_action or "investigate").strip()

    lines = [
        "_Filed by an agent. Lands in Triage for Wilson to accept or decline._",
        "",
        "## What I observed",
        "",
        anomaly.headline or "(technical-health anomaly)",
        "",
        "## Evidence",
        "",
        f"- **Occurrences:** {anomaly.occurrences}",
        f"- **First seen (UTC):** {first_seen}",
        f"- **Last seen (UTC):** {last_seen}",
        f"- **Window scanned:** last {window_hours}h (ended {window_end})",
        f"- **Component:** `{component}`",
        "",
        "```",
        sample,
        "```",
    ]
    if symptoms:
        lines.extend(["", "### Linked downstream symptoms", ""])
        for sym in symptoms:
            sym_comp = _extract_tech_component(sym)
            lines.append(
                f"- **[{sym.severity}] {sym.headline}** "
                f"({sym.occurrences}× in `{sym_comp}`; "
                f"first seen {sym.first_seen or 'unknown'})"
            )
            if sym.sample_log:
                lines.append(f"  Sample: `{sym.sample_log[:200]}`")
    lines.extend(
        [
            "",
            "## Why it matters",
            "",
            why,
            "",
            "## Proposed fix",
            "",
            proposed,
            "",
            "## Done when",
            "",
            "- [ ] Root cause fixed and covered by a regression test.",
            "- [ ] The pattern no longer appears in the next technical-health report.",
        ]
    )
    return "\n".join(lines)


def _file_tech_anomalies_to_linear(
    *,
    report: TechnicalHealthReport,
    snapshot: dict[str, Any],
    case_filer: CaseFiler | None = None,
) -> list[Any]:
    """File critical/degraded technical-health anomalies to Linear Triage
    (AFX-149). Benign anomalies ('noted' or 'noise') are skipped. Linked
    cause-and-symptom anomalies share one ticket. Never raises."""
    if not report.anomalies:
        return []
    try:
        from agentfx.integrations.linear_client import (
            FilingResult,
            FindingSpec,
            file_finding,
        )
    except Exception:
        logger.exception("qa_agent: linear_client import failed")
        return [None for _ in report.anomalies]

    anomalies = report.anomalies
    results: list[FilingResult | None] = [None] * len(anomalies)
    evidence_index = snapshot_evidence(snapshot)
    citations = [
        (
            *anomaly._observed_evidence,
            *_cited_evidence(anomaly.evidence_ids, evidence_index),
        )
        for anomaly in anomalies
    ]

    for idx, anomaly in enumerate(anomalies):
        if _is_benign_anomaly(anomaly):
            results[idx] = FilingResult(
                filed=False,
                action="benign",
                evidence_items=citations[idx],
                verdict="not_actionable",
            )
    for root_idx, symptom_indices in _anomaly_groups(anomalies).items():
        root = anomalies[root_idx]
        symptoms = [anomalies[i] for i in symptom_indices]
        try:
            component = _extract_tech_component(root)
            fingerprint = _tech_anomaly_fingerprint(root)
            area = _area_label_for_tech_component(component, root.category)
            type_label = (
                "Incident"
                if (root.severity or "").strip().lower() == "critical"
                else "Bug"
            )
            body = _render_tech_finding_body(
                root,
                component=component,
                snapshot=snapshot,
                symptoms=symptoms,
            )
            spec = FindingSpec(
                fingerprint=fingerprint,
                title=root.headline[:255] if root.headline else "(Technical anomaly)",
                body=body,
                source_label="QA agent",
                type_label=type_label,
                area_label=area,
                risk_label="Normal",
                extra_labels=["Staging"],
                evidence_items=tuple(
                    dict.fromkeys(
                        item
                        for i in (root_idx, *symptom_indices)
                        for item in citations[i]
                    )
                ),
            )
            result = (
                case_filer(spec, root_idx)
                if case_filer is not None
                else file_finding(spec)
            )
            if result.action.startswith("skipped:"):
                logger.info(
                    "qa_agent: tech-health linear filing skipped for %r — %s",
                    root.headline,
                    result.action,
                )
        except Exception:
            logger.exception(
                "qa_agent: unexpected failure filing tech anomaly %r to Linear",
                root.headline,
            )
            result = FilingResult(filed=False, action="skipped:error")

        for idx in (root_idx, *symptom_indices):
            if case_filer is None:
                results[idx] = replace(result, evidence_items=citations[idx])
            elif idx == root_idx:
                results[idx] = result
            else:
                supported = {item.id for item in result.evidence_items}
                results[idx] = replace(
                    result,
                    evidence_items=tuple(
                        item for item in citations[idx] if item.id in supported
                    ),
                    grouped_under_index=root_idx,
                )

    return results


def _write_tech_report(
    *,
    db: Session,
    today: date,
    snapshot: dict[str, Any],
    pool_anomalies: list[TechnicalAnomaly] | None = None,
    now: datetime | None = None,
    can_spend: Callable[[float], bool] | None = None,
    budget_denied: bool = False,
) -> None:
    pool_anomalies = pool_anomalies or []
    readiness = load_case_readiness(db)
    model_used: str | None = None
    usd = 0.0
    input_tokens = output_tokens = cache_read = 0
    if budget_denied or snapshot["record_count"] < _MIN_LOGS_FOR_TECH_HEALTH:
        # Only pool flags warranted this report; skip the LLM spend.
        report = TechnicalHealthReport(
            headline="OANDA pool health needs attention",
            summary="Log analysis was skipped to stay within the daily fleet budget."
            if budget_denied
            else (
                f"Log window quiet ({snapshot['record_count']} WARNING+ records "
                "in last 24h, below the LLM threshold); deterministic OANDA "
                "pool-health checks raised the flags below."
            ),
            anomalies=[],
        )
        reasoning = "deterministic — OANDA pool-health flags only"
    else:
        llm = _call_sonnet_tech(snapshot)
        usd = llm.usd_cost
        input_tokens = llm.input_tokens
        output_tokens = llm.output_tokens
        cache_read = llm.cache_read_tokens
        if llm.output is None:
            logger.info(
                "qa_agent: tech-health LLM skipped (%s); using fallback",
                llm.skipped_reason,
            )
            report = TechnicalHealthReport(
                headline=(
                    f"Tech-health scan — {snapshot['record_count']} WARNING+ "
                    "records in last 24h; LLM classification unavailable"
                ),
                summary=(
                    "LLM analysis skipped. Record count exceeded threshold so "
                    "a scan was warranted, but Sonnet was unreachable. "
                    "Raw records logged in agent_memory/tech_health/."
                ),
                anomalies=[],
            )
            reasoning = f"deterministic fallback — llm {llm.skipped_reason}"
        else:
            report = llm.output
            model_used = llm.model
            reasoning = llm.reasoning or "Sonnet structured output; no prose."
        if pool_anomalies:
            report.headline = f"OANDA pool health needs attention · {report.headline}"

    if pool_anomalies:
        offset = len(pool_anomalies)
        for a in report.anomalies:
            if a.caused_by_index is not None and a.caused_by_index >= 0:
                a.caused_by_index += offset
    report.anomalies = [*pool_anomalies, *report.anomalies]

    # 1. File critical/degraded anomalies to Linear Triage first (AFX-149)
    #    so the saved report file and email show every finding's ticket.
    #    Never raises — decision log and email still run on Linear outage.
    case_filer, filing_disabled_reason = prepare_case_filer(
        db,
        readiness,
        [
            observe(
                root,
                json.dumps(
                    [report.anomalies[i].model_dump() for i in (root, *symptoms)]
                ),
                [
                    item
                    for i in (root, *symptoms)
                    for item in report.anomalies[i].evidence_ids
                ],
                snapshot,
                observed_evidence=tuple(
                    item
                    for i in (root, *symptoms)
                    for item in report.anomalies[i]._observed_evidence
                ),
            )
            for root, symptoms in _anomaly_groups(report.anomalies).items()
        ],
        key=_tech_health_key_for(today),
        can_spend=(lambda reserve: can_spend(usd + reserve))
        if can_spend is not None
        else None,
    )
    filing_results = _file_tech_anomalies_to_linear(
        report=report,
        snapshot=snapshot,
        case_filer=case_filer,
    )

    _store_qa_report(
        db,
        DecisionRecord(
            agent_role=AgentRole.QA,
            action="technical_health",
            decision_key=_tech_health_key_for(today),
            inputs={
                "window_hours": snapshot["window_hours"],
                "record_count": snapshot["record_count"],
                "pool_flag_count": len(pool_anomalies),
            },
            outputs={
                "report": report.model_dump(),
                "findings": _filing_decisions(filing_results),
                "filing_disabled_reason": filing_disabled_reason,
            },
            reasoning=reasoning,
            model=model_used,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            usd_cost=usd,
        ),
        path=f"tech_health/{today.isoformat()}.md",
        body=_render_tech_markdown(
            report, today, snapshot["record_count"], filing_results=filing_results
        ),
        readiness=readiness,
        weekly_closures=read_weekly_qa_closures(now or datetime.now(UTC)),
    )


__all__ = [
    "QADivergenceReport",
    "DivergenceClassification",
    "QAWorkOrder",
    "TechnicalHealthReport",
    "TechnicalAnomaly",
    "scan_and_run_reports",
    "scan_for_technical_anomalies",
    "_report_key_for",
    "_tech_health_key_for",
]
