import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from agentfx.agents.fleet import qa_digest
from agentfx.api.models import PlatformLogEvent
from agentfx.services import log_redaction, platform_warnings


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("blocked api-key: example key", "example key"),
        ("blocked token=example\nkey", "example\nkey"),
        ("blocked {'password': 'example pass'}", "example pass"),
        ("could not dial postgres://user:unlabeled-pass@host/db", "unlabeled-pass"),
        ("request Authorization: Bearer short-value", "short-value"),
        ("request Bearer another-short-value", "another-short-value"),
        ("found ghp_short_test", "ghp_short_test"),
        ("verify 001-011-91234567-009", "001-011-91234567-009"),
        ("verify account_number=123456", "123456"),
        ("send to user+tag@example.test", "user+tag@example.test"),
        ("Rate limit exceeded for user:1482 (minute limit)", "1482"),
        ("permission denied for user 2948", "2948"),
        ("portal action {'user_id': '3721'}", "3721"),
    ],
)
def test_log_scrubs_credential_shapes_and_personal_details(text, secret):
    sanitized = log_redaction.redact(text)
    assert log_redaction.REDACTED in sanitized
    assert secret not in sanitized


def test_writer_stores_sanitized_application_info_without_changing_qa_counts(
    evidence_db, monkeypatch
):
    monkeypatch.setattr(log_redaction.settings, "OANDA_API_KEY", "test short key")
    log_redaction._configured_secrets.cache_clear()
    engine = evidence_db.get_bind()
    writer = platform_warnings.WarningLogWriter(engine)
    writer.start()
    try:
        for name, level, message, args in (
            ("agentfx.test", logging.INFO, "dispatch retried", ()),
            (
                "agentfx.test",
                logging.WARNING,
                "provider rejected %s",
                ("test short key",),
            ),
            ("agentfx.test", logging.WARNING, "account 001-011-91234567-009", ()),
            ("uvicorn.access", logging.INFO, "GET /?credentials=example", ()),
            ("another_package", logging.INFO, "outside application", ()),
        ):
            writer.handle(
                logging.LogRecord(name, level, __file__, 0, message, args, None)
            )
    finally:
        writer.stop()
        log_redaction._configured_secrets.cache_clear()
    rows = evidence_db.scalars(
        select(PlatformLogEvent).order_by(PlatformLogEvent.id)
    ).all()
    assert [row.message for row in rows] == [
        "dispatch retried",
        "provider rejected [redacted]",
        "account [redacted]",
    ]
    assert platform_warnings.count_warnings(evidence_db, datetime.now(UTC)) == 2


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
