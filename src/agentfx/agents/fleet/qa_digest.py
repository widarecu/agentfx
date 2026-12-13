"""One plain-language QA email a day (AFX-235).

QA still analyses each paper run and stores one report per run per day
(plus the daily technical-health report). Wilson no longer gets an email
per report. Instead QA sends:

- one digest a day covering every active paper run, and
- an immediate email, in the same layout cut down to one run (or to the
  platform), only when a run halts, a finding is a confirmed fault, or the
  platform has a problem after that day's digest went out.

Every number in these emails (days, trades, money, percent, readiness,
counts) is worked out here from the data. The model writes only the
one-line summary and the wording of the findings.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session

from agentfx.agents.fleet.llm import (
    LLMCallResult,
    estimate_max_call_cost,
    structured_call_with_backoff,
)
from agentfx.agents.fleet.memory import DecisionRecord, record_decision
from agentfx.agents.fleet.quant_analyst import (
    _MIN_TRADES_FOR_ANALYSIS,
    TechnicalAnomaly,
    _AllRequiredModel,
    _anomaly_groups,
    _area_label_for,
    _report_key_for,
    _tech_health_key_for,
    _work_order_fingerprint,
)
from agentfx.api.core.config import settings
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.api.models.run import Run, RunEnvironment, RunStatus
from agentfx.api.services.evidence import active_paper_deployments, run_granularity
from agentfx.core.forward_test import ForwardTestEvaluation, compute_sharpe_divergence
from agentfx.integrations.linear_client import FilingResult
from agentfx.services.platform_warnings import (
    FundingEvent,
    count_warnings,
    recent_funding_events,
)

logger = logging.getLogger(__name__)

MAX_FINDINGS = 3
# A failed send is retried on the next QA scans, at most this many times a day.
MAX_SEND_ATTEMPTS = 3

_GRANULARITY_WORDS = {
    "S5": "5-sec",
    "S10": "10-sec",
    "S15": "15-sec",
    "S30": "30-sec",
    "M1": "1-min",
    "M2": "2-min",
    "M4": "4-min",
    "M5": "5-min",
    "M10": "10-min",
    "M15": "15-min",
    "M30": "30-min",
    "H1": "1-hour",
    "H2": "2-hour",
    "H3": "3-hour",
    "H4": "4-hour",
    "H6": "6-hour",
    "H8": "8-hour",
    "H12": "12-hour",
    "D": "daily",
    "W": "weekly",
    "M": "monthly",
}


def digest_key_for(today: date) -> str:
    return f"qa_daily_digest_{today.isoformat()}"


def immediate_key_for(subject: str, today: date) -> str:
    return f"qa_immediate_{subject}_{today.isoformat()}"


# ─────────────────────────────────────────────────────────────────────
# What the email shows
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RunBlock:
    run_id: str
    market: str
    strategy: str
    days: int
    pnl: float
    pnl_pct: float | None
    closed_trades: int
    verdict: str
    readiness: str
    ready: bool
    halted_reason: str | None
    trading: bool


@dataclass
class Finding:
    title: str
    observation: str
    run_ids: list[str] = field(default_factory=list)
    follows_configuration: bool | None = None
    cost: float | None = None
    filings: list[dict[str, Any]] = field(default_factory=list)
    headline: str = ""
    explanation: str = ""
    shared_configured_exit: bool = False

    @property
    def label(self) -> str:
        if self.follows_configuration is False:
            return "This is a fault: it did not follow the strategy's configuration."
        if self.follows_configuration is True:
            return "This is how the strategy is configured, not a fault."
        return (
            "Not confirmed as a fault: the data does not show whether it "
            "followed the strategy's configuration."
        )

    @property
    def cost_text(self) -> str:
        if self.cost is None:
            return "Cost: not measured."
        runs = len(self.run_ids)
        across = f" across {runs} runs" if runs > 1 else ""
        amount = "$" + f"{abs(round(self.cost)):,}"
        if round(self.cost) < 0:
            return f"The trades involved lost {amount}{across}."
        return f"The trades involved made {amount}{across}."

    @property
    def ticket_text(self) -> str:
        return _ticket_note(_main_filing(self)) or (
            "Nothing to fix." if self.follows_configuration is True else "No ticket."
        )


@dataclass(frozen=True)
class PlatformProblem:
    headline: str
    filing: dict[str, Any] | None


_FUNDING_PROBLEMS = {
    FundingEvent.DAILY_CAP: PlatformProblem(
        "AgentFX's daily fleet budget limit was reached. Some agent work was paused "
        "or deferred to stay within the limit, which resets at midnight UTC.",
        None,
    ),
    FundingEvent.BILLING: PlatformProblem(
        "Anthropic rejected requests because of an account credit or spend limit. "
        "Check the credit balance and spending limits in the Anthropic Console.",
        None,
    ),
}


@dataclass
class QADigest:
    today: date
    runs: list[RunBlock]
    findings: list[Finding]
    platform_problems: list[PlatformProblem]
    warnings_24h: int | None
    trading: int = 0
    halts: int = 0
    # Immediate emails name what happened instead of the up/down count.
    event: str | None = None
    summary: str = ""
    more_findings: int = 0
    filings: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def ticket_lines(self) -> list[tuple[str, str, str | None, str]]:
        """(prefix, ticket, url, suffix) per line of the TICKETS section."""
        from agentfx.notifications.email import format_filing_result_text

        created, known, not_filed, seen = [], [], [], set()
        for title, stored in self.filings:
            filing = _filing_result(stored)
            ident = filing.identifier or ""
            url = filing.url or ""
            url = url if url.startswith(("https://", "http://")) else None
            action = filing.action
            if ident and ident in seen:
                continue
            if ident and action == "created":
                created.append(("Filed today: ", ident, url, f" · {plain(title)}"))
            elif ident and (filing.filed or action in ("commented", "reopened")):
                known.append(("Evidence added: ", ident, url, f" · {plain(title)}"))
            elif action not in ("benign", "skipped:benign"):
                reason = format_filing_result_text(filing)
                not_filed.append(
                    (f"{_sentence(plain(title))} {_sentence(reason)}", "", None, "")
                )
                continue
            else:
                continue
            seen.add(ident)
        if not created:
            nothing = not self.filings and not self.findings
            created = [
                (
                    "Filed today: none."
                    + (" Nothing new was found." if nothing else ""),
                    "",
                    None,
                    "",
                )
            ]
        return created + known + not_filed

    @property
    def actions(self) -> list[str]:
        items = [
            f"Platform problem: {_sentence(p.headline)} {_ticket_note(p.filing)}".strip()
            for p in self.platform_problems
        ]
        items += [
            f"{run.market} · {run.strategy} has stopped ({run.halted_reason}). "
            "Check it in the portal and resume or stop it."
            for run in self.runs
            if run.halted_reason
        ]
        items += [
            f"{run.market} · {run.strategy} is ready for live. "
            "Decide whether to nominate it."
            for run in self.runs
            if run.ready
        ]
        items += [
            f"Read finding {index}: it is a fault. {_ticket_note(_main_filing(f))}".strip()
            for index, f in enumerate(self.findings, start=1)
            if f.follows_configuration is False
        ]
        return items

    @property
    def platform_line(self) -> str:
        trading, halts = self.trading, self.halts
        problems = len(self.platform_problems)
        health = (
            "Healthy."
            if not problems
            else f"Not healthy: {problems} problem{'s' if problems > 1 else ''}."
        )
        warnings = (
            "warnings in 24h: unknown"
            if self.warnings_24h is None
            else f"{_count(self.warnings_24h, 'warning')} in 24h"
        )
        return (
            f"{health} {_count(trading, 'run')} trading, "
            f"{_count(halts, 'halt') if halts else 'no halts'}, "
            f"{warnings}."
        )

    @property
    def subject(self) -> str:
        day = f"{self.today.day} {self.today:%b}"
        action = "action needed" if self.actions else "no action needed"
        if self.event:
            return f"Paper trading, {day}: {action}. {self.event}"
        if not self.runs:
            rest = (
                "Platform problem found."
                if self.platform_problems
                else "No runs active."
            )
            return f"Paper trading, {day}: {action}. {rest}"
        up = sum(round(run.pnl) > 0 for run in self.runs)
        down = sum(round(run.pnl) < 0 for run in self.runs)
        flat = len(self.runs) - up - down
        counts = f"{_count(up, 'run')} up, {down} down"
        if flat:
            counts += f", {flat} flat"
        return f"Paper trading, {day}: {action}. {counts}."


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?" else f"{text}."


def money(value: float) -> str:
    amount = round(value)
    sign = "+" if amount > 0 else "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,}"


def percent(value: float) -> str:
    return f"{value:+.1f}%"


# ─────────────────────────────────────────────────────────────────────
# Runs: worked out from the data
# ─────────────────────────────────────────────────────────────────────


def market_words(pair: str | None, granularity: str | None) -> str:
    pair_words = (pair or "Unknown pair").replace("_", "/")
    timeframe = _GRANULARITY_WORDS.get(granularity or "", granularity or "")
    return f"{pair_words} {timeframe}".strip()


def verdict(evaluation: ForwardTestEvaluation) -> str:
    """Paper Sharpe against the backtest Sharpe locked at the run's start.

    Uses the forward test's own tolerance (its locked `max_divergence`)
    in both directions, and QA's minimum trades for analysis.
    """
    contract = evaluation.contract or {}
    paper = evaluation.metrics.get("sharpe")
    backtest = contract.get("backtest_oos_sharpe")
    tolerance = contract.get("max_divergence")
    if (
        evaluation.closed_trades < _MIN_TRADES_FOR_ANALYSIS
        or paper is None
        or backtest is None
        or backtest <= 0
        or tolerance is None
    ):
        return "too early to judge"
    shortfall = compute_sharpe_divergence(paper, backtest)
    if shortfall is not None and shortfall > tolerance:
        return "worse than its backtest"
    if paper > backtest * (1 + tolerance):
        return "better than its backtest"
    return "as expected"


def _failed_reason(criterion: Any, min_trades: int) -> str:
    actual, threshold = criterion.actual, criterion.threshold
    match criterion.name:
        case "max_drawdown" if actual is not None:
            return (
                f"it fell {actual * 100:.1f}% from its peak; "
                f"the limit is {threshold * 100:.0f}%"
            )
        case "max_drawdown":
            return "its largest fall could not be measured"
        case "net_positive_pnl":
            return f"it did not make a profit over its first {min_trades} trades"
        case "min_sharpe" if actual is not None:
            return (
                f"its returns were too uneven (Sharpe {actual:.2f}, "
                f"needs at least {threshold:.2f})"
            )
        case "backtest_divergence" if actual is not None:
            return (
                f"it did {actual * 100:.0f}% worse than its backtest; "
                f"the limit is {threshold * 100:.0f}%"
            )
    return criterion.message


def _still_missing(criterion: Any) -> str | None:
    actual, threshold = criterion.actual, criterion.threshold
    if criterion.status != "pending" or actual is None:
        return None
    match criterion.name:
        case "net_positive_pnl" if actual <= threshold:
            return "a profit"
        case "min_sharpe" if actual < threshold:
            return f"steadier returns (Sharpe {actual:.2f}, needs {threshold:.2f})"
        case "backtest_divergence" if actual > threshold:
            return "results closer to its backtest"
    return None


def readiness(evaluation: ForwardTestEvaluation) -> str:
    """Plain words for the existing forward-test verdict (AFX-154)."""
    if evaluation.status == "passed":
        return "READY"
    if evaluation.status == "failed":
        reasons = [
            _failed_reason(c, evaluation.min_closed_trades)
            for c in evaluation.criteria
            if c.status == "failed"
        ]
        return f"FAILED. {_sentence('; '.join(reasons)).capitalize()}"
    missing = []
    if evaluation.status == "no_contract":
        missing.append("a locked forward test (redeploy the run to start one)")
    if evaluation.trades_remaining:
        missing.append(_count(evaluation.trades_remaining, "more trade"))
    missing += [m for c in evaluation.criteria if (m := _still_missing(c))]
    return f"NOT YET. Missing: {', '.join(missing)}."


def _evaluate(db: Session, run: Run) -> ForwardTestEvaluation:
    from agentfx.api.services.paper import evaluate_paper_run_forward_test

    return evaluate_paper_run_forward_test(db, run)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def build_run_block(db: Session, run: Run, now: datetime) -> RunBlock:
    evaluation = _evaluate(db, run)
    params = run.parameters if isinstance(run.parameters, dict) else {}
    name = params.get("name")
    started = _aware(run.approved_at or run.started_at or run.created_at)
    start_balance = run.initial_balance or run.snapshot_balance
    pnl = run.pnl
    if pnl is None:
        pnl = (run.current_balance or 0.0) - (start_balance or 0.0)
    status = run.status
    halted = None
    if status != RunStatus.RUNNING and run.stop_reason:
        halted = run.stop_reason.replace("_", " ").lower()
    return RunBlock(
        run_id=str(run.id),
        market=market_words(run.pair, run_granularity(run)),
        strategy=name.strip()
        if isinstance(name, str) and name.strip()
        else "Unnamed strategy",
        days=max(0, (now - started).days) if started else 0,
        pnl=float(pnl),
        pnl_pct=float(pnl) / start_balance * 100 if start_balance else None,
        closed_trades=evaluation.closed_trades,
        verdict=verdict(evaluation),
        readiness=readiness(evaluation),
        ready=evaluation.eligible_for_live,
        halted_reason=halted,
        trading=status == RunStatus.RUNNING,
    )


def _active_runs(db: Session) -> list[Run]:
    ids = [deployment.run_id for deployment in active_paper_deployments(db)]
    return [run for run in (db.get(Run, run_id) for run_id in ids) if run is not None]


def _fleet_counts(db: Session) -> tuple[int, int]:
    """Runs trading and runs halted, across every active paper run."""
    deployments = active_paper_deployments(db)
    trading = sum(d.status == RunStatus.RUNNING for d in deployments)
    halts = sum(
        d.status != RunStatus.RUNNING and bool(d.stop_reason) for d in deployments
    )
    return trading, halts


# ─────────────────────────────────────────────────────────────────────
# Findings: QA's stored reports for the day, one entry per problem
# ─────────────────────────────────────────────────────────────────────


def _qa_decision(db: Session, key: str) -> AgentDecision | None:
    return (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.QA.value)
        .filter(AgentDecision.decision_key == key)
        .first()
    )


def _main_filing(finding: Finding) -> dict[str, Any] | None:
    for filing in finding.filings:
        if filing.get("identifier"):
            return filing
    return finding.filings[0] if finding.filings else None


def _filing_result(stored: dict[str, Any]) -> FilingResult:
    def string(key: str) -> str:
        value = stored.get(key)
        return value.strip() if isinstance(value, str) else ""

    return FilingResult(
        filed=stored.get("filed") is True,
        action=string("action"),
        identifier=string("identifier") or None,
        url=string("url") or None,
        reason=string("reason"),
        state_name=string("state_name") or None,
    )


def _ticket_note(stored: dict[str, Any] | None) -> str:
    if not stored:
        return ""
    filing = _filing_result(stored)
    ident = filing.identifier
    action = filing.action
    if ident and action == "created":
        return f"New ticket: {ident}."
    if ident and (filing.filed or action in ("commented", "reopened")):
        return f"Tracked: {ident}."
    from agentfx.notifications.email import format_filing_result_text

    return _sentence(format_filing_result_text(filing))


def _merge_follows(values: list[bool | None]) -> bool | None:
    if any(v is False for v in values):
        return False
    if values and all(v is True for v in values):
        return True
    return None


def _shared_exit_explanation(behavior_key: str) -> str:
    fallback = "The trades closed under the same configured exit rules."
    try:
        _, (minimum, maximum, *_), encoded_exits = json.loads(behavior_key)
        exits = {
            (reason, stop) for reason, stop, _, _ in map(json.loads, encoded_exits)
        }
    except (ValueError, TypeError):
        return fallback

    if exits == {("stop", "strategy_at_hold_end")} and type(minimum) is int:
        return f"The strategy stop closed the trades at the end of the {minimum}-bar minimum hold."
    if exits == {("max_hold", "none")} and type(maximum) is int:
        return f"The trades closed at the configured {maximum}-bar time limit."
    if exits == {("stop", "strategy")}:
        return "The trades closed when they reached the configured stop."
    if exits == {("stop", "failsafe")}:
        return (
            "The broker's backup stop closed the trades before the minimum hold ended."
        )
    if exits == {("stop", "catastrophic")}:
        return "The broker's emergency stop closed the trades before the minimum hold ended."
    if exits == {("target", "none")}:
        return "The configured profit target triggered the exits."
    if exits == {("opposite_flip", "none")}:
        return "The trades closed when the strategy signaled in the opposite direction."
    return fallback


def collect_findings(db: Session, today: date, run_ids: list[str]) -> list[Finding]:
    """Today's work orders and verified configured exits, one entry per finding.

    Two work orders are the same problem when they landed on the same
    ticket, or (unfiled) when they share the filing fingerprint.
    """
    grouped: dict[tuple[str, ...], Finding] = {}
    follows: dict[tuple[str, ...], list[bool | None]] = defaultdict(list)
    trade_pnl: dict[tuple[str, ...], dict[str, float]] = defaultdict(dict)
    legacy_costs: dict[tuple[str, ...], dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )

    def add(key, run_id, item, fact, filing=None):
        finding = grouped.setdefault(
            key,
            Finding(
                title=item.get("title") or "",
                observation=item.get("observation") or item.get("spec") or "",
            ),
        )
        if run_id not in finding.run_ids:
            finding.run_ids.append(run_id)
        if filing:
            finding.filings.append(filing)
        follows[key].append(fact.get("follows_configuration"))
        if "trade_pnl" in fact:
            for trade_id, pnl in fact["trade_pnl"].items():
                trade_pnl[key].setdefault(trade_id, pnl)
        elif (cost := fact.get("cited_pnl")) is not None:
            legacy_costs[key][run_id].append(float(cost))

    for run_id in run_ids:
        decision = _qa_decision(db, _report_key_for(run_id, today))
        outputs = (decision.outputs_json or {}) if decision else {}
        report = outputs.get("report") or {}
        work_orders = report.get("work_orders") or []
        filings = outputs.get("findings") or []
        facts = outputs.get("finding_facts") or []
        for index, order in enumerate(work_orders):
            filing = filings[index] if index < len(filings) else None
            fact = facts[index] if index < len(facts) else {}
            ident = (filing or {}).get("identifier") or (filing or {}).get(
                "matched_identifier"
            )
            key = ident or _work_order_fingerprint(
                order.get("category") or "",
                _area_label_for(order.get("target_file") or ""),
            )
            add(("work_order", key), run_id, order, fact, filing)
        for index, (observation, fact) in enumerate(
            zip(
                report.get("configured_exits") or [],
                outputs.get("configured_exit_facts") or [],
                strict=False,
            )
        ):
            if fact.get("follows_configuration") is not True:
                continue
            behavior = fact.get("behavior_key")
            if behavior:
                key = ("configured", behavior)
            elif "behavior_key" in fact or fact.get("exit_types"):
                key = ("configured", run_id, str(index))
            else:
                continue
            add(key, run_id, observation, fact)
    for key, finding in grouped.items():
        finding.follows_configuration = _merge_follows(follows[key])
        if key[0] == "configured" and len(finding.run_ids) > 1:
            finding.shared_configured_exit = True
            finding.title = "Trades closed under the same exit rule"
            finding.observation = _shared_exit_explanation(key[1])
        legacy = legacy_costs[key].values()
        # Older single-order subtotals can be combined across distinct runs,
        # but have no trade IDs to disambiguate overlapping subtotals.
        if any(len(costs) > 1 for costs in legacy) or (legacy and trade_pnl[key]):
            continue
        costs = [*trade_pnl[key].values(), *(costs[0] for costs in legacy)]
        if costs:
            finding.cost = round(sum(costs), 2)
    return list(grouped.values())


def _rank(findings: list[Finding]) -> list[Finding]:
    order = {False: 0, None: 1, True: 2}
    return sorted(
        findings,
        key=lambda f: (
            order[f.follows_configuration],
            f.cost if f.cost is not None else 0.0,
        ),
    )


def platform_problems(db: Session, today: date) -> list[PlatformProblem]:
    decision = _qa_decision(db, _tech_health_key_for(today))
    outputs = (decision.outputs_json or {}) if decision else {}
    anomalies = (outputs.get("report") or {}).get("anomalies") or []
    filings = outputs.get("findings") or []
    parsed = [TechnicalAnomaly.model_validate(raw) for raw in anomalies]
    problems = []
    for index in _anomaly_groups(parsed):
        anomaly = parsed[index]
        filing = filings[index] if index < len(filings) else None
        problems.append(PlatformProblem(anomaly.headline or anomaly.category, filing))
    return problems


# ─────────────────────────────────────────────────────────────────────
# The model's part: one-line summary + plain wording of the findings
# ─────────────────────────────────────────────────────────────────────


class DigestFindingText(_AllRequiredModel):
    headline: str = Field(default="", description="What happened, at most 12 words.")
    explanation: str = Field(
        default="",
        description="One or two plain sentences: what happened and why.",
    )


class DigestNarrative(_AllRequiredModel):
    summary: str = Field(
        default="", description="One or two plain sentences about the day."
    )
    findings: list[DigestFindingText] = Field(
        default_factory=list, description="One entry per finding, in the same order."
    )


_NARRATIVE_PROMPT = """You write the daily paper-trading email for Wilson,
the operator of an FX trading platform. He is not a developer and reads it
in under a minute.

