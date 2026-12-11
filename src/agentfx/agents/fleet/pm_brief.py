"""Code-filled facts and shared content for the PM morning email."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from sqlalchemy.orm import Session

from agentfx.agents.fleet.pm_factory_review import recent_factory_review
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.api.models.evolution import EvolutionRun, Generation, StrategyGenome
from agentfx.api.models.run import Run, RunEnvironment, RunStatus
from agentfx.api.services import paper as paper_service
from agentfx.notifications.email import approval_row_url, portal_url

if TYPE_CHECKING:
    from agentfx.agents.fleet.portfolio_manager import PMRecommendation


@dataclass(frozen=True)
class BriefLine:
    text: str
    link_label: str = ""
    url: str = ""
    text_url: str = ""

    def plaintext(self) -> str:
        return (
            f"{self.text} {self.link_label}: {self.text_url or self.url}".strip()
            if self.url
            else self.text
        )


@dataclass(frozen=True)
class MorningEmail:
    subject: str
    decisions: tuple[BriefLine, ...]
    factory: tuple[str, ...]
    actions: str
    worries: tuple[str, ...]
    details: BriefLine
    factory_review: tuple[str, ...] = ()
    factory_tickets: tuple[BriefLine, ...] = ()

    def sections(self) -> tuple[tuple[str, tuple[BriefLine, ...]], ...]:
        sections = (
            (
                "DECISIONS FOR YOU",
                self.decisions or (BriefLine("No decisions for you today."),),
            ),
            ("WHERE THE FACTORY STANDS", tuple(map(BriefLine, self.factory))),
            ("WHAT I DID", (BriefLine(self.actions),)),
            (
                "WHAT WORRIES ME",
                tuple(map(BriefLine, self.worries)) or (BriefLine("Nothing to flag."),),
            ),
        )
        if self.factory_review or self.factory_tickets:
            sections += (
                (
                    "WEEKLY FACTORY REVIEW",
                    (*map(BriefLine, self.factory_review), *self.factory_tickets),
                ),
            )
        return sections

    def markdown(self) -> str:
        blocks = []
        for heading, lines in self.sections():
            body = [
                f"{i}. {line.plaintext()}"
                if heading == "DECISIONS FOR YOU" and self.decisions
                else line.plaintext()
                for i, line in enumerate(lines, 1)
            ]
            blocks.append("\n".join((heading, *body)))
        return "\n\n".join((*blocks, self.details.plaintext()))


# Never put raw references or internal scores into operator-facing prose.
_INTERNAL = re.compile(
    r"\b(?:genome\w*|evorun\w*|run_\w+|gate[ -]?b|fitness|oos|llm|sharpe|"
    r"drawdown|validator|dsl|reflexion|p&l|forward[ -]test[ -]contract)\b"
    r"|(?<=\d)\.\d{5,}|\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+){2,}\b",
    re.IGNORECASE,
)

_DESTINATIONS = {
    "approvals": ("/paper/approvals", "Open approvals"),
    "paper": ("/paper", "Open paper trading"),
    "search": ("/evolution", "Open strategy searches"),
}


def _plain_prose(text: str) -> str:
    text = " ".join(text.split())
    return "" if _INTERNAL.search(text) else text


def _strategy_label(pair: str | None, timeframe: str | None, name: str) -> str:
    if pair and re.fullmatch(r"[A-Z]{3}[ _/]?[A-Z]{3}", pair):
        pair = f"{pair[:3]}/{pair[-3:]}"
    timeframe = timeframe or "unknown timeframe"
    unit = {"M": "minute", "H": "hour", "D": "day", "W": "week"}
    if match := re.fullmatch(r"([MHDW])(\d*)", timeframe):
        timeframe = f"{match[2] or '1'}-{unit[match[1]]}"
    return f"{pair or 'Unknown pair'} {timeframe} — {name}"


def _decision_lines(
    db: Session,
    recommendations: list[PMRecommendation],
    genome_facts: dict[str, dict[str, Any]],
    queue: dict[str, StrategyGenome],
    active_runs: dict[str, Run],
) -> tuple[BriefLine, ...]:
    search_ids = {
        rec.genome_id.strip()
        for rec in recommendations
        if rec.destination == "search" and rec.priority in {"now", "this_week"}
    }
    missing = (search_ids & genome_facts.keys()) - queue.keys() - active_runs.keys()
    search_payloads = (
        dict(
            db.query(StrategyGenome.id, StrategyGenome.dsl_json)
            .filter(StrategyGenome.id.in_(missing))
            .all()
        )
        if missing
        else {}
    )
    decisions = []
    for rec in recommendations:
        if rec.priority not in {"now", "this_week"}:
            continue
        gid = rec.genome_id.strip()
        headline = _plain_prose(rec.headline).rstrip(".")
        rationale = _plain_prose(rec.rationale)
        if gid:
            if gid not in genome_facts:
                continue
            row = genome_facts[gid]
            run = active_runs.get(gid)
            candidate = queue.get(gid)
            if run:
                payload = run.parameters or {}
            else:
                payload = (
                    candidate.dsl_json if candidate else search_payloads.get(gid)
                ) or {}
            if rec.destination == "search":
                path, link = _DESTINATIONS["search"]
                url = portal_url(path)
            elif run and rec.destination in {"", "paper"}:
                path, link = _DESTINATIONS["paper"]
                url = portal_url(f"{path}/{quote(run.id, safe='')}")
            elif (
                candidate
                and not row.get("already_deployed")
                and rec.destination in {"", "approvals"}
            ):
                path, link = _DESTINATIONS["approvals"]
                url = approval_row_url(gid)
            else:
                continue
            name = _plain_prose(str(payload.get("name") or "")) or "Unnamed strategy"
            label = _strategy_label(row.get("pair"), row.get("granularity"), name)
            text = f"{label}. Recommended: {headline or 'Review this strategy'}."
            decisions.append(
                BriefLine(
                    f"{text} {rationale}".strip(),
                    link,
                    url,
                    portal_url(path),
                )
            )
        elif headline and rec.destination in _DESTINATIONS:
            if rec.destination == "approvals" and not queue:
                continue
            path, link = _DESTINATIONS[rec.destination]
            decisions.append(
                BriefLine(
                    f"Recommended: {headline}. {rationale}".strip(),
                    link,
                    portal_url(path),
                )
            )
        if len(decisions) == 3:
            break
    return tuple(decisions)


def _as_utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=UTC)
        if value.utcoffset() is None
        else value.astimezone(UTC)
    )


def build_morning_email(
    db: Session,
    *,
    today: date,
    state: dict[str, Any],
    recommendations: list[PMRecommendation],
    genome_facts: dict[str, dict[str, Any]],
    owner_id: int | None,
    queue: dict[str, StrategyGenome],
    previous_brief_at: datetime | None,
    actions_through: datetime,
) -> MorningEmail:
    actions_through = _as_utc(actions_through)
    if previous_brief_at is not None:
        previous_brief_at = _as_utc(previous_brief_at)
    now = datetime.fromisoformat(state["as_of_utc"])
    week_ago = now - timedelta(days=7)
    searches = db.query(EvolutionRun).filter(
        EvolutionRun.created_at >= week_ago, EvolutionRun.imported_from_run_id.is_(None)
    )
    passed = (
        db.query(StrategyGenome)
        .join(Generation, Generation.id == StrategyGenome.generation_id)
        .join(EvolutionRun, EvolutionRun.id == Generation.run_id)
        .filter(
            StrategyGenome.validator_passed.is_(True),
            StrategyGenome.created_at >= week_ago,
            EvolutionRun.imported_from_run_id.is_(None),
        )
    )
    live = db.query(Run).filter(
        Run.environment == RunEnvironment.LIVE, Run.status == RunStatus.RUNNING
    )
    if owner_id is not None:
        searches = searches.filter(EvolutionRun.created_by == owner_id)
        passed = passed.filter(EvolutionRun.created_by == owner_id)
        live = live.filter(Run.user_id == owner_id)

    paper_rows = {row["run_id"]: row for row in state["paper_runs"].get("active", [])}
    paper = db.query(Run).filter(Run.id.in_(paper_rows))
    if owner_id is not None:
        paper = paper.filter(Run.user_id == owner_id)
    runs = paper.order_by(Run.id).all() if paper_rows else []
    up = down = flat = unknown = needs_attention = 0
    closest = "no paper run is ready or still working toward readiness"
    best: tuple[bool, float, int] | None = None
    for run in runs:
        pnl = paper_rows[run.id]["pnl"]
        up += pnl is not None and pnl > 0
        down += pnl is not None and pnl < 0
        flat += pnl is not None and pnl == 0
        unknown += pnl is None
        needs_attention += run.status != RunStatus.RUNNING
        evaluation = paper_service.evaluate_paper_run_forward_test(db, run)
        if evaluation.status not in {"passed", "in_progress"}:
            continue
        rank = (
            evaluation.eligible_for_live,
            evaluation.progress_pct,
            -evaluation.trades_remaining,
        )
        if best is None or rank > best:
            best = rank
            name = _plain_prose(str((run.parameters or {}).get("name") or ""))
            label = _strategy_label(
                run.pair, paper_rows[run.id]["granularity"], name or "Unnamed strategy"
            )
            closest = f"{label}, {evaluation.closed_trades} of {evaluation.min_closed_trades} trades"
            if evaluation.eligible_for_live:
                closest += " (ready for live review)"

    search_count, pass_count = searches.count(), passed.count()
    paper_summary = f"{len(runs)} ({up} up, {down} down"
    if flat:
        paper_summary += f", {flat} unchanged"
    if unknown:
        paper_summary += f", {unknown} with no result yet"
    if needs_attention:
        paper_summary += f"; {needs_attention} not running"
    paper_summary += ")"
    search_word = "search" if search_count == 1 else "searches"
    strategy_word = "strategy" if pass_count == 1 else "strategies"
    factory = (
        f"Searching: {search_count} strategy {search_word} in the past 7 days; "
        f"{pass_count} new {strategy_word} passed testing",
        f"Waiting for approval: {len(queue) if owner_id is not None else 'count unavailable'}",
        f"Trading on paper: {paper_summary}",
        f"Closest to live: {closest if runs else 'nothing trading on paper'}",
        f"Live: {live.count()}",
    )

    starts = (
        db.query(AgentDecision)
        .filter(
            AgentDecision.agent_role == AgentRole.PM.value,
            AgentDecision.action == "started_evolution_run",
            AgentDecision.created_at
            >= (previous_brief_at or actions_through - timedelta(days=1)),
            AgentDecision.created_at < actions_through,
        )
        .count()
    )
    period = "since the last brief" if previous_brief_at else "in the past day"
    actions = f"I started {starts} strategy {'search' if starts == 1 else 'searches'} {period}."

    worries = []
    if pass_count == 0:
        worries.append("No new strategy has passed testing in the past 7 days.")
    if needs_attention:
        worries.append(
            f"{needs_attention} paper {'run is' if needs_attention == 1 else 'runs are'} not running."
        )
    if down:
        worries.append(
            f"{down} paper {'run has' if down == 1 else 'runs have'} lost money so far."
        )

    decisions = _decision_lines(
        db,
        recommendations,
        genome_facts,
        queue,
        {run.strategy_genome_id: run for run in runs if run.strategy_genome_id},
    )
    count = len(decisions)
    ending = (
        f"{count} {'decision' if count == 1 else 'decisions'} for you"
        if count
        else "nothing for you today"
    )
    review_floor = actions_through - timedelta(days=7)
    review_lines, review_tickets = recent_factory_review(
        db,
        since=max(previous_brief_at or review_floor, review_floor),
        through=actions_through,
    )
    return MorningEmail(
        subject=f"Morning brief, {today.day} {today:%b}: {ending}",
        decisions=decisions,
        factory=factory,
        actions=actions,
        worries=tuple(worries[:2]),
        details=BriefLine("", "Details in the portal", portal_url("/")),
        factory_review=review_lines,
        factory_tickets=tuple(
            BriefLine(ticket.text, ticket.identifier, ticket.url)
            if ticket.url
            else BriefLine(f"{ticket.text}: {ticket.identifier}")
            for ticket in review_tickets
        ),
    )
