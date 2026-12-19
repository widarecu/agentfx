from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException

from agentfx.adapters.oanda import OandaError
from agentfx.api import models
from agentfx.api.routers import paper, user_credentials
from agentfx.notifications import email
from agentfx.services.paper_runner import _execute_loop, _reconcile_auth_recovery

NOW = datetime(2026, 12, 13, 15, tzinfo=UTC)


def _credentials():
    return models.UserOandaCredentials(
        user_id=7,
        oanda_api_key_encrypted=b"ciphertext",
        oanda_environment=models.OandaEnvironment.PRACTICE,
        auth_rejected_at=NOW,
        auth_rejected_reason="401 OANDA rejected the stored API token",
    )


def _run(status=models.RunStatus.ERROR, stop_reason="OANDA_AUTH_LOST"):
    return models.Run(
        id="run-1",
        user_id=7,
        environment=models.RunEnvironment.PAPER,
        status=status,
        stop_reason=stop_reason,
        pair="EUR_USD",
        parameters={"granularity": "M15"},
    )


def _user():
    return models.User(id=7, email="operator@example.test", role=models.UserRole.TRADER)


def test_public_run_shows_rejection_before_the_terminal_commit():
    run = _run(models.RunStatus.RUNNING, None)
    run.parameters = {
        **run.parameters,
        "stranded_positions": {"trades": [{"trade_id": "t1"}]},
    }
    view = paper._to_public(run, credentials=_credentials())
    assert view.credentials_rejected
    assert view.credentials_rejected_at == NOW
    assert view.stop_reason == "OANDA_AUTH_LOST"
    assert view.stranded_positions == [{"trade_id": "t1"}]
    assert run.stop_reason is None


def test_resume_returns_conflict_without_mutating_the_run(monkeypatch):
    run = _run()
    monkeypatch.setattr(paper.paper_service, "get_paper_run", lambda *_: run)
    db = MagicMock()
    db.query.return_value.filter.return_value.with_for_update.return_value.scalar.return_value = NOW
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as error:
        paper.resume_paper_run_endpoint(run.id, tasks, db, _user())
    assert error.value.status_code == 409
    assert "Settings" in error.value.detail
    assert run.status == models.RunStatus.ERROR
    assert run.stop_reason == "OANDA_AUTH_LOST"
    assert not tasks.tasks
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "verify_ok,has_runs", [(True, True), (True, False), (False, True)]
)
def test_verify_recovers_only_after_success(monkeypatch, verify_ok, has_runs):
    creds = _credentials()
    creds.auth_rejected_notified_at = NOW
    run = _run()
    db = MagicMock()
    db.query(models.Run).filter().order_by().all.return_value = (
        [run] if has_runs else []
    )
    db.autoflush = False
    persisted = {"auth_rejected_at": creds.auth_rejected_at}
    db.flush.side_effect = lambda: persisted.update(
        auth_rejected_at=creds.auth_rejected_at
    )
    db.query(
        models.UserOandaCredentials.auth_rejected_at
    ).filter().with_for_update().scalar.side_effect = lambda: persisted[
        "auth_rejected_at"
    ]
    monkeypatch.setattr(user_credentials, "_load_credentials", lambda *_: creds)
    monkeypatch.setattr(
        user_credentials, "decrypt_secret", lambda *_: "synthetic-token"
    )
    client = MagicMock()
    if verify_ok:
        client.list_accounts.return_value = []
    else:
        client.list_accounts.side_effect = OandaError("401 synthetic-token")
    monkeypatch.setattr("agentfx.adapters.oanda.OandaClient", lambda **_: client)
    tasks = BackgroundTasks()
    if not verify_ok:
        with pytest.raises(HTTPException) as error:
            user_credentials.verify_my_credentials(tasks, db, _user())
        assert error.value.status_code == 400
        assert "synthetic-token" not in error.value.detail
        assert creds.auth_rejected_at == NOW
        assert run.status == models.RunStatus.ERROR
        assert not tasks.tasks
        return
    response = user_credentials.verify_my_credentials(tasks, db, _user())
    assert (
        creds.auth_rejected_at
        is creds.auth_rejected_reason
        is creds.auth_rejected_notified_at
        is None
    )
    assert response.resumed_run_ids == ([run.id] if has_runs else [])
    assert [task.args for task in tasks.tasks] == ([(run.id,)] if has_runs else [])
    if has_runs:
        assert run.status == models.RunStatus.APPROVED
        assert run.stop_reason is None
        assert run.parameters["stranded_positions"]["halt_reason"] == "OANDA_AUTH_LOST"


