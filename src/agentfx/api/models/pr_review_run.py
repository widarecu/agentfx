"""Durable state and spend for independent delivery-pipeline reviews."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from ..core.database import Base


class PRReviewRun(Base):
    __tablename__ = "pr_review_runs"
    __table_args__ = (UniqueConstraint("pr_number", "head_sha"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    pr_number: Mapped[int]
    head_sha: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    interruptions: Mapped[int] = mapped_column(default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[float] = mapped_column(default=0.0)
    model: Mapped[str] = mapped_column(String(100))
    attempt_day: Mapped[date | None] = mapped_column(Date, index=True)
    daily_attempts: Mapped[int] = mapped_column(default=0)
    daily_cost_usd: Mapped[float] = mapped_column(default=0.0)
    pause_day: Mapped[date | None] = mapped_column(Date, index=True)
    verdict: Mapped[str | None] = mapped_column(String(24))
    review_body: Mapped[str | None] = mapped_column(Text)
    pause_notified: Mapped[bool] = mapped_column(default=False)
    feedback_notified: Mapped[bool] = mapped_column(default=False)
    feedback_attempts: Mapped[int] = mapped_column(default=0)
    feedback_linear_sent: Mapped[bool] = mapped_column(default=False)
    feedback_session_done: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