You get facts worked out by code: the runs and the findings QA made today.
Write:
- summary: one or two short sentences on how the runs are doing overall.
  Use only numbers given in the facts.
- findings: for each finding, in the same order, a headline (what happened,
  at most 12 words) and an explanation (one or two plain sentences on what
  happened and why). Do not say whether it is a fault, what it cost or which
  ticket tracks it; code adds those.

Plain words only. No IDs, no field or file names, no confidence figures, no
jargon without a short explanation."""


_NARRATIVE_MAX_TOKENS = 16384


def _call_narrative(facts: dict[str, Any]) -> LLMCallResult:
    return structured_call_with_backoff(
        model=settings.AGENT_QA_MODEL,
        system=_NARRATIVE_PROMPT,
        user=json.dumps(facts, indent=2, default=str),
        schema=DigestNarrative,
        max_tokens=_NARRATIVE_MAX_TOKENS,
    )


_IDS = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b(?=[\w-]*\d)[\w-]{16,}\b",
    re.IGNORECASE,
)
_FIELD_NAME = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")


def plain(text: str) -> str:
    """Drop IDs and code formatting the model may copy from the reports."""
    text = _IDS.sub("", text.replace("`", ""))
    text = _FIELD_NAME.sub(lambda m: m.group(0).replace("_", " "), text)
    return re.sub(r"\s+([.,;:)])", r"\1", re.sub(r"[ \t]{2,}", " ", text)).strip()


def _default_summary(runs: list[RunBlock]) -> str:
    if not runs:
        return "No paper runs are active."
    total = sum(run.pnl for run in runs)
    trading = sum(run.trading for run in runs)
    ready = sum(run.ready for run in runs)
    direction = "up" if round(total) > 0 else "down" if round(total) < 0 else "flat"
    together = f"Together they are {direction}" + (
        f" {money(abs(total)).lstrip('+')}." if direction != "flat" else "."
    )
    live = (
        "None is ready for live yet."
        if not ready
        else f"{_count(ready, 'run')} {'is' if ready == 1 else 'are'} ready for live."
    )
    strategies = "1 strategy is" if trading == 1 else f"{trading} strategies are"
    return f"{strategies} trading. {together} {live}"


def _narrate(db: Session, digest: QADigest) -> LLMCallResult | None:
    from agentfx.services.agent_orchestrator import is_within_daily_budget

    for finding in digest.findings:
        finding.headline = plain(finding.title)
        finding.explanation = plain(finding.observation)
    digest.summary = _default_summary(digest.runs)
    if not digest.runs and not digest.findings:
        return None
    facts = {
        "runs": [
            {
                "market": run.market,
                "strategy": run.strategy,
                "days_running": run.days,
                "profit_or_loss_dollars": round(run.pnl),
                "profit_or_loss_percent": round(run.pnl_pct, 1)
                if run.pnl_pct is not None
                else None,
                "closed_trades": run.closed_trades,
                "verdict": run.verdict,
                "live_readiness": run.readiness,
                "stopped": run.halted_reason,
            }
            for run in digest.runs
        ],
        "total_profit_or_loss_dollars": round(sum(run.pnl for run in digest.runs)),
        "findings": [
            {
                "what_qa_saw": f.observation
                if f.shared_configured_exit
                else f"{f.title}. {f.observation}",
                "runs_affected": len(f.run_ids),
            }
            for f in digest.findings
        ],
    }
    if not is_within_daily_budget(
        db,
        today=digest.today,
        reserve_usd=estimate_max_call_cost(
            settings.AGENT_QA_MODEL,
            len(json.dumps(facts, indent=2, default=str)),
            _NARRATIVE_MAX_TOKENS,
            system_chars=len(_NARRATIVE_PROMPT),
        ),
    ):
        logger.info(
            "qa_digest: narrative skipped until fleet budget is available",
            extra=FundingEvent.DAILY_CAP.log_extra,
        )
        return LLMCallResult(
            None, "", settings.AGENT_QA_MODEL, 0, 0, 0, 0.0, "daily_budget"
        )
    try:
        result = _call_narrative(facts)
    except Exception:
        logger.exception("qa_digest: narrative call failed; using plain fallback")
        return None
    narrative = result.output
    if isinstance(narrative, DigestNarrative):
        if narrative.summary.strip():
            digest.summary = plain(narrative.summary)
        for finding, text in zip(digest.findings, narrative.findings, strict=False):
            if finding.shared_configured_exit:
                continue
            if text.headline.strip():
                finding.headline = plain(text.headline)
            if text.explanation.strip():
                finding.explanation = plain(text.explanation)
    return result


# ─────────────────────────────────────────────────────────────────────
# Build + send
# ─────────────────────────────────────────────────────────────────────


def build_digest(
    db: Session,
    *,
    today: date,
    now: datetime,
    runs: list[Run],
    include_platform: bool = True,
) -> QADigest:
    blocks = [build_run_block(db, run, now) for run in runs]
    findings = _rank(collect_findings(db, today, [b.run_id for b in blocks]))
    problems = platform_problems(db, today) if include_platform else []
    if include_platform:
        last_sent_at = (
            db.query(AgentDecision.created_at)
            .filter(
                AgentDecision.agent_role == AgentRole.QA.value,
                AgentDecision.action == "daily_digest",
                AgentDecision.created_at < now,
            )
            .order_by(AgentDecision.created_at.desc())
            .limit(1)
            .scalar()
        )
        events = recent_funding_events(db, now, since=_aware(last_sent_at))
        problems.extend(
            problem for kind, problem in _FUNDING_PROBLEMS.items() if kind in events
        )
    trading, halts = _fleet_counts(db)
    return QADigest(
        today=today,
        runs=blocks,
        findings=findings[:MAX_FINDINGS],
        more_findings=max(0, len(findings) - MAX_FINDINGS),
        platform_problems=problems,
        warnings_24h=count_warnings(db, now),
        trading=trading,
        halts=halts,
        filings=[(f.title, filing) for f in findings for filing in f.filings]
        + [(p.headline, p.filing) for p in problems if p.filing],
    )


def _failed_attempts(db: Session, key: str) -> int:
    return (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.QA.value)
        .filter(AgentDecision.decision_key == f"{key}_failed")
        .count()
    )


def _send(
    db: Session, digest: QADigest, *, action: str, key: str, immediate: bool
) -> bool:
    """Send one QA email. Only a delivered email marks `key` as done;
    a failed send is logged under `<key>_failed` and retried next scan."""
    from agentfx.notifications.email import (
        render_qa_digest_html,
        render_qa_digest_text,
        send_agent_message,
    )

    if _failed_attempts(db, key) >= MAX_SEND_ATTEMPTS:
        return False
    llm = _narrate(db, digest)
    if not immediate and llm:
        funding_event = {
            "billing_error": FundingEvent.BILLING,
            "daily_budget": FundingEvent.DAILY_CAP,
        }.get(llm.skipped_reason)
        if funding_event is not None:
            problem = _FUNDING_PROBLEMS[funding_event]
            if problem not in digest.platform_problems:
                digest.platform_problems.append(problem)
    text = render_qa_digest_text(digest, immediate=immediate)
    try:
        html = render_qa_digest_html(digest, immediate=immediate)
    except Exception:
        logger.exception("qa_digest: HTML render failed; sending plain text only")
        html = None
    sent = send_agent_message(
        agent_role="QA", subject=digest.subject, body=text, html_body=html
    )
    if not sent:
        logger.warning("qa_digest: %s not delivered; will retry next scan", key)
    record_decision(
        db,
        DecisionRecord(
            agent_role=AgentRole.QA,
            action=action if sent else f"{action}_failed",
            decision_key=key if sent else f"{key}_failed",
            inputs={"run_ids": [run.run_id for run in digest.runs]},
            outputs={"subject": digest.subject, "body": text, "sent": sent},
            reasoning=(llm.reasoning if llm and llm.output else "plain fallback"),
            model=llm.model if llm and llm.output else None,
            input_tokens=llm.input_tokens if llm else None,
            output_tokens=llm.output_tokens if llm else None,
            cache_read_tokens=llm.cache_read_tokens if llm else None,
            usd_cost=llm.usd_cost if llm else None,
        ),
    )
    db.commit()
    return sent


def _reported_since(db: Session, today: date, since: datetime) -> list[str]:
    prefix = "qa_divergence_"
    suffix = f"_{today.isoformat()}"
    rows = (
        db.query(AgentDecision.decision_key)
        .filter(AgentDecision.agent_role == AgentRole.QA.value)
        .filter(AgentDecision.action == "divergence_report")
        .filter(AgentDecision.decision_key.like(f"{prefix}%{suffix}"))
        .filter(AgentDecision.created_at > since)
        .all()
    )
    return [key[len(prefix) : -len(suffix)] for (key,) in rows]


def deliver_qa_emails(*, db: Session, now: datetime | None = None) -> int:
    """Send today's digest once, then immediate emails for new problems.

    Called after each QA scan. Returns how many emails were delivered.
    Never raises.
    """
    now = now or datetime.now(UTC)
    today = now.date()
    try:
        key = digest_key_for(today)
        digest_row = _qa_decision(db, key)
        if digest_row is not None:
            return _deliver_immediate(
                db, today=today, now=now, since=digest_row.created_at
            )
        if _failed_attempts(db, key) >= MAX_SEND_ATTEMPTS:
            # No digest reached Wilson, so today's earlier urgent events still count.
            return _deliver_immediate(
                db, today=today, now=now, since=datetime.combine(today, time.min, UTC)
            )
        digest = build_digest(db, today=today, now=now, runs=_active_runs(db))
        return int(_send(db, digest, action="daily_digest", key=key, immediate=False))
    except Exception:
        logger.exception("qa_digest: email delivery failed")
        with suppress(Exception):
            db.rollback()
        return 0


def _halted_since(db: Session, since: datetime) -> list[str]:
    """Paper runs that stopped on their own after `since` (not killed by Wilson)."""
    rows = (
        db.query(Run.id)
        .filter(Run.environment == RunEnvironment.PAPER)
        .filter(Run.stop_reason.isnot(None))
        .filter(Run.status.notin_((RunStatus.RUNNING, RunStatus.HALTED_MANUAL)))
        .filter(Run.completed_at > since)
        .all()
    )
    return [run_id for (run_id,) in rows]


def _deliver_immediate(
    db: Session, *, today: date, now: datetime, since: datetime
) -> int:
    sent = 0
    # QA reports each run once a day, so a run that halts after its report
    # is found from its own stop time, not from a new report.
    candidates = dict.fromkeys(
        [*_halted_since(db, since), *_reported_since(db, today, since)]
    )
    for run_id in candidates:
        key = immediate_key_for(run_id, today)
        run = db.get(Run, run_id)
        if run is None or _qa_decision(db, key) is not None:
            continue
        digest = build_digest(
            db, today=today, now=now, runs=[run], include_platform=False
        )
        block = digest.runs[0]
        if block.halted_reason:
            digest.event = f"{block.market} has stopped."
        elif any(f.follows_configuration is False for f in digest.findings):
            digest.event = f"Fault found on {block.market}."
        else:
            continue
        sent += _send(db, digest, action="immediate_email", key=key, immediate=True)

    tech = _qa_decision(db, _tech_health_key_for(today))
    key = immediate_key_for("platform", today)
    if (
        tech is not None
        and _aware(tech.created_at) > _aware(since)
        and _qa_decision(db, key) is None
    ):
        problems = platform_problems(db, today)
        trading, halts = _fleet_counts(db)
        if problems:
            digest = QADigest(
                today=today,
                runs=[],
                findings=[],
                platform_problems=problems,
                warnings_24h=count_warnings(db, now),
                trading=trading,
                halts=halts,
                event="Platform problem found.",
                filings=[(p.headline, p.filing) for p in problems if p.filing],
            )
            sent += _send(db, digest, action="immediate_email", key=key, immediate=True)
    return sent


__all__ = [
    "QADigest",
    "build_digest",
    "deliver_qa_emails",
    "readiness",
    "verdict",
]
