import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from .. import models
from ..core.config import settings

logger = logging.getLogger(__name__)

_PROVIDER_EMPTY = "provider_empty"


class VerifiedGapService:
    """Service for managing verified empty gaps."""

    @staticmethod
    def get_verified_gaps(
        db: Session,
        exchange: str,
        instrument: str,
        timeframe: str,
    ) -> set[tuple[datetime, datetime]]:
        """Get verified empty gaps as a set of (gap_start, gap_end) tuples.

        A successful provider response remains evidence while a recheck is
        pending. Legacy records may have been written after failed requests
        and are not evidence, regardless of age.
        """
        rows = (
            db.query(
                models.VerifiedEmptyGap.gap_start,
                models.VerifiedEmptyGap.gap_end,
                models.VerifiedEmptyGap.reason,
            )
            .filter(
                models.VerifiedEmptyGap.exchange == exchange,
                models.VerifiedEmptyGap.instrument == instrument.upper(),
                models.VerifiedEmptyGap.timeframe == timeframe.upper(),
            )
            .all()
        )

        return {
            (row.gap_start, row.gap_end)
            for row in rows
            if row.reason == _PROVIDER_EMPTY
        }

    @staticmethod
    def get_due_rechecks(
        db: Session,
        exchange: str,
        instrument: str,
        timeframe: str,
        limit: int,
    ) -> list[tuple[datetime, datetime]]:
        """Select a bounded batch of the oldest provider-confirmed ranges."""
        gap = models.VerifiedEmptyGap
        cutoff = datetime.now(UTC) - timedelta(days=settings.GAP_REVERIFY_DAYS)
        rows = (
            db.query(gap.gap_start, gap.gap_end)
            .filter(
                gap.exchange == exchange,
                gap.instrument == instrument.upper(),
                gap.timeframe == timeframe.upper(),
                gap.reason == _PROVIDER_EMPTY,
                gap.last_verified_at < cutoff,
            )
            .order_by(gap.last_verified_at, gap.id)
            .limit(limit)
            .all()
        )
        return [(row.gap_start, row.gap_end) for row in rows]

    @staticmethod
    def mark_gap_verified(
        db: Session,
        exchange: str,
        instrument: str,
        timeframe: str,
        gap_start: datetime,
        gap_end: datetime,
    ) -> None:
        """Record a gap as verified empty, or update if it already exists."""
        existing = (
            db.query(models.VerifiedEmptyGap)
            .filter(
                models.VerifiedEmptyGap.exchange == exchange,
                models.VerifiedEmptyGap.instrument == instrument.upper(),
                models.VerifiedEmptyGap.timeframe == timeframe.upper(),
                models.VerifiedEmptyGap.gap_start == gap_start,
                models.VerifiedEmptyGap.gap_end == gap_end,
            )
            .first()
        )

        now = datetime.now(UTC)
        if existing:
            existing.attempt_count += 1
            existing.last_verified_at = now
            existing.reason = _PROVIDER_EMPTY
        else:
            gap = models.VerifiedEmptyGap(
                exchange=exchange,
                instrument=instrument.upper(),
                timeframe=timeframe.upper(),
                gap_start=gap_start,
                gap_end=gap_end,
                gap_duration_seconds=(gap_end - gap_start).total_seconds(),
                attempt_count=1,
                first_verified_at=now,
                last_verified_at=now,
                reason=_PROVIDER_EMPTY,
            )
            db.add(gap)

        db.commit()

    @staticmethod
    def remove_healed_gap(
        db: Session,
        exchange: str,
        instrument: str,
        timeframe: str,
        gap_start: datetime,
        gap_end: datetime,
    ) -> bool:
        """Remove a verified gap when data is successfully backfilled."""
        count = (
            db.query(models.VerifiedEmptyGap)
            .filter(
                models.VerifiedEmptyGap.exchange == exchange,
                models.VerifiedEmptyGap.instrument == instrument.upper(),
                models.VerifiedEmptyGap.timeframe == timeframe.upper(),
                models.VerifiedEmptyGap.gap_start == gap_start,
                models.VerifiedEmptyGap.gap_end == gap_end,
            )
            .delete()
        )
        if count:
            db.commit()
        return count > 0
