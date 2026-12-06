"""Case history derived from Linear and GitHub for the Quant Analyst."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..core.database import Base


class QACaseFile(Base):
    __tablename__ = "qa_case_files"

    issue_id: Mapped[str] = mapped_column(primary_key=True)
    identifier: Mapped[str] = mapped_column(unique=True, index=True)
    title: Mapped[str]
    url: Mapped[str]
    state_name: Mapped[str]
    state_type: Mapped[str]
    outcome: Mapped[str]
    duplicate_of_identifier: Mapped[str | None]
    duplicate_of_issue_id: Mapped[str | None]
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    linear_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    summary_source_hash: Mapped[str]
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    labels: Mapped[list[str]] = mapped_column(JSON)
    linked_prs: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    related_tickets: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    identifiers: Mapped[dict[str, list[str]]] = mapped_column(JSON)
    wilson_comments: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    recent_comments: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    summary_claimed: Mapped[str] = mapped_column(Text)
    summary_cause: Mapped[str] = mapped_column(Text)
    summary_changed: Mapped[str] = mapped_column(Text)
    summary_evidence_distinction: Mapped[str] = mapped_column(Text)
    seen_since_closed_count: Mapped[int] = mapped_column(default=0, server_default="0")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seen_cost_pnl: Mapped[float | None]
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