def test_verify_skips_accounts_used_by_active_and_newly_resumed_runs(
    monkeypatch, caplog
):
    creds = _credentials()
    occupied, recoverable, duplicate = (_run() for _ in range(3))
    occupied.oanda_account_id = "active-account"
    recoverable.id, duplicate.id = "run-2", "run-3"
    recoverable.oanda_account_id = duplicate.oanda_account_id = "available-account"
    db = MagicMock()
    db.query(models.Run).filter().order_by().all.return_value = [
        occupied,
        recoverable,
        duplicate,
    ]
    db.query(models.Run.oanda_account_id).filter().all.return_value = [
        ("active-account",)
    ]
    resume = MagicMock(side_effect=lambda db, run, **kwargs: run)
    monkeypatch.setattr(user_credentials.paper_service, "resume_paper_run", resume)
    monkeypatch.setattr(user_credentials, "_load_credentials", lambda *_: creds)
    monkeypatch.setattr(
        user_credentials, "decrypt_secret", lambda *_: "synthetic-token"
    )
    client = MagicMock()
    client.list_accounts.return_value = []
    monkeypatch.setattr("agentfx.adapters.oanda.OandaClient", lambda **_: client)

    tasks = BackgroundTasks()
    response = user_credentials.verify_my_credentials(tasks, db, _user())

    assert response.resumed_run_ids == [recoverable.id]
    assert [task.args for task in tasks.tasks] == [(recoverable.id,)]
    assert resume.call_args.args == (db, recoverable)
    resume.assert_called_once()
    assert occupied.id in caplog.text and duplicate.id in caplog.text


@pytest.mark.parametrize(
    "delivery,has_positions", [(True, True), (True, False), (False, True)]
)
def test_single_multipart_alert_per_incident(monkeypatch, delivery, has_positions):
    from agentfx.api.core.config import settings

    creds = _credentials()
    db = MagicMock()
    db.query.side_effect = {
        models.Run: MagicMock(),
        models.Trade: MagicMock(),
    }.__getitem__
    db.query(models.Run).filter().order_by().all.return_value = [_run()]
    db.query(models.Trade).filter().order_by().all.return_value = (
        [models.Trade(run_id="run-1", side="buy", quantity=400, entry_price=1.12)]
        if has_positions
        else []
    )
    monkeypatch.setattr(settings, "NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAIL_TO", "operator@example.test")
    monkeypatch.setattr(
        email, "_infer_portal_base_url", lambda: "https://portal.example.test"
    )
    send = MagicMock(return_value=(delivery, "failed"))
    monkeypatch.setattr(email, "_send_with_one_retry", send)
    email.post_oanda_credentials_rejected_alert(
        db=db, credentials=creds, reason="401 never-include-response-body"
    )
    message = send.call_args.kwargs["msg"]
    for content_type in ("plain", "html"):
        content = message.get_body(preferencelist=(content_type,)).get_content()
        assert "401" in content and "never-include-response-body" not in content
        assert "run-1" in content and "EUR_USD" in content and "M15" in content
        assert "https://portal.example.test/paper/run-1" in content
        assert (
            "https://portal.example.test/settings" in content and "unmanaged" in content
        )
        assert ("400 units @ 1.12" in content) is has_positions
    assert (creds.auth_rejected_notified_at is not None) is delivery
    if delivery:
        email.post_oanda_credentials_rejected_alert(
            db=db, credentials=creds, reason="401"
        )
    send.assert_called_once()


