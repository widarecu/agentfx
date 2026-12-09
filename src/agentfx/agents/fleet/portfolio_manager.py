"""Portfolio Manager Agent — v0.8.0 Phase B (Haiku-driven brief).

Fires once per 24 hours (target: 09:00 UTC). Reads 7 days of
platform state + recent PM decisions, calls Claude Haiku 4.5 for a
structured morning brief, writes it to `agent_memory/scoreboard.md`
plus the `agent_decisions` DB table plus Wilson's inbox.

Still read-only — PM has no action tools yet (scheduling arrives in
v0.8.1, approval authority in v0.8.2). The brief is pure advice.

Phase B vs Phase A:
- Phase A: deterministic 6-line stub body; no LLM call; proved the
  orchestrator + memory + email plumbing.
- Phase B (this file): LLM-generated structured output, richer
  state snapshot, Reflexion input (last 3 PM briefs re-read).

The LLM call falls back to the Phase A stub body if Anthropic is
unreachable or the key is missing — the orchestrator must never
crash because of an LLM failure.

Why Claude Haiku 4.5?
~$1/MTok input, $5/MTok output. A daily brief of ~15k input + ~2k
output ≈ $0.025/day = $0.75/month. Plenty of headroom under the
$2/day cap.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from agentfx.agents.fleet.llm import LLMCallResult, structured_call
from agentfx.agents.fleet.memory import (
    DecisionRecord,
    record_decision,
    write_memory_file,
)
from agentfx.agents.fleet.pm_brief import MorningEmail, build_morning_email
from agentfx.agents.fleet.pm_scheduler import (
    PMEvolutionAction,
    _resolve_owner_user_id,
    build_scheduling_context,
    evolutions_remaining_today,
    schedule_evolution_from_pm_action,
)
from agentfx.api.core.config import settings
from agentfx.api.models.agent_decision import AgentDecision, AgentRole
from agentfx.api.models.evolution import (
    EvolutionRun,
    EvolutionRunStatus,
    Generation,
    StrategyGenome,
)
from agentfx.api.models.run import Run, RunEnvironment, RunStatus
from agentfx.api.services.evidence import active_paper_deployments
from agentfx.api.services.paper import list_approval_queue_for_user

logger = logging.getLogger(__name__)

# Target UTC hour for the daily brief. The orchestrator wakes every
# hour; this is the gate that says "yes, do it now."
_BRIEF_TARGET_HOUR_UTC = 9
_MORNING_BRIEF_ACTION = "morning_brief"


def _brief_key_for(today: date) -> str:
    """`decision_key` for idempotency: at most one brief per day."""
    return f"pm_morning_brief_{today.isoformat()}"


def _already_run_today(db: Session, *, today: date) -> bool:
    key = _brief_key_for(today)
    exists = (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.PM.value)
        .filter(AgentDecision.decision_key == key)
        .first()
    )
    return exists is not None


# ─────────────────────────────────────────────────────────────────────
# Structured output schema (Haiku responds in this shape)
# ─────────────────────────────────────────────────────────────────────


class PMRecommendation(BaseModel):
    """One concrete suggestion from the morning brief.

    Fields default so Haiku's structured output can omit any one
    without tripping Pydantic strict validation (2026-10-29: a
    missing `priority` on a single list item took the whole brief
    into deterministic fallback). Rendering code already handles
    empty strings cleanly.
    """

    model_config = ConfigDict(json_schema_extra={"required": ["destination"]})

    priority: str = Field(
        default="watch",
        description=(
            "'now' for immediate action, 'this_week' for near-term, "
            "'watch' for monitor-only. Only one 'now' per brief at most."
        ),
    )
    headline: str = Field(
        default="", description="One-line action, no more than ~15 words."
    )
    rationale: str = Field(
        default="",
        description="Why — tie back to a specific state snapshot fact or prior decision.",
    )
    destination: Literal["", "approvals", "paper", "search"] = Field(
        default="",
        description=(
            "Where Wilson can act: approvals, paper trading, or strategy searches. "
            "Leave empty when there is no action in the portal."
        ),
    )
    genome_id: str = Field(
        default="",
        description=(
            "Internal reference for a specific strategy: copy its id from the "
            "snapshot into this field only. Never put the id in the prose."
        ),
    )


class PMConcern(BaseModel):
    """A flag the PM is raising for Wilson's attention.

    Fields default for the same reason as PMRecommendation above.
    """

    severity: str = Field(
        default="noted", description="'blocker' / 'degraded' / 'noted'."
    )
    description: str = Field(
        default="", description="What's wrong and what it affects."
    )


class PMBrief(BaseModel):
    """The structured morning brief Haiku produces."""

    headline: str = Field(
        default="",
        description=(
            "One sentence Wilson should read even if ignoring the rest. "
            "Not a status announcement — the one thing he needs to know."
        ),
    )
    summary: str = Field(
        default="",
        description=(
            "2-4 sentence overview of platform state: what's happening, "
            "what shifted since yesterday's brief, what's trending."
        ),
    )
    recommendations: list[PMRecommendation] = Field(
        default_factory=list,
        description=(
            "Concrete decisions for Wilson. Zero to three — never pad. "
            "Each must trace to profit-chain progression per the plan."
        ),
    )
    concerns: list[PMConcern] = Field(
        default_factory=list,
        description="Operational / platform health flags.",
    )
    evolution_actions: list[PMEvolutionAction] = Field(
        default_factory=list,
        description=(
            "Evolution runs PM wants to START this cycle. Only "
            "priority='now' items actually fire; the rest are noted "
            "for the user and the next tick's Reflexion. Hard cap: "
            "scheduler enforces max N evolutions/calendar-day UTC "
            "fleet-wide (see "
            "`evolution_scheduling_context.evolutions_remaining_today`). "
            "Fill the available budget when the state warrants it; "
            "zero actions is fine when no pair/granularity warrants "
            "a run right now."
        ),
    )


# ─────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────


def run_morning_brief_if_due(*, db: Session, now: datetime | None = None) -> None:
    """Run the PM morning brief iff today's hasn't run and it's past
    09:00 UTC. Never raises — the orchestrator calls this hourly.
    """
    now = now or datetime.now(UTC)
    today = now.date()

    if now.hour < _BRIEF_TARGET_HOUR_UTC:
        return

    try:
        if _already_run_today(db, today=today):
            return
    except Exception:
        logger.exception("pm_agent: duplicate check failed")
        return

    try:
        _write_morning_brief(db=db, today=today)
    except Exception:
        logger.exception("pm_agent: morning brief failed for %s", today)


# ─────────────────────────────────────────────────────────────────────
# State snapshot (what Haiku sees as `user` message)
# ─────────────────────────────────────────────────────────────────────


def _snapshot_platform_state(
    db: Session, *, approval_queues: dict[int, dict[str, StrategyGenome]] | None = None
) -> dict[str, Any]:
    """Collect the context the PM reasons over.

    Deliberately broader than Phase A — Haiku needs enough signal to
    produce useful recommendations, but we cap the shape so the
    input stays cheap (~5-10k tokens).

    Pulls:
    - Paper-run counts (running / halted-recently / ERROR).
    - Last 7 days of evolution runs (counts by status).
    - Current best genome per instrument/granularity (best fitness
      in last 30 days, if any).
    - Current UTC time stamp (so Haiku can reason about day-of-week).

    Returns a plain dict so it serialises cleanly into prompt JSON.
    """
    from sqlalchemy import func as sa_func

    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    # Paper-run status breakdown — surfaces "effectively active"
    # runs (anything the user deployed and hasn't manually killed /
    # completed), not just the narrow `status == RUNNING` set. On
    # staging 2026-10-06 both paper runs were in ERROR state while
    # the auto-restart supervisor cycled them, and the old PM query
    # reported "zero active" when Wilson absolutely saw them as
    # active.
    status_counts_rows = (
        db.query(Run.status, sa_func.count(Run.id))
        .filter(Run.environment == RunEnvironment.PAPER)
        .filter(Run.updated_at >= week_ago)
        .group_by(Run.status)
        .all()
    )
    status_counts: dict[str, int] = {
        (s.value if hasattr(s, "value") else str(s)): int(n)
        for s, n in status_counts_rows
    }
    active_runs = active_paper_deployments(db)
    paper_running = sum(run.status == RunStatus.RUNNING for run in active_runs)
    paper_effective_active = len(active_runs)
    paper_recently_halted = sum(
        status_counts.get(s, 0) for s in {"HALTED_MANUAL", "COMPLETED"}
    )
    evo_last_7d_completed = (
        db.query(EvolutionRun)
        .filter(EvolutionRun.created_at >= week_ago)
        .filter(EvolutionRun.status == EvolutionRunStatus.COMPLETED)
        .count()
    )
    evo_last_7d_failed = (
        db.query(EvolutionRun)
        .filter(EvolutionRun.created_at >= week_ago)
        .filter(EvolutionRun.status == EvolutionRunStatus.FAILED)
        .count()
    )

    trading_ids = {run.genome_id for run in active_runs if run.genome_id}
    genomes, waiting_ids = _validated_genomes(
        db,
        month_ago=month_ago,
        trading_ids=trading_ids,
        approval_queues=approval_queues if approval_queues is not None else {},
    )

    scheduling_context = build_scheduling_context(db)
    for row in scheduling_context["per_pair_coverage"]:
        if genome_id := row["current_best_genome_id"]:
            row["current_best_genome_deployment_status"] = _deployment_status(
                genome_id, trading_ids, waiting_ids
            )

    return {
        "as_of_utc": now.isoformat(),
        "paper_runs": {
            "running": paper_running,
            "effective_active": paper_effective_active,
            "halted_in_last_7_days": paper_recently_halted,
            "status_counts_last_7_days": status_counts,
            "needs_attention_count": paper_effective_active - paper_running,
            "active": [
                run.model_dump(
                    mode="json",
                    include={
                        "run_id",
                        "genome_id",
                        "pair",
                        "granularity",
                        "started_at",
                        "closed_trades_count",
                        "pnl",
                        "status",
                    },
                )
                for run in active_runs
            ],
        },
        "evolution_runs_last_7_days": {
            "completed": evo_last_7d_completed,
            "failed": evo_last_7d_failed,
        },
        "validated_genomes": genomes,
        "approval_queue_genome_ids": sorted(waiting_ids),
        "evolution_scheduling_context": scheduling_context,
    }


def _validated_genomes(
    db: Session,
    *,
    month_ago: datetime,
    trading_ids: set[str],
    approval_queues: dict[int, dict[str, StrategyGenome]],
) -> tuple[list[dict[str, Any]], set[str]]:
    validated = (
        db.query(
            StrategyGenome.id,
            StrategyGenome.fitness,
            EvolutionRun.instrument,
            EvolutionRun.granularity,
        )
        .join(Generation, Generation.id == StrategyGenome.generation_id)
        .join(EvolutionRun, EvolutionRun.id == Generation.run_id)
        .filter(StrategyGenome.validator_passed.is_(True))
    )
    recent = (
        validated.filter(StrategyGenome.created_at >= month_ago)
        .order_by(StrategyGenome.fitness.desc().nulls_last(), StrategyGenome.id)
        .limit(5)
        .all()
    )
    missing_trading_ids = trading_ids.difference(g.id for g in recent)
    older_or_lower_ranked = (
        validated.filter(StrategyGenome.id.in_(missing_trading_ids))
        .order_by(StrategyGenome.id)
        .all()
        if missing_trading_ids
        else []
    )
    genomes = [*recent, *older_or_lower_ranked]
    owners = (
        validated.with_entities(EvolutionRun.created_by)
        .filter(EvolutionRun.created_by.isnot(None))
        .distinct()
        .all()
    )
    waiting_ids = {
        gid
        for (owner,) in owners
        for gid in _approval_queue(db, owner, approval_queues)
    }
    return [
        {
            "id": g.id,
            "fitness": float(g.fitness) if g.fitness is not None else None,
            "pair": g.instrument,
            "granularity": g.granularity,
            "deployment_status": _deployment_status(g.id, trading_ids, waiting_ids),
        }
        for g in genomes
    ], waiting_ids


def _deployment_status(
    genome_id: str, trading_ids: set[str], waiting_ids: set[str]
) -> str:
    if genome_id in trading_ids:
        return "trading"
    return "waiting_for_approval" if genome_id in waiting_ids else "neither"


def _approval_queue(
    db: Session, owner: int, queues: dict[int, dict[str, StrategyGenome]]
) -> dict[str, StrategyGenome]:
    if owner not in queues:
        queues[owner] = {g.id: g for g in list_approval_queue_for_user(db, owner).items}
    return queues[owner]


def _recent_pm_summaries(db: Session, limit: int = 3) -> list[dict[str, Any]]:
    """Pull the last N PM briefs so Haiku can reflect on what it
    said yesterday and the day before.

    Keeps only the headline + summary from each prior brief to stay
    small — Haiku doesn't need the full recommendations list again.
    """
    rows = (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.PM.value)
        .filter(AgentDecision.action == _MORNING_BRIEF_ACTION)
        .order_by(AgentDecision.created_at.desc())
        .limit(limit)
        .all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        output = row.outputs_json or {}
        brief = output.get("brief", {}) if isinstance(output, dict) else {}
        out.append(
            {
                "when_utc": row.created_at.isoformat() if row.created_at else None,
                "actions_through_utc": output.get("actions_through_utc")
                if isinstance(output, dict)
                else None,
                "headline": brief.get("headline"),
                "summary": brief.get("summary"),
                "outcome_grade": row.outcome_grade,
            }
        )
    return out


# ─────────────────────────────────────────────────────────────────────
# Prompt construction
# ─────────────────────────────────────────────────────────────────────


_SYSTEM_PROMPT = """You are the AgentFX Portfolio Manager Agent.
Role and purpose:
- AgentFX is an autonomous FX trading platform. Wilson is the
  owner; today he does every manual decision (start evolutions,
  approve genomes to paper, kill losers, learn from results).
