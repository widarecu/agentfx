"""Read-only summaries of QA memory for the analyst email."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from agentfx.agents.fleet.case_files import (
    CaseReadiness,
    read_case_sightings,
    timestamp,
)
from agentfx.api.core.config import settings
from agentfx.integrations import linear_client

logger = logging.getLogger(__name__)
_BY_DESIGN = re.compile(
    r"^(?:(?:this|it) is )?(?:by design|working as designed)(?:[.!:—]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class KnownIssueSighting:
    identifier: str
    url: str
    outcome: str
    closed_at: datetime
    count: int
    cost_pnl: float | None
    example: str

    def details(self) -> str:
        cost = f"{self.cost_pnl:+,.2f}" if self.cost_pnl is not None else "not recorded"
        return (
            f"{self.outcome} on {self.closed_at.date().isoformat()} · "
            f"{self.count} seen since · cost (trade P&L): {cost} · "
            f"latest example: {self.example or 'no evidence detail recorded'}"
        )


@dataclass(frozen=True)
class QAMemorySummary:
    sightings: tuple[KnownIssueSighting, ...] = ()
    weekly_closures: tuple[int, int] | None = None

    def weekly_line(self) -> str:
        prefix = "QA memory miss rate (last 7 days): "
        if self.weekly_closures is None:
            return prefix + "unavailable"
        misses, closed = self.weekly_closures
        if not closed:
            return prefix + "0 QA-filed tickets closed"
        return (
            prefix
            + f"{misses} of {closed} QA-filed tickets closed as Duplicate or Canceled "
            f"({misses / closed:.0%})"
        )


def read_weekly_qa_closures(now: datetime) -> tuple[int, int] | None:
    if settings.AGENT_LINEAR_ENABLED:
        try:
            return linear_client.count_qa_closures(
                linear_client.qa_read_client(),
                settings.AGENT_LINEAR_TEAM_KEY,
                since=now - timedelta(days=7),
                through=now,
            )
        except Exception:
            logger.warning(
                "Cannot read weekly QA closure counts from Linear", exc_info=True
            )
    return None


def build_qa_memory_summary(
    db: Session, readiness: CaseReadiness, weekly_closures: tuple[int, int] | None
) -> QAMemorySummary:
    cases = [
        case
        for case in readiness.cases
        if case.identifier not in readiness.stale
        and case.outcome in {"declined", "fixed"}
    ]
    rows = []
    try:
        with db.begin_nested():
            sightings = read_case_sightings(db, cases)
        for case in cases:
            seen = sightings.get(case.identifier)
            closed_at = timestamp(case.effective_at)
            if seen is None or closed_at is None:
                continue
            outcome = (
                "by design"
                if case.state_name.strip().casefold() == "by design"
                or (
                    case.outcome == "declined"
                    and any(
                        _BY_DESIGN.match(
                            comment["body"].lstrip(" *").replace("**", "").strip()
                        )
                        for comment in (case.wilson_comments or [])
                    )
                )
                else case.outcome
            )
            example = seen.latest_example
            if seen.last_seen_at is not None:
                when = seen.last_seen_at.date().isoformat()
                example = (
                    f"{when}: {example}"
                    if example
                    else f"{when} (no evidence detail recorded)"
                )
            rows.append(
                KnownIssueSighting(
                    case.identifier,
                    case.url,
                    outcome,
                    closed_at,
                    seen.count,
                    seen.cost_pnl,
                    example,
                )
            )
    except Exception:
        logger.warning("Cannot summarize QA case sightings", exc_info=True)
        rows = []
    rows.sort(key=lambda row: (row.outcome != "declined", row.identifier))
    return QAMemorySummary(tuple(rows), weekly_closures)