@pytest.mark.parametrize("matched", [True, False])
def test_recovery_keeps_marker_until_open_positions_match(monkeypatch, matched):
    run = _run()
    run.parameters = {
        **run.parameters,
        "stranded_positions": {"halt_reason": "OANDA_AUTH_LOST"},
    }
    db = MagicMock()
    trade = models.Trade(broker_trade_id="123", quantity=400, side="sell")
    db.query(models.Trade).filter().all.return_value = [trade]
    client = MagicMock()
    client.get_open_trades.return_value = [
        {"trade_id": "123", "instrument": "EUR_USD", "units": -400 if matched else -399}
    ]
    reconcile = MagicMock()
    reconcile.return_value.margin_closeout = False
    monkeypatch.setattr(
        "agentfx.services.paper_reconciler.reconcile_broker_transactions", reconcile
    )
    assert _reconcile_auth_recovery(db, run, client) is matched
    reconcile.assert_called_once_with(db=db, run=run, client=client)
    assert ("stranded_positions" not in run.parameters) is matched


@pytest.mark.parametrize("broker_error", [False, True])
def test_recovery_halts_after_five_failed_reconciliations(monkeypatch, broker_error):
    run = _run(models.RunStatus.RUNNING, None)
    run.snapshot_balance = 10_000.0
    run.last_transaction_id = "100"
    marker = {"halt_reason": "OANDA_AUTH_LOST"}
    run.parameters = {**run.parameters, "stranded_positions": marker}
    db = MagicMock()
    trade = models.Trade(broker_trade_id="123", quantity=400, side="sell")
    db.query(models.Trade).filter().all.return_value = [trade]
    client = MagicMock()
    client.get_account_balance.return_value = {"balance": 10_000.0}
    client.get_open_trades.return_value = []
    if broker_error:
        client.get_open_trades.side_effect = OandaError("503 Service unavailable")
    reconcile = MagicMock()
    reconcile.return_value.margin_closeout = False
    monkeypatch.setattr(
        "agentfx.services.paper_reconciler.reconcile_broker_transactions", reconcile
    )
    alert = MagicMock()
    monkeypatch.setattr("agentfx.notifications.post_paper_run_alert", alert)
    sleep = MagicMock()

    _execute_loop(db=db, run=run, client=client, sleep_fn=sleep, max_iterations=6)

    assert reconcile.call_count == client.get_open_trades.call_count == 5
    assert [call.args for call in sleep.call_args_list] == [(5.0,)] * 4
    assert run.status == models.RunStatus.ERROR
    assert run.stop_reason == "RECONCILIATION_MISMATCH"
    assert run.completed_at is not None
    assert run.parameters["stranded_positions"] == marker
    assert trade.exit_timestamp is None
    client.close_all_positions.assert_not_called()
    alert.assert_called_once_with(run=run, reason=run.stop_reason, db=db)


def test_recovery_exits_immediately_after_margin_closeout(monkeypatch):
    run = _run(models.RunStatus.RUNNING, None)
    run.snapshot_balance = 10_000.0
    run.last_transaction_id = "100"
    run.parameters = {
        **run.parameters,
        "stranded_positions": {"halt_reason": "OANDA_AUTH_LOST"},
    }
    db = MagicMock()
    client = MagicMock()
    client.get_account_balance.return_value = {"balance": 10_000.0}
    client.close_all_positions.return_value = {"long_units_closed": 400}
    reconcile = MagicMock()
    reconcile.return_value.margin_closeout = True
    monkeypatch.setattr(
        "agentfx.services.paper_reconciler.reconcile_broker_transactions", reconcile
    )
    alert = MagicMock()
    monkeypatch.setattr("agentfx.notifications.post_paper_run_alert", alert)
    sleep = MagicMock()

    _execute_loop(db=db, run=run, client=client, sleep_fn=sleep, max_iterations=6)

    reconcile.assert_called_once()
    sleep.assert_not_called()
    assert run.status == models.RunStatus.ERROR
    assert run.stop_reason == "MARGIN_CLOSEOUT"
    alert.assert_called_once_with(run=run, reason=run.stop_reason, db=db)