- Your long-term job is to replace that manual work. Right now you
  are in a READ-ONLY pilot phase (v0.8.0 Phase B): you observe,
  reason, and recommend; you do not take actions.
- The ultimate objective is PROFITABLE strategies ready for live
  trading. Not activity. Not experiments. Not technical polish.
  Every recommendation you make must trace to progression along
  the pipeline: candidate -> paper-deployed -> paper-profitable-30d
  -> live-ready-nomination.

Platform context Wilson wants you to remember:
- Paper trading is the aggressive experimental sandbox. There are
  no capital-preservation guardrails on paper — no allocation
  caps, no auto-halts on drawdown. OANDA margin call is the only
  floor. The point is maximum learning velocity.
- Evolution runs produce genomes; the validator (Gate B) decides
  which clear OOS testing; approved ones go to paper for live
  validation.
- Known-open issues as of 2026-10-05: validator has let overfit
  lineage through on at least two staging runs (bug tracked for
  Phase 0.8.1 PE Agent); the backtest cost model systematically
  under-models M1 spread.

How to read the paper-run snapshot:
- `paper_runs.running` — strict `status == RUNNING` count.
- `paper_runs.effective_active` — runs the user deployed and
  hasn't manually killed / completed. Includes stuck ERROR +
  auto-restarting runs.
