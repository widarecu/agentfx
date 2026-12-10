"""Durable WARNING+ event timestamps for the QA email."""

import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from threading import Condition, Thread, current_thread

from sqlalchemy import delete, func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentfx.api.models.platform_log_event import PlatformLogEvent

logger = logging.getLogger(__name__)

_WINDOW = timedelta(hours=24)
_RETENTION = timedelta(days=2)
_BUFFER_LIMIT = 1_000
_WAIT_SECONDS = 2
_SHUTDOWN_WAIT_SECONDS = 15


class WarningLogWriter(logging.Handler):
    def __init__(self, bind: Engine):
        super().__init__(level=logging.WARNING)
        self._bind = bind
        self._condition = Condition()
        self._pending: deque[datetime] = deque()
        self._gap: datetime | None = None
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
        if record.name == __name__ or current_thread() is self._thread:
            return
        try:
            timestamp = datetime.fromtimestamp(record.created, tz=UTC)
        except (TypeError, ValueError, OSError, OverflowError):
            timestamp = None
        with self._condition:
            if self._stopping:
                return
            if timestamp is None or len(self._pending) >= _BUFFER_LIMIT:
                self._note_gap(timestamp or datetime.now(UTC))
            else:
                self._pending.append(timestamp)
            self._condition.notify_all()

    def _note_gap(self, timestamp: datetime) -> None:
        self._gap = max(timestamp, self._gap or timestamp)

    def ready(self) -> bool:
        with self._condition:
            return self._condition.wait_for(
                lambda: not (self._pending or self._busy or self._gap),
                timeout=_WAIT_SECONDS,
            )

    def _write(self) -> None:
        prune_at = datetime.now(UTC)
        retried_on_shutdown = False
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._pending or self._gap or self._stopping,
                    timeout=60,
                )
                batch = list(self._pending)
                self._pending.clear()
                gap, self._gap = self._gap, None
                now = datetime.now(UTC)
                if not batch and not gap and (self._stopping or now < prune_at):
                    if self._stopping:
                        return
                    continue
                self._busy = True

            try:
                with self._bind.begin() as connection:
                    rows = [{"created_at": t, "incomplete": False} for t in batch]
                    if gap is not None:
                        rows.append({"created_at": gap, "incomplete": True})
                    if rows:
                        connection.execute(insert(PlatformLogEvent), rows)
                    if now >= prune_at:
                        connection.execute(
                            delete(PlatformLogEvent).where(
                                PlatformLogEvent.created_at < now - _RETENTION
                            )
                        )
                if now >= prune_at:
                    prune_at = now + timedelta(hours=1)
            except SQLAlchemyError:
                logger.warning("Could not store platform warning events")
                with self._condition:
                    self._note_gap(max(max(batch, default=now), gap or now, now))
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
                )
            ).one()
    except SQLAlchemyError:
        logger.warning("Could not read stored platform warning events")
        return None
    return None if gaps else count
