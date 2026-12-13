"""Durable backend logs for evidence, warning counts and QA funding alerts."""

import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from threading import Condition, Thread, current_thread

from sqlalchemy import delete, func, insert, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentfx.api.models.platform_log_event import PlatformLogEvent
from agentfx.services.log_redaction import redact

logger = logging.getLogger(__name__)

_WINDOW = timedelta(hours=24)
LOG_RETENTION = timedelta(days=2)
_BUFFER_LIMIT = 1_000
_WAIT_SECONDS = 2
_SHUTDOWN_WAIT_SECONDS = 15


class FundingEvent(StrEnum):
    DAILY_CAP = "fleet_daily_cap"
    BILLING = "anthropic_billing"

    @property
    def log_extra(self) -> dict[str, str]:
        return {"funding_event": self.value}


class WarningLogWriter(logging.Handler):
    def __init__(self, bind: Engine):
        super().__init__(level=logging.INFO)
        self._bind = bind
        self._condition = Condition()
        self._pending: deque[dict] = deque()
        self._gaps: dict[int, datetime] = {}
        self._busy = False
        self._stopping = False
        self._thread = Thread(target=self._write, name="platform-warnings", daemon=True)

    def start(self) -> None:
        self._thread.start()
        logging.getLogger().addHandler(self)

    def stop(self) -> None:
        logging.getLogger().removeHandler(self)
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
        self._thread.join(timeout=_SHUTDOWN_WAIT_SECONDS)
        if self._thread.is_alive():
            logger.warning("Platform warning events were not drained before shutdown")
        self.close()

    def emit(self, record: logging.LogRecord) -> None:
        severity = (
            logging.WARNING if record.levelno >= logging.WARNING else logging.INFO
        )
        if (
            record.levelno < logging.INFO
            or (severity == logging.INFO and not record.name.startswith("agentfx."))
            or record.name in (__name__, "uvicorn.access")
            or current_thread() is self._thread
        ):
            return
        kind = getattr(record, "funding_event", None)
        if kind not in (FundingEvent.DAILY_CAP, FundingEvent.BILLING):
            kind = None
        try:
            timestamp = datetime.fromtimestamp(record.created, tz=UTC)
        except (TypeError, ValueError, OSError, OverflowError):
            timestamp = None
        try:
            message = redact(record.getMessage())
        except Exception:  # noqa: BLE001
            message = None
        with self._condition:
            if self._stopping:
                return
            if (
                timestamp is None
                or message is None
                or len(self._pending) >= _BUFFER_LIMIT
            ):
                self._note_gap(timestamp or datetime.now(UTC), severity)
            else:
                self._pending.append(
                    {
                        "created_at": timestamp,
                        "incomplete": False,
                        "kind": kind,
                        "level": record.levelno,
                        "component": redact(record.name)[:160],
                        "message": message,
                    }
                )
            self._condition.notify_all()

    def _note_gap(self, timestamp: datetime, severity: int) -> None:
        self._gaps[severity] = max(timestamp, self._gaps.get(severity, timestamp))

    def ready(self) -> bool:
        with self._condition:
            return self._condition.wait_for(
                lambda: not (self._pending or self._busy or self._gaps),
                timeout=_WAIT_SECONDS,
            )

    def _write(self) -> None:
        prune_at = datetime.now(UTC)
        retried_on_shutdown = False
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._pending or self._gaps or self._stopping,
                    timeout=60,
                )
                batch = list(self._pending)
                self._pending.clear()
                gaps, self._gaps = self._gaps, {}
                now = datetime.now(UTC)
                if not batch and not gaps and (self._stopping or now < prune_at):
                    if self._stopping:
                        return
                    continue
                self._busy = True

            try:
                with self._bind.begin() as connection:
                    rows = batch + [
                        {
                            "created_at": timestamp,
                            "incomplete": True,
                            "kind": None,
                            "level": severity,
                            "component": None,
                            "message": None,
                        }
                        for severity, timestamp in gaps.items()
                    ]
                    if rows:
                        connection.execute(insert(PlatformLogEvent), rows)
                    if now >= prune_at:
                        connection.execute(
                            delete(PlatformLogEvent).where(
                                PlatformLogEvent.created_at < now - LOG_RETENTION
                            )
                        )
                if now >= prune_at:
                    prune_at = now + timedelta(hours=1)
            except SQLAlchemyError:
                logger.warning("Could not store platform warning events")
                with self._condition:
                    for row in batch:
                        severity = (
                            logging.WARNING
                            if row["level"] >= logging.WARNING
                            else logging.INFO
                        )
                        self._note_gap(max(row["created_at"], now), severity)
                    for severity, timestamp in gaps.items():
                        self._note_gap(max(timestamp, now), severity)
                    if self._stopping:
                        if retried_on_shutdown:
                            return
                        retried_on_shutdown = True
                    else:
                        self._condition.wait_for(lambda: self._stopping, timeout=5)
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()


_writer: WarningLogWriter | None = None


def start_warning_logging(bind: Engine) -> None:
    global _writer
    if _writer is None:
        _writer = WarningLogWriter(bind)
        _writer.start()


def stop_warning_logging() -> None:
    global _writer
    if _writer is not None:
        _writer.stop()
        _writer = None


def count_warnings(db: Session, now: datetime) -> int | None:
    if _writer is not None and not _writer.ready():
        return None
    try:
        # A failed log query must not abort the digest's transaction.
        with Session(db.get_bind()) as logs:
            count, gaps = logs.execute(
                select(
                    func.count(),
                    func.count().filter(PlatformLogEvent.incomplete.is_(True)),
                )
                .select_from(PlatformLogEvent)
                .where(
                    PlatformLogEvent.created_at >= now - _WINDOW,
                    PlatformLogEvent.created_at <= now,
                    PlatformLogEvent.kind.is_distinct_from(FundingEvent.DAILY_CAP),
                    or_(
                        PlatformLogEvent.level.is_(None),
                        PlatformLogEvent.level >= logging.WARNING,
                    ),
                )
            ).one()
    except SQLAlchemyError:
        logger.warning("Could not read stored platform warning events")
        return None
    return None if gaps else count


def recent_funding_events(
    db: Session, now: datetime, *, since: datetime | None = None
) -> set[FundingEvent]:
    if _writer is not None:
        _writer.ready()
    try:
        with Session(db.get_bind()) as logs:
            kinds = logs.scalars(
                select(PlatformLogEvent.kind)
                .distinct()
                .where(
                    PlatformLogEvent.created_at
                    > (since if since is not None else now - _WINDOW),
                    PlatformLogEvent.created_at <= now,
                    PlatformLogEvent.kind.in_(list(FundingEvent)),
                )
            )
            return {FundingEvent(kind) for kind in kinds}
    except SQLAlchemyError:
        logger.warning("Could not read stored funding events")
        return set()