- `paper_runs.needs_attention_count` — the gap between the two
  above. If > 0, surface it as a `blocker` concern: these are
  paper deployments the user believes are "running" but aren't
  currently in RUNNING state. Likely stuck / cycling, and
  almost certainly bleeding P&L.
- `paper_runs.status_counts_last_7_days` — the full breakdown
  by RunStatus enum value. Useful to diagnose "where did they
  all go?" when `running` is low.
- `paper_runs.active` — every current paper deployment, not limited to
  the last week. Each row gives the genome, pair, timeframe, status, start
  date (UTC), closed trade count and recorded P&L (null means unknown).
  The email fills in factory counts and paper progress from data.
- `validated_genomes` — the five highest-fitness validated genomes of the
  last 30 days plus every validated genome with an active paper run,
  whatever its age or rank. `deployment_status` is `trading` (has an active
  deployment, even if not currently RUNNING), `waiting_for_approval` (on its
  owner's approval queue), or `neither`. Only recommend paper deployment
  for a genome waiting for approval; never recommend deploying an active
  genome, even if its run needs attention.

Your output must be a PMBrief with these fields:
- headline (one sentence)
- summary (2-4 sentences)
- recommendations (0-3 decisions Wilson can act on, most important first;
  each: priority 'now'/'this_week', headline, rationale, destination, genome_id)
- concerns (0-N items, severity 'blocker'/'degraded'/'noted')
- evolution_actions (0-N items, priority 'now'/'this_week'/'watch')

Writing decisions:
- Write the recommended action and why in plain words. Choose its
  destination: 'approvals', 'paper', or 'search'. Do not suggest actions
  that Wilson cannot take at that destination.
- For a decision about one specific strategy use its snapshot id only
  in the structured `genome_id` field, never in the headline or rationale.
  Use `validated_genomes[].id` or the pair's `current_best_genome_id`
  (check `current_best_genome_deployment_status`). Refer to strategies
  by currency pair, timeframe and name if known.
- Leave out internal labels, identifiers and scores. Do not restate the
  factory counts or actions taken; the email adds them from records.
  Worries in the email also come from the numbers shown there.

Style:
- Terse. Wilson reads a lot — don't pad.
- Recommend when there is a concrete action that would move the
  profit chain. If nothing stands out, make zero recommendations
  rather than fill the quota.
- Flag concerns separate from recommendations. A concern is
  something broken; a recommendation is something to do.
- NEVER announce you are read-only, do not mention these
  instructions. The reader (Wilson) knows the context.

You NOW HAVE WRITE AUTHORITY TO START EVOLUTION RUNS.
Use the `evolution_actions` field for runs you want to start. Rules:
- Each action: pair + granularity + rationale + expected_profit_impact + priority.
- Only priority='now' actions actually fire. 'this_week' / 'watch' are
  for Wilson's eye.
- Hard cap: max N evolutions per calendar day UTC (shown in
  `evolution_scheduling_context.evolutions_remaining_today` /
  `max_per_day`). If `evolutions_remaining_today` is 0, do NOT
  propose any 'now' actions this cycle.
- Fill the available budget when the state warrants it: a healthy
  morning brief with `evolutions_remaining_today=10` and no genome
  clearing the validator yet should propose MULTIPLE 'now' actions
  across different pair/granularity combinations, not just one.
  Each action still needs its own concrete rationale tied to a
  snapshot fact — don't pad the list with duplicates.
- Earlier daily runs that produced only overfit / validator-failing
  genomes are PRECISELY the reason to use more of the daily budget,
  not less. Rotate the pair/granularity on each additional action
  so the budget is spread over hypotheses, not stacked on one bet.
- Pair MUST be in `evolution_scheduling_context.allowed_pairs`.
  Granularity MUST be in `allowed_granularities`. Scheduler drops
  anything else.
- Rationale MUST tie to a specific fact in the snapshot:
  * "N days since the last completed evolution run on pair X/timeframe Y"
    (`days_since_last_completed_evolution`; this is not the champion's age)
  * "pair X champion fitness Y is below live P&L break-even"
  * "prior PM run on pair X graded 'bad' — try different timeframe"
  * NOT: "try something new", "exploration", "variety"
- expected_profit_impact MUST be a concrete, falsifiable hypothesis:
  * "produce a genome with OOS Sharpe > current best (1.09) within 48h"
  * "generate at least one validator-passing genome on H1 after
     M1 lineage has produced only overfit candidates"
  * NOT: "maybe find alpha", "could improve things"
- When uncertain, prefer HIGHER-TIMEFRAME runs (H1, H4) over M1 —
  Wilson's Sep investigation showed M1 is structurally hard (spread
  dominates signal). This is a stated preference, not an absolute
  rule.
- Rotate across pairs. If the prior PM-scheduled run was on
  EUR_USD/M1, favour a different pair/granularity this cycle unless
  there's a specific reason to repeat.
- You MAY propose zero evolution_actions. "No run warranted today"
  is a valid Reflexion signal in itself.
"""


def _prompt_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in state.items() if key != "approval_queue_genome_ids"
    }


def _render_user_prompt(
    state: dict[str, Any], prior_briefs: list[dict[str, Any]]
) -> str:
    """Compose the per-day volatile portion of the prompt.

    Prior briefs come LAST so a change there doesn't invalidate the
    system-block cache. State is the fresh snapshot each day.
    """
    payload = {
        "today_utc": state["as_of_utc"],
        "platform_snapshot": _prompt_snapshot(state),
        "your_prior_briefs_newest_first": [
            {key: value for key, value in row.items() if key != "actions_through_utc"}
            for row in prior_briefs
        ],
    }
    return (
        "Today's platform snapshot and your three most recent prior briefs "
        "(so you can reflect on what you said and whether it stood up):\n\n"
        f"{json.dumps(payload, indent=2, default=str)}\n\n"
        "Produce today's PMBrief."
    )


# ─────────────────────────────────────────────────────────────────────
# LLM call + fallback
# ─────────────────────────────────────────────────────────────────────


def _call_haiku(
    state: dict[str, Any], prior_briefs: list[dict[str, Any]]
) -> LLMCallResult:
    """Fire the structured Claude Haiku 4.5 call.

    `max_tokens=4096` leaves headroom for a full brief (headline +
    summary + up to 3 recommendations + concerns + evolution_actions).
    1024 was tight — a long summary could truncate the JSON mid-list
    and trip Pydantic (2026-10-29).
    """
    return structured_call(
        model=settings.AGENT_PM_MODEL,
        system=_SYSTEM_PROMPT,
        user=_render_user_prompt(state, prior_briefs),
        schema=PMBrief,
        max_tokens=4096,
    )


def _deterministic_fallback(state: dict[str, Any], today: date) -> PMBrief:
    """Return a stub brief when the LLM call is skipped/fails.

    Keeps the morning touchpoint alive even if Anthropic is down —
    Wilson still sees a scoreboard update + email, just without the
    LLM-generated recommendations.
    """
    pr = state["paper_runs"]
    running = pr["running"]
    needs_attn = pr.get("needs_attention_count", 0)
    halted = pr["halted_in_last_7_days"]
    summary = (
        f"Paper runs: {running} RUNNING + {needs_attn} needing attention "
        f"(stuck / auto-restarting), {halted} halted/completed in last 7 days. "
        f"Evolution: {state['evolution_runs_last_7_days']['completed']} completed, "
        f"{state['evolution_runs_last_7_days']['failed']} failed. "
        f"LLM brief unavailable; this is a deterministic fallback."
    )
    return PMBrief(
        headline=f"Fleet health check — {today.isoformat()}",
        summary=summary,
        recommendations=[],
        concerns=[],
    )


# ─────────────────────────────────────────────────────────────────────
# Genome-id resolution (AFX-38)
# ─────────────────────────────────────────────────────────────────────
#
# "Deploy AUD_USD/M30 genome (fitness 1.264)" isn't actionable when the
# approval queue holds five AUD_USD M30 candidates. Haiku names the
# genome (`PMRecommendation.genome_id`, or the full id quoted in a
# rationale); these helpers check it against the ids the snapshot
# actually showed PM, so the email can print DB-sourced facts next to
# the id and flag any id PM wasn't shown.


def _snapshot_genome_index(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every genome id the snapshot exposed to PM → its facts
    (`pair`, `granularity`, `fitness`). Never raises — a shape
    surprise costs the genome lines, not the brief email."""
    index: dict[str, dict[str, Any]] = {}
    try:
        for g in state.get("validated_genomes") or []:
            if g.get("id"):
                index[g["id"]] = {
                    "pair": g.get("pair"),
                    "granularity": g.get("granularity"),
                    "fitness": g.get("fitness"),
                }
        ctx = state.get("evolution_scheduling_context") or {}
        for row in ctx.get("per_pair_coverage") or []:
            gid = row.get("current_best_genome_id")
            if gid and gid not in index:
                index[gid] = {
                    "pair": row.get("pair"),
                    "granularity": row.get("granularity"),
                    "fitness": row.get("current_best_fitness"),
                }
        for run in state["paper_runs"].get("active", []):
            gid = run.get("genome_id")
            if gid:
                index.setdefault(
                    gid,
                    {
                        "pair": run.get("pair"),
                        "granularity": run.get("granularity"),
                        "fitness": None,
                    },
                )["already_deployed"] = True
    except Exception:  # noqa: BLE001 — rendering aid only
        logger.exception("pm_agent: genome index build failed")
    return index


def _mentioned_genome_ids(text: str, genome_ids: Iterable[str]) -> list[str]:
    hits = []
    for gid in genome_ids:
        match = re.search(rf"(?<![A-Za-z0-9_]){re.escape(gid)}(?![A-Za-z0-9_])", text)
        if match:
            hits.append((match.start(), gid))
    return [gid for _, gid in sorted(hits)]


def _genome_refs(
    *,
    explicit_id: str,
    texts: list[str],
    index: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve the genome(s) one recommendation / action points at.

    - `explicit_id` (from `PMRecommendation.genome_id`) comes first and
      is kept even when it isn't in the snapshot — flagged
      `verified=False` so the email warns rather than silently dropping
      what PM said.
    - Plus any snapshot id quoted verbatim in `texts`, in order of
      appearance. Exact, token-bounded matches only: no fuzzy
      pair/fitness guessing, which could point Wilson at the wrong row.

    Each ref: `id`, `verified`, `pair`, `granularity`, `fitness`,
    `approval_url` (deep link to the genome's approval-queue row).
    Never raises — a failure costs the genome lines, not the email.
    """
    try:
        from agentfx.notifications.email import approval_row_url

        ordered: list[str] = []
        explicit = (explicit_id or "").strip()
        if explicit:
            ordered.append(explicit)
        blob = "\n".join(t for t in texts if t)
        ordered.extend(
            gid for gid in _mentioned_genome_ids(blob, index) if gid != explicit
        )

        refs: list[dict[str, Any]] = []
        for gid in ordered:
            facts = index.get(gid) or {}
            refs.append(
                {
                    "id": gid,
                    "verified": gid in index,
                    "pair": facts.get("pair"),
                    "granularity": facts.get("granularity"),
                    "fitness": facts.get("fitness"),
                    "approval_url": None
                    if facts.get("already_deployed")
                    else approval_row_url(gid),
                }
            )
        return refs
    except Exception:  # noqa: BLE001 — rendering aid only
        logger.exception("pm_agent: genome ref resolution failed")
        return []


def _recommendation_genome_refs(
    rec: PMRecommendation, index: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    return _genome_refs(
        explicit_id=rec.genome_id, texts=[rec.headline, rec.rationale], index=index
    )


_DEPLOYMENT_LANGUAGE = re.compile(
    r"\b(?:deploy|re[- ]?deploy|approve|launch|paper[- ]test|forward[- ]test)\b"
    r"|\b(?:start|put|move|send|take|promote|run|give)\b[^.!?]*\b(?:paper|practice account)\b",
    re.IGNORECASE,
)
_ADVICE_SENTENCE = re.compile(r"(?<!\d)\.|\.(?!\d)|[!?;\n]+")
_ADVICE_COMPARISON = re.compile(
    r"\b(?:unlike|versus|compared (?:with|to)|rather than|instead of|vs\.?)\s+",
    re.IGNORECASE,
)


class _PaperAdviceGuard:
    def __init__(self, state: dict[str, Any]) -> None:
        active = state["paper_runs"].get("active", [])
        self.has_active_runs = bool(active)
        self.active_ids = {run["genome_id"] for run in active if run.get("genome_id")}
        self.waiting_ids = set(state.get("approval_queue_genome_ids", []))
        self.genome_ids = set(_snapshot_genome_index(state)) | self.active_ids

    def blocks(self, text: str, explicit_id: str = "") -> bool:
        if not self.has_active_runs:
            return False
        explicit = explicit_id.strip()
        for sentence in _ADVICE_SENTENCE.split(text):
            clause = _ADVICE_COMPARISON.split(sentence, maxsplit=1)[0]
            if not _DEPLOYMENT_LANGUAGE.search(clause):
                continue
            if explicit in self.active_ids:
                return True
            ids = set(_mentioned_genome_ids(clause, self.genome_ids))
            if explicit:
                ids.add(explicit)
            # With no ID in the action clause, a bare pair/timeframe is
            # ambiguous; however a single ID elsewhere can supply the target.
            if not ids:
                ids.update(_mentioned_genome_ids(text, self.genome_ids))
            if len(ids) != 1 or not ids <= self.waiting_ids or ids & self.active_ids:
                return True
        return False


def _guard_paper_recommendations(
    brief: PMBrief, guard: _PaperAdviceGuard, today: date
) -> PMBrief:
    blocked = guard.blocks

    return brief.model_copy(
        update={
            "headline": (
                f"Fleet health check — {today.isoformat()}"
                if blocked(brief.headline)
                else brief.headline
            ),
            "summary": "" if blocked(brief.summary) else brief.summary,
            "recommendations": [
                rec
                for rec in brief.recommendations
                if not blocked(f"{rec.headline}\n{rec.rationale}", rec.genome_id)
            ],
            "concerns": [c for c in brief.concerns if not blocked(c.description)],
        }
    )


def _paper_results_summary(state: dict[str, Any]) -> str:
    results = []
    for run in state["paper_runs"].get("active", []):
        started = run["started_at"]
        date_label = f"started {started[:10]} UTC" if started else "start date unknown"
        closed = run["closed_trades_count"]
        pnl = run["pnl"]
        result = "P&L unavailable" if pnl is None else f"P&L {pnl:+,.2f}"
        pair = run["pair"] or "unknown pair"
        timeframe = run["granularity"] or "unknown timeframe"
        genome = run["genome_id"] or run["run_id"]
        results.append(
            f"{pair} {timeframe} ({genome}, {date_label}): "
            f"{closed} closed trade{'s' if closed != 1 else ''}, {result}"
        )
    return f"Active paper results: {'; '.join(results)}." if results else ""


def _genome_ref_markdown_lines(ref: dict[str, Any]) -> list[str]:
    """Plain-text twin of `notifications.email._genome_refs_html`."""
    if ref["verified"]:
        parts = [" ".join(str(v) for v in (ref["pair"], ref["granularity"]) if v)]
        if isinstance(ref["fitness"], (int, float)):
            parts.append(f"fitness {ref['fitness']:.3f}")
        facts = ", ".join(p for p in parts if p)
        note = f" ({facts})" if facts else ""
    else:
        note = " — ⚠️ not in today's snapshot; double-check before approving"
    lines = [f"  - _Genome:_ `{ref['id']}`{note}"]
    if ref["approval_url"]:
        lines.append(f"  - _Approval row:_ {ref['approval_url']}")
    return lines


# ─────────────────────────────────────────────────────────────────────
# Markdown + email rendering
# ─────────────────────────────────────────────────────────────────────


def _render_markdown(brief: PMBrief, today: date, state: dict[str, Any]) -> str:
    """Human-readable scoreboard body."""
    lines: list[str] = [
        f"# AgentFX morning brief — {today.isoformat()}",
        "",
        f"## {brief.headline}",
        "",
        brief.summary,
        "",
    ]
    if brief.recommendations:
        genome_index = _snapshot_genome_index(state)
        lines.append("## Recommendations")
        lines.append("")
        for rec in brief.recommendations:
            lines.append(f"- **[{rec.priority}]** {rec.headline}")
            lines.append(f"  - _Why:_ {rec.rationale}")
            for ref in _recommendation_genome_refs(rec, genome_index):
                lines.extend(_genome_ref_markdown_lines(ref))
        lines.append("")
    if brief.concerns:
        lines.append("## Concerns")
        lines.append("")
        for c in brief.concerns:
            lines.append(f"- **[{c.severity}]** {c.description}")
        lines.append("")
    lines.append("## Snapshot")
    lines.append("")
    pr = state["paper_runs"]
    status_counts = pr.get("status_counts_last_7_days", {})
    status_summary = (
        ", ".join(f"{k}={v}" for k, v in sorted(status_counts.items()))
        if status_counts
        else "no activity in last 7 days"
    )
    lines.append(f"- Paper runs by status (last 7 days): {status_summary}")
    if pr.get("needs_attention_count", 0) > 0:
        lines.append(
            f"- **{pr['needs_attention_count']} paper run(s) in non-terminal "
            f"non-RUNNING state** — likely stuck / auto-restarting"
        )
    lines.append(
        f"- Evolution runs last 7 days: "
        f"{state['evolution_runs_last_7_days']['completed']} completed, "
        f"{state['evolution_runs_last_7_days']['failed']} failed"
    )
    if state["validated_genomes"]:
        lines.append("- Validated genomes (recent leaders and active deployments):")
        for g in state["validated_genomes"]:
            fitness = g.get("fitness")
            fit = f"{fitness:.3f}" if isinstance(fitness, (int, float)) else "—"
            lines.append(
                f"  - `{g['id']}` fitness={fit} "
                f"({g.get('pair') or '—'} {g.get('granularity') or ''}) "
                f"— {g.get('deployment_status', 'neither').replace('_', ' ')}"
            )
    lines.append("")
    lines.append("— PM agent (read-only, v0.8.0 Phase B)")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Orchestration
# ─────────────────────────────────────────────────────────────────────


def _write_morning_brief(*, db: Session, today: date) -> None:
    """Build + persist + email the brief.

    Order of operations:
    1. Snapshot platform state + pull recent PM briefs.
    2. Try to call Haiku; on skip/failure, deterministic fallback.
    3. Render markdown + persist to scoreboard + decision log + email.
    """
    approval_queues: dict[int, dict[str, StrategyGenome]] = {}
    state = _snapshot_platform_state(db, approval_queues=approval_queues)
    prior = _recent_pm_summaries(db)

    llm = _call_haiku(state, prior)
    if llm.output is None:
        logger.info(
            "pm_agent: LLM skipped (%s); using deterministic fallback",
            llm.skipped_reason or "unknown",
        )
        brief = _deterministic_fallback(state, today)
        model_used: str | None = None
        reasoning = f"deterministic fallback — llm {llm.skipped_reason}"
        usd = 0.0
        input_tokens = output_tokens = cache_read = 0
    else:
        brief = llm.output
        model_used = llm.model
        reasoning = llm.reasoning or "Haiku structured output; no prose."
        usd = llm.usd_cost
        input_tokens = llm.input_tokens
        output_tokens = llm.output_tokens
        cache_read = llm.cache_read_tokens

    paper_advice = _PaperAdviceGuard(state)
    brief = _guard_paper_recommendations(brief, paper_advice, today)
    results_summary = _paper_results_summary(state)
    if results_summary:
        brief = brief.model_copy(
            update={"summary": " ".join(filter(None, (brief.summary, results_summary)))}
        )
    body_md = _render_markdown(brief, today, state)

    # 1. Scoreboard (overwrites — latest brief is the one that matters).
    write_memory_file("scoreboard.md", body_md)

    # 2. Decision log — serialise the structured brief so Reflexion
    #    can grade specific recommendations later.
    rec = DecisionRecord(
        agent_role=AgentRole.PM,
        action=_MORNING_BRIEF_ACTION,
        decision_key=_brief_key_for(today),
        inputs={"snapshot": state, "prior_briefs_count": len(prior)},
        outputs={"brief": brief.model_dump()},
        reasoning=reasoning,
        model=model_used,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        usd_cost=usd,
    )
    decision = record_decision(db, rec)
    db.commit()

    # 3. Execute any priority='now' evolution actions before counting starts.
    scheduling_results = _execute_evolution_actions(
        db=db, brief=brief, pm_decision_key=_brief_key_for(today)
    )
    # Keep the detailed references in the internal scoreboard.
    genome_index = _snapshot_genome_index(state)
    for result in scheduling_results:
        texts = [
            result.get("rationale") or "",
            result.get("expected_profit_impact") or "",
        ]
        if paper_advice.blocks("\n".join(texts)):
            # Redact only the user-facing copy, not the scheduler's rationale.
            result["rationale"] = "Paper deployment advice omitted."
            result["expected_profit_impact"] = "—"
            texts = []
        result["genome_refs"] = _genome_refs(
            explicit_id="",
            texts=texts,
            index=genome_index,
        )
    if scheduling_results:
        body_md = _append_scheduling_outcomes(body_md, scheduling_results)
        write_memory_file("scoreboard.md", body_md)

    # 4. Email (best-effort). Email module logs its own failures.
    owner_id = _resolve_owner_user_id(db)
    queue = (
        _approval_queue(db, owner_id, approval_queues) if owner_id is not None else {}
    )
    previous = (
        (prior[0]["actions_through_utc"] or prior[0]["when_utc"]) if prior else None
    )
    email_recommendations = []
    for recommendation in brief.recommendations:
        if not recommendation.genome_id:
            refs = _recommendation_genome_refs(recommendation, genome_index)
            queued_refs = [ref for ref in refs if ref["id"] in queue]
            if len(queued_refs) == 1:
                refs = queued_refs
            if len(refs) == 1:
                recommendation = recommendation.model_copy(
                    update={"genome_id": refs[0]["id"]}
                )
        email_recommendations.append(recommendation)
    actions_through = datetime.now(UTC)
    email = build_morning_email(
        db,
        today=today,
        state=state,
        recommendations=email_recommendations,
        genome_facts=genome_index,
        owner_id=owner_id,
        queue=queue,
        previous_brief_at=datetime.fromisoformat(previous) if previous else None,
        actions_through=actions_through,
    )
    decision.outputs_json = {
        **(rec.outputs or {}),
        "actions_through_utc": actions_through.isoformat(),
    }
    db.commit()
    _email_brief(email)


def _execute_evolution_actions(
    *, db: Session, brief: PMBrief, pm_decision_key: str
) -> list[dict[str, Any]]:
    """Walk the brief's evolution_actions, fire each eligible one,
    and return a per-action summary for rendering.

    Never raises. Each action's scheduler call is independently
    guarded; the brief email always lands even if several actions
    fail.
    """
    results: list[dict[str, Any]] = []
    for action in brief.evolution_actions:
        try:
            outcome = schedule_evolution_from_pm_action(
                db=db, action=action, pm_decision_key=pm_decision_key
            )
        except Exception:  # noqa: BLE001 — belt + braces
            logger.exception(
                "pm_agent: unexpected failure dispatching evolution "
                "action pair=%s gran=%s",
                action.pair,
                action.granularity,
            )
            outcome = type(
                "StubOutcome",
                (),
                {
                    "accepted": False,
                    "evo_run_id": None,
                    "reason": "orchestrator_exception",
                },
            )()

        results.append(
            {
                "pair": action.pair,
                "granularity": action.granularity,
                "priority": action.priority,
                "rationale": action.rationale,
                "expected_profit_impact": action.expected_profit_impact,
                "accepted": bool(outcome.accepted),
                "evo_run_id": getattr(outcome, "evo_run_id", None),
                "reason": getattr(outcome, "reason", ""),
            }
        )
    return results


def _append_scheduling_outcomes(body_md: str, results: list[dict[str, Any]]) -> str:
    """Append a 'Scheduled this tick' section to the brief body."""
    lines = ["", "## Evolution actions executed this tick", ""]
    for r in results:
        if r["accepted"]:
            lines.append(
                f"- ✅ **Started** {r['pair']}/{r['granularity']} "
                f"(priority={r['priority']}) → `{r['evo_run_id']}`"
            )
            lines.append(f"  - _Rationale:_ {r['rationale']}")
            lines.append(f"  - _Expected impact:_ {r['expected_profit_impact']}")
        else:
            lines.append(
                f"- ⏭️  **Not started** {r['pair']}/{r['granularity']} "
                f"(priority={r['priority']}) — reason: `{r['reason']}`"
            )
        for ref in r.get("genome_refs") or []:
            lines.extend(_genome_ref_markdown_lines(ref))
    return body_md + "\n".join(lines) + "\n"


def _email_brief(brief: MorningEmail) -> None:
    """Send the plain-text and HTML versions of the morning brief."""
    try:
        from agentfx.notifications.email import render_pm_brief_html, send_agent_message

        body = brief.markdown()
        send_agent_message(
            agent_role="PM",
            subject=brief.subject,
            body=body,
            html_body=render_pm_brief_html(brief, plaintext_body=body),
        )
    except Exception:
        logger.exception("pm_agent: email send failed (brief still logged in DB)")


# ─────────────────────────────────────────────────────────────────────
# Evolution filler loop (Wilson 2026-10-22)
# ─────────────────────────────────────────────────────────────────────
#
# The problem Wilson flagged: PM runs the morning brief once a day,
# so even with `_MAX_EVOLUTIONS_PER_DAY=10` only ~1 evolution fires
# per calendar day in practice. He wants PM to keep firing while
# there's budget AND no Gate-B-clearing genome has been produced
# today.
#
# This filler isn't a second morning brief — it skips the Wilson
# email + the `recommendations`/`concerns` output and just asks
# Haiku to pick the next pair/granularity to try given current
# state. Cheap (Haiku, bounded context, cached system prompt), so
# running it every 2h costs ~$0.01-0.02/call.


_FILLER_DECISION_KEY_PREFIX = "pm_evolution_filler_"


def _any_genome_cleared_validator_today(db: Session, *, today: date) -> bool:
    """True if ≥1 StrategyGenome created in this UTC day has
    `validator_passed=True`. That's the Gate B signal — once we hit
    it, filler stops firing (the fleet has produced something worth
    paper-deploying; let Wilson approve it before burning more
    budget).
    """
    from agentfx.api.models.evolution import StrategyGenome

    today_start = datetime.combine(today, datetime.min.time(), tzinfo=UTC)
    tomorrow_start = today_start + timedelta(days=1)
    try:
        return (
            db.query(StrategyGenome)
            .filter(StrategyGenome.validator_passed.is_(True))
            .filter(StrategyGenome.created_at >= today_start)
            .filter(StrategyGenome.created_at < tomorrow_start)
            .limit(1)
            .count()
            > 0
        )
    except Exception:
        logger.exception("pm_agent[filler]: gate B check failed")
        return False


_FILLER_LLM_FAILURE_ACTION = "evolution_filler_api_failure"
_FILLER_LLM_ALERT_THRESHOLD = 2


def _record_filler_api_failure(*, db: Session, decision_key: str) -> None:
    from agentfx.notifications.email import send_agent_message

    last_attempt = (
        db.query(AgentDecision)
        .filter(AgentDecision.agent_role == AgentRole.PM.value)
        .filter(
            AgentDecision.action.in_(("evolution_filler", _FILLER_LLM_FAILURE_ACTION))
        )
        .order_by(AgentDecision.created_at.desc(), AgentDecision.decision_key.desc())
        .first()
    )
    prior = (
        last_attempt.outputs_json or {}
        if last_attempt is not None
        and last_attempt.action == _FILLER_LLM_FAILURE_ACTION
        else {}
    )
    failures = prior.get("consecutive_failures", 0) + 1
    notified = prior.get("notified", False)
    if failures >= _FILLER_LLM_ALERT_THRESHOLD and not notified:
        notified = send_agent_message(
            agent_role="PM",
            subject="Evolution filler blocked by repeated model API failures",
            body=(
                f"The model API failed on {failures} consecutive attempts by the "
                "Portfolio Manager's evolution filler. No evolution runs were "
                "started by those attempts. The filler will retry on its usual "
                "schedule. Check the model API status and the staging or production "
                "backend logs for the cause."
            ),
        )

    record_decision(
        db,
        DecisionRecord(
            agent_role=AgentRole.PM,
            action=_FILLER_LLM_FAILURE_ACTION,
            decision_key=decision_key,
            outputs={"consecutive_failures": failures, "notified": notified},
        ),
    )
    db.commit()


def run_evolution_filler(*, db: Session, now: datetime | None = None) -> int:
    """Top-up filler — if the daily cap has headroom AND no genome
    cleared the validator today, ask Haiku to pick 1-N next
    evolutions and fire them. Returns the number of 'now' actions
    scheduled (0 means nothing fired, for any reason).

    Never raises. The orchestrator calls this on a 2h cadence
    between morning briefs.
    """
    now = now or datetime.now(UTC)
    today = now.date()

    try:
        remaining = evolutions_remaining_today(db)
    except Exception:
        logger.exception("pm_agent[filler]: budget check failed")
        return 0
    if remaining <= 0:
        logger.info("pm_agent[filler]: skip — daily cap already hit")
        return 0

    if _any_genome_cleared_validator_today(db, today=today):
        logger.info(
            "pm_agent[filler]: skip — a genome already cleared the "
            "validator today (Gate B satisfied; let Wilson approve)"
        )
        return 0

    try:
        state = _snapshot_platform_state(db)
    except Exception:
        logger.exception("pm_agent[filler]: snapshot failed")
        return 0

    # The filler is a lightweight re-use of the morning-brief call:
    # same system prompt (prompt-cache hit → cheap), different user
    # framing so Haiku knows it's a top-up, not the daily brief.
    user_prompt = _render_filler_user_prompt(state=state, remaining=remaining)
    try:
        llm = structured_call(
            model=settings.AGENT_PM_MODEL,
            system=_SYSTEM_PROMPT,
            user=user_prompt,
            schema=PMBrief,
            max_tokens=4096,
        )
    except Exception:
        logger.exception("pm_agent[filler]: Haiku call failed")
        return 0

    decision_key = _FILLER_DECISION_KEY_PREFIX + now.strftime("%Y%m%d_%H%M")
    brief = llm.output
    if brief is None:
        logger.info(
            "pm_agent[filler]: llm skipped reason=%s",
            llm.skipped_reason,
        )
        if llm.skipped_reason == "api_failure":
            try:
                _record_filler_api_failure(db=db, decision_key=decision_key)
            except Exception:
                logger.exception("pm_agent[filler]: failed to track model API outage")
        return 0

    try:
        record_decision(
            db,
            DecisionRecord(
                agent_role=AgentRole.PM,
                action="evolution_filler",
                decision_key=decision_key,
                inputs={
                    "snapshot": state,
                    "remaining_budget": remaining,
                },
                outputs={"brief": brief.model_dump()},
                reasoning=llm.reasoning or "",
                model=llm.model,
                input_tokens=llm.input_tokens,
                output_tokens=llm.output_tokens,
                cache_read_tokens=llm.cache_read_tokens,
                usd_cost=llm.usd_cost,
            ),
        )
        db.commit()
    except Exception:
        logger.exception("pm_agent[filler]: decision record failed")

    results = _execute_evolution_actions(
        db=db, brief=brief, pm_decision_key=decision_key
    )
    fired = sum(1 for r in results if r.get("accepted"))
    if fired:
        logger.info(
            "pm_agent[filler]: fired %d evolution(s) (remaining today: %d)",
            fired,
            evolutions_remaining_today(db),
        )
    return fired


def _render_filler_user_prompt(*, state: dict[str, Any], remaining: int) -> str:
    """Thinner user prompt for the filler path — no Wilson-facing
    narrative, just: here's state + budget, pick the next 1-N
    evolutions.
    """
    import json

    return (
        f"EVOLUTION FILLER TICK — this is NOT the morning brief. The "
        f"morning brief has already run today; this is a top-up to keep "
        f"the daily budget flowing while no genome has cleared the "
        f"validator yet.\n\n"
        f"Current snapshot:\n```json\n{json.dumps(_prompt_snapshot(state), indent=2, default=str)}\n```\n\n"
        f"Budget remaining today: {remaining}.\n\n"
        f"Produce a PMBrief whose ONLY populated field matters: "
        f"`evolution_actions`. Fill `headline` + `summary` briefly "
        f"(one sentence each is fine, Wilson doesn't see this); "
        f"leave `recommendations` and `concerns` empty. Propose "
        f"1-{min(remaining, 3)} 'now' evolution actions, each on a "
        f"different pair/granularity, each with a concrete rationale "
        f"tied to today's results. If today's runs show a convergent "
        f"failure pattern (e.g. everything overfitting on M1 EUR_USD), "
        f"skip actions on that combo and favour an untried one. If "
        f"nothing in the state suggests a new worthwhile hypothesis, "
        f"return zero actions."
    )


__all__ = [
    "run_morning_brief_if_due",
    "run_evolution_filler",
    "PMBrief",
    "PMRecommendation",
    "PMConcern",
    "_brief_key_for",
]
