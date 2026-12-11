import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from agentfx.agents.fleet import qa_digest
from agentfx.services import platform_warnings


def test_digest_counts_stored_warning_and_error_logs_after_restart(
    evidence_db, monkeypatch
):
    now = datetime.now(UTC)
    start = now - timedelta(hours=24)
    engine = evidence_db.get_bind()
    logger = logging.getLogger("test.platform_warnings")

    writer = platform_warnings.WarningLogWriter(engine)
    writer.start()
    try:
        for timestamp, level in (
            (start - timedelta(microseconds=1), logging.WARNING),
            (start, logging.WARNING),
            (now, logging.ERROR),
            (now, logging.CRITICAL),
            (now, logging.INFO),
            (now + timedelta(microseconds=1), logging.WARNING),
        ):
            record = logger.makeRecord(
                logger.name, level, __file__, 0, "not stored", (), None
            )
            record.created = timestamp.timestamp()
            logger.handle(record)
    finally:
        writer.stop()

    restarted = platform_warnings.WarningLogWriter(engine)
    restarted.start()
    monkeypatch.setattr(platform_warnings, "_writer", restarted)
    try:
        with Session(engine) as db:
            digest = qa_digest.build_digest(db, today=now.date(), now=now, runs=[])
            assert "3 warnings in 24h." in digest.platform_line
    finally:
        restarted.stop()


def test_malformed_record_marks_count_unknown_only_inside_window(evidence_db):
    engine = evidence_db.get_bind()
    logger = logging.getLogger("test.platform_warnings")
    writer = platform_warnings.WarningLogWriter(engine)
    writer.start()
    try:
        record = logger.makeRecord(
            logger.name, logging.WARNING, __file__, 0, "", (), None
        )
        record.created = float("nan")
        writer.handle(record)
    finally:
        writer.stop()

    now = datetime.now(UTC)
    assert platform_warnings.count_warnings(evidence_db, now) is None
    assert platform_warnings.count_warnings(evidence_db, now + timedelta(days=1)) == 0


def test_shutdown_retries_incomplete_marker_after_final_batch_write_fails(evidence_db):
    engine = evidence_db.get_bind()
    writer = platform_warnings.WarningLogWriter(engine)
    attempts = 0

    @event.listens_for(engine, "before_cursor_execute")
    def fail_first_insert(connection, cursor, statement, parameters, context, many):
        nonlocal attempts
        if not statement.startswith("INSERT INTO platform_log_events"):
            return
        attempts += 1
        if attempts == 1:
            with writer._condition:
                writer._condition.wait_for(lambda: writer._stopping, timeout=5)
            raise OperationalError(statement, parameters, RuntimeError("write failed"))

    writer.start()
    try:
        logging.getLogger("test.platform_warnings").warning("final warning")
    finally:
        writer.stop()

    assert attempts == 2
    assert platform_warnings.count_warnings(evidence_db, datetime.now(UTC)) is None
