"""User OANDA credentials + accounts router (US-019).

Endpoints — all mounted under `/api/v1/users/me/credentials`:

- `GET  /`             → masked view of the caller's credentials
- `PUT  /`             → upsert (encrypts + persists; clears verified)
- `DELETE /`           → 204
- `POST /verify`       → calls OANDA `/v3/accounts` with the caller's
                         key; on success refreshes the cache table and
                         returns the fresh account list
- `GET  /accounts`     → returns the cached account list

Authorization is caller-scoped: every endpoint operates on the current
user's own row. There is no by-id path — a user can only ever touch
their own credentials.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from .. import models, schemas
from ..core.database import get_db
from ..core.secrets import SecretEncryptionError, decrypt_secret, encrypt_secret
from ..services import paper as paper_service
from ..services import user as user_service

logger = logging.getLogger(__name__)

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


def _load_credentials(db: Session, user_id: int) -> models.UserOandaCredentials | None:
    return (
        db.query(models.UserOandaCredentials)
        .filter(models.UserOandaCredentials.user_id == user_id)
        .one_or_none()
    )


def _public_view(
    row: models.UserOandaCredentials,
) -> schemas.UserOandaCredentialsPublic:
    return schemas.UserOandaCredentialsPublic(
        environment=(
            row.oanda_environment.value
            if hasattr(row.oanda_environment, "value")
            else str(row.oanda_environment)
        ),
        verified=row.verified_at is not None,
        verified_at=row.verified_at,
        verify_failure_reason=row.verify_failure_reason,
        auth_rejected_at=row.auth_rejected_at,
        auth_rejected_reason=row.auth_rejected_reason,
        key_version=row.key_version,
        allow_fleet_pool_use=bool(row.allow_fleet_pool_use),
        updated_at=row.updated_at,
    )


def _account_view(
    row: models.UserOandaAccount,
    *,
    active_paper_run_id: str | None = None,
) -> schemas.UserOandaAccountPublic:
    pool_status = (
        row.pool_status.value
        if hasattr(row.pool_status, "value")
        else str(row.pool_status or "free")
    )
    return schemas.UserOandaAccountPublic(
        oanda_account_id=row.oanda_account_id,
        alias=row.alias,
        currency=row.currency,
        last_seen_at=row.last_seen_at,
        active_paper_run_id=active_paper_run_id,
        pool_status=pool_status,
        pool_current_run_id=row.current_run_id,
        pool_in_use_since=row.in_use_since,
        pool_cooling_until=row.cooling_until,
    )


# ─────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────


@router.get(
    "/users/me/credentials",
    response_model=schemas.UserOandaCredentialsPublic,
)
def get_my_credentials(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.UserOandaCredentialsPublic:
    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No OANDA credentials set for this user",
        )
    return _public_view(row)


@router.put(
    "/users/me/credentials",
    response_model=schemas.UserOandaCredentialsPublic,
)
def upsert_my_credentials(
    body: schemas.UserOandaCredentialsUpsert,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.UserOandaCredentialsPublic:
    """Create or replace the caller's credentials.

    Any prior verified state is cleared — the caller must POST /verify
    again after any edit so a stale `verified_at` never survives a key
    change. Cached accounts are dropped for the same reason.
    """
    try:
        encrypted = encrypt_secret(body.oanda_api_key)
    except SecretEncryptionError as e:
        # The exception message is safe to surface (it never contains
        # the key), but we still 500 rather than 400 — encryption
        # failure means the process is mis-provisioned.
        logger.error("credentials upsert: encryption failed (%s)", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server-side encryption is not available",
        ) from e

    row = _load_credentials(db, current_user.id)
    if row is None:
        row = models.UserOandaCredentials(
            user_id=current_user.id,
            oanda_api_key_encrypted=encrypted,
            oanda_environment=models.OandaEnvironment.PRACTICE,
            key_version=1,
        )
        db.add(row)
    else:
        row.oanda_api_key_encrypted = encrypted
        row.oanda_environment = models.OandaEnvironment.PRACTICE
        # Clear verified state so a stale badge doesn't imply that
        # this new key was tested.
        row.verified_at = None
        row.verify_failure_reason = None
        # Cached accounts are stale by definition now — drop.
        for acct in list(row.accounts):
            db.delete(acct)

    db.commit()
    db.refresh(row)
    return _public_view(row)


@router.patch(
    "/users/me/credentials/settings",
    response_model=schemas.UserOandaCredentialsPublic,
)
def patch_my_credentials_settings(
    body: schemas.UserOandaCredentialsSettingsPatch,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.UserOandaCredentialsPublic:
    """Update settings-side flags without rotating the API key.

    AFX-7: this is how the caller flips `allow_fleet_pool_use` from
    the Settings page. Separated from PUT so a low-privilege toggle
    doesn't force the operator to re-paste their token.
    """
    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No OANDA credentials set for this user",
        )

    if body.allow_fleet_pool_use is not None:
        row.allow_fleet_pool_use = body.allow_fleet_pool_use

    db.commit()
    db.refresh(row)
    return _public_view(row)


@router.delete(
    "/users/me/credentials",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_my_credentials(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> Response:
    row = _load_credentials(db, current_user.id)
    if row is None:
        # Idempotent — deleting when there's nothing to delete is not
        # an error state. The wireframes call the "Delete" button a
        # danger action; the frontend renders 204 the same as success.
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/users/me/credentials/verify",
    response_model=schemas.VerifyCredentialsResponse,
)
def verify_my_credentials(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.VerifyCredentialsResponse:
    """Call OANDA `/v3/accounts` with the caller's decrypted key.

    On success:
      - `verified_at` set to now
      - `verify_failure_reason` cleared
      - the returned accounts are upserted into `user_oanda_accounts`;
        rows not seen in this response are pruned so the cache reflects
        exactly what OANDA now says.

    On failure:
      - `verified_at` cleared
      - `verify_failure_reason` set to a sanitised message
      - HTTP 400 with the same message
    """
    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Set credentials before calling /verify",
        )

    # Lazy import so importing this router doesn't drag `requests` /
    # `httpx` in at app-startup time on the code path that doesn't use
    # OANDA (e.g. isolated unit test collection).
    from agentfx.adapters.oanda import OandaClient, OandaError

    encrypted = row.oanda_api_key_encrypted
    try:
        plaintext = decrypt_secret(encrypted)
    except SecretEncryptionError as e:
        logger.error("credentials verify: decrypt failed (%s)", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored credentials cannot be decrypted",
        ) from e

    env_value = (
        row.oanda_environment.value
        if hasattr(row.oanda_environment, "value")
        else str(row.oanda_environment)
    )
    client = OandaClient(api_key=plaintext, environment=env_value)

    try:
        accounts = client.list_accounts()
    except OandaError as e:
        # We deliberately store the error string — but only the class
        # and status-line portion, never a raw response body which
        # could echo back a stray part of the key.
        db.refresh(row, with_for_update=True)
        if row.oanda_api_key_encrypted != encrypted:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="OANDA credentials changed during verification. Verify again.",
            ) from e
        sanitised = str(e).replace(plaintext, "[redacted]")[:400]
        row.verified_at = None
        row.verify_failure_reason = sanitised
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=sanitised,
        ) from e

    db.refresh(row, with_for_update=True)
    if row.oanda_api_key_encrypted != encrypted:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="OANDA credentials changed during verification. Verify again.",
        )

    # Success — refresh the cache table.
    now = datetime.now(UTC)
    existing = {a.oanda_account_id: a for a in row.accounts}
    seen: set[str] = set()
    for acct in accounts:
        aid = acct["account_id"]
        seen.add(aid)
        if aid in existing:
            existing[aid].alias = acct.get("alias")
            existing[aid].currency = acct.get("currency", "USD")
            existing[aid].last_seen_at = now
        else:
            db.add(
                models.UserOandaAccount(
                    user_credentials_id=row.id,
                    oanda_account_id=aid,
                    alias=acct.get("alias"),
                    currency=acct.get("currency", "USD"),
                    last_seen_at=now,
                )
            )
    # Prune anything OANDA no longer reports.
    for aid, cached in existing.items():
        if aid not in seen:
            db.delete(cached)

    row.verified_at = now
    row.verify_failure_reason = None
    row.auth_rejected_at = None
    row.auth_rejected_reason = None
    row.auth_rejected_notified_at = None
    db.flush()
    recoverable = (
        db.query(models.Run)
        .filter(
            models.Run.user_id == current_user.id,
            models.Run.environment == models.RunEnvironment.PAPER,
            models.Run.status == models.RunStatus.ERROR,
            models.Run.stop_reason == "OANDA_AUTH_LOST",
        )
        .order_by(models.Run.created_at, models.Run.id)
        .all()
    )
    occupied_accounts = (
        {
            account_id
            for (account_id,) in db.query(models.Run.oanda_account_id)
            .filter(
                models.Run.user_id == current_user.id,
                models.Run.environment == models.RunEnvironment.PAPER,
                models.Run.status.in_(
                    (models.RunStatus.RUNNING, models.RunStatus.APPROVED)
                ),
                models.Run.oanda_account_id.is_not(None),
            )
            .all()
        }
        if recoverable
        else set()
    )
    resumed_ids = []
    for run in recoverable:
        account_id = run.oanda_account_id
        if account_id in occupied_accounts:
            logger.warning(
                "Skipping OANDA auth recovery for paper run %s: account already in use",
                run.id,
            )
            continue
        resumed = paper_service.resume_paper_run(
            db, run, current_user=current_user, commit=False
        )
        resumed_ids.append(resumed.id)
        if account_id is not None:
            occupied_accounts.add(account_id)
    db.commit()
    db.refresh(row)

    if resumed_ids:
        from ..workers.paper_runner import schedule_paper_run

        for run_id in resumed_ids:
            background_tasks.add_task(schedule_paper_run, run_id)

    return schemas.VerifyCredentialsResponse(
        verified=True,
        verified_at=row.verified_at,
        verify_failure_reason=None,
        accounts=[_account_view(a) for a in row.accounts],
        resumed_run_ids=resumed_ids,
    )


@router.get(
    "/users/me/credentials/accounts",
    response_model=schemas.UserOandaAccountsList,
)
def list_my_accounts(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.UserOandaAccountsList:
    """Return the caller's cached OANDA accounts (last-verified snapshot).

    This is a cheap read used by the deploy modal to render the
    account picker. Live balances are queried separately (US-020 /
    US-022) — they're never cached in AgentFX.
    """
    row = _load_credentials(db, current_user.id)
    if row is None:
        return schemas.UserOandaAccountsList(items=[], verified_at=None)
    # v0.7.x: enrich each row with `active_paper_run_id` so the deploy
    # modal can warn on account collisions BEFORE submit. Uses the
    # same query as `approve_and_deploy`'s exclusivity guard.

    # AFX-7 (2026-11-01 collapse residue): the pre-collapse
    # `release_slot` used to flip IN_USE → COOLING_DOWN with a 1h
    # gate. The new release path goes straight to FREE, but legacy
    # rows left over from before the collapse are stuck in
    # cooling_down because nothing in the live path calls
    # allocate_slot (which is the only caller of the cooldown
    # sweeper). Lazy-sweep on list so the Settings page shows the
    # truthful state without needing a fleet-dispatch call first.
    from agentfx.agents.fleet.account_pool import _sweep_leftover_cooldowns

    swept = _sweep_leftover_cooldowns(db)
    if swept:
        db.commit()
        # Reload the credentials row so `row.accounts` reflects
        # the post-sweep pool_status (otherwise the response goes
        # out with the stale cached pool_status until the next refresh).
        db.refresh(row)

    return schemas.UserOandaAccountsList(
        items=[
            _account_view(
                a,
                active_paper_run_id=_active_run_id_for(
                    db, current_user.id, a.oanda_account_id
                ),
            )
            for a in row.accounts
        ],
        verified_at=row.verified_at,
    )


def _active_run_id_for(db: Session, user_id: int, oanda_account_id: str) -> str | None:
    from ..services import paper as paper_service

    active = paper_service.find_active_paper_run_on_account(
        db, user_id=user_id, oanda_account_id=oanda_account_id
    )
    return active.id if active is not None else None


@router.get("/users/me/credentials/diagnose")
def diagnose_my_credentials(
    account_id: str,
    instrument: str = "EUR_USD",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> dict:
    """Read-only investigation: reproduce the paper runner's OANDA calls.

    Wilson UAT 2026-07-16: staging paper run crashed with 401 on
    `get_account_balance` after 3.5h uptime, but re-verify with the
    same stored token succeeded. To rule out (a) OandaClient
    construction bugs, (b) stateful Session corruption over a
    long-lived instance, (c) intermittent OANDA 401s — hit the same
    three endpoints the runner uses on every tick, 3× each, and
    return timing + status + first bytes of body. If all 9 calls
    return 200, the runner path works right now and the earlier 401
    was either transient at OANDA or a state issue our resilience
    layer must handle. If any 401s, we've reproduced the bug.

    Nothing persisted — pure investigation.
    """
    import time

    from agentfx.adapters.oanda import OandaClient, OandaError

    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Set credentials before diagnosing",
        )
    try:
        plaintext = decrypt_secret(row.oanda_api_key_encrypted)
    except SecretEncryptionError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"decrypt failed: {e}",
        ) from e

    env_value = (
        row.oanda_environment.value
        if hasattr(row.oanda_environment, "value")
        else str(row.oanda_environment)
    )
    # Construct exactly like paper_runner.run_paper_run does.
    client = OandaClient(
        api_key=plaintext,
        environment=env_value,
        account_id=account_id,
    )

    def _hit(name: str, fn) -> dict:
        started = time.time()
        try:
            fn()
            return {
                "name": name,
                "ok": True,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
        except OandaError as exc:
            return {
                "name": name,
                "ok": False,
                "elapsed_ms": int((time.time() - started) * 1000),
                "error": str(exc)[:400],
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "name": name,
                "ok": False,
                "elapsed_ms": int((time.time() - started) * 1000),
                "error": f"{type(exc).__name__}: {str(exc)[:400]}",
            }

    calls = []
    for i in range(3):
        calls.append(_hit(f"get_account_balance[{i}]", client.get_account_balance))
        calls.append(
            _hit(f"get_position[{i}]", lambda: client.get_position(instrument))
        )
        calls.append(_hit(f"get_pricing[{i}]", lambda: client.get_pricing(instrument)))

    return {
        "account_id": account_id,
        "instrument": instrument,
        "environment": env_value,
        "session_reuse": "single OandaClient across all calls (matches runner)",
        "calls": calls,
        "summary": {
            "total": len(calls),
            "ok": sum(1 for c in calls if c["ok"]),
            "failed": sum(1 for c in calls if not c["ok"]),
        },
    }


@router.get("/users/me/credentials/oanda-state")
def oanda_state_dump(
    account_id: str,
    instrument: str = "EUR_USD",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> dict:
    """Dump the OANDA-side state so we can compare against our DB.

    Wilson UAT 2026-07-16 investigation: runner keeps getting
    CLOSEOUT_POSITION_REJECT when trying to close a LONG we think
    we hold. Need to know what OANDA ACTUALLY thinks the account
    holds — position units, open trades with their SL/TP orders,
    last transaction ID, most-recent transactions. Read-only.
    """
    from agentfx.adapters.oanda import OandaClient

    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Set credentials before diagnosing",
        )
    plaintext = decrypt_secret(row.oanda_api_key_encrypted)
    env_value = (
        row.oanda_environment.value
        if hasattr(row.oanda_environment, "value")
        else str(row.oanda_environment)
    )
    client = OandaClient(
        api_key=plaintext,
        environment=env_value,
        account_id=account_id,
    )
    # Direct raw calls — return whatever OANDA sends so we can eyeball
    # for anything unexpected (dangling SL/TP orders, hedged position,
    # unusual trade state).
    aid = account_id
    result: dict = {}
    try:
        summary = client._request("GET", f"/accounts/{aid}/summary")
        result["account_summary"] = summary.get("account", {})
    except Exception as e:  # noqa: BLE001
        result["account_summary_error"] = str(e)[:400]

    try:
        pos = client._request("GET", f"/accounts/{aid}/positions/{instrument}")
        result["position"] = pos.get("position", {})
    except Exception as e:  # noqa: BLE001
        result["position_error"] = str(e)[:400]

    try:
        open_trades = client._request("GET", f"/accounts/{aid}/openTrades")
        result["open_trades"] = open_trades.get("trades", [])
    except Exception as e:  # noqa: BLE001
        result["open_trades_error"] = str(e)[:400]

    try:
        pending = client._request("GET", f"/accounts/{aid}/pendingOrders")
        result["pending_orders"] = pending.get("orders", [])
    except Exception as e:  # noqa: BLE001
        result["pending_orders_error"] = str(e)[:400]

    # Recent transactions of interest — MARKET_ORDER_REJECT tells us
    # what OANDA has been refusing. Filter to the last ~50 relevant
    # events so we can see the reject pattern.
    try:
        last_id = int(result.get("account_summary", {}).get("lastTransactionID", 0))
        from_id = str(max(1, last_id - 50))
        to_id = str(last_id)
        rng = client._request(
            "GET",
            f"/accounts/{aid}/transactions/idrange",
            params={"from": from_id, "to": to_id},
        )
        result["recent_transactions"] = [
            {
                "id": t.get("id"),
                "type": t.get("type"),
                "time": t.get("time"),
                "reason": t.get("reason"),
                "rejectReason": t.get("rejectReason"),
                "instrument": t.get("instrument"),
                "units": t.get("units"),
                "price": t.get("price"),
                "pl": t.get("pl"),
            }
            for t in (rng.get("transactions") or [])
        ]
    except Exception as e:  # noqa: BLE001
        result["recent_transactions_error"] = str(e)[:400]

    # Live pricing so we can see how close bid/ask is to the SL/TP.
    try:
        pricing = client.get_pricing(instrument)
        result["pricing"] = pricing
    except Exception as e:  # noqa: BLE001
        result["pricing_error"] = str(e)[:400]

    return result


@router.post("/users/me/credentials/oanda-close-probe")
def oanda_close_probe(
    account_id: str,
    trade_id: str,
    dry_run: bool = True,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> dict:
    """Probe OANDA with a real close request to find which SHAPE
    the broker accepts. Read-only when `dry_run=true` (just returns
    what our runner would send). Live when `dry_run=false`.

    Tries three shapes in sequence when live:
      1. PUT /positions/{inst}/close with {longUnits: "ALL", shortUnits: "ALL"}
         (what the runner does today — this is what's rejecting)
      2. PUT /positions/{inst}/close with only the side that has units
      3. PUT /trades/{tradeID}/close with units: "ALL"

    Stops on first success. Reports which shape worked. If ALL fail,
    reports each reject reason for direct comparison.
    """
    from agentfx.adapters.oanda import OandaClient, OandaError

    row = _load_credentials(db, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="No credentials")
    plaintext = decrypt_secret(row.oanda_api_key_encrypted)
    env_value = (
        row.oanda_environment.value
        if hasattr(row.oanda_environment, "value")
        else str(row.oanda_environment)
    )
    client = OandaClient(
        api_key=plaintext, environment=env_value, account_id=account_id
    )

    # First — get the actual position state so we know what's open.
    try:
        pos_resp = client._request("GET", f"/accounts/{account_id}/positions/EUR_USD")
        pos = pos_resp.get("position", {})
    except OandaError as e:
        return {"error": f"position lookup failed: {e}"}
    long_units = int(pos.get("long", {}).get("units", 0) or 0)
    short_units = int(pos.get("short", {}).get("units", 0) or 0)

    if dry_run:
        return {
            "dry_run": True,
            "position_state": {"long": long_units, "short": short_units},
            "would_try": [
                {
                    "shape": "close_all_both_sides",
                    "body": {"longUnits": "ALL", "shortUnits": "ALL"},
                },
                {
                    "shape": "close_all_active_side_only",
                    "body": (
                        {"longUnits": "ALL"}
                        if long_units > 0
                        else (
                            {"shortUnits": "ALL"}
                            if short_units != 0
                            else "no open side"
                        )
                    ),
                },
                {
                    "shape": "close_trade_by_id",
                    "body": {"tradeID": trade_id, "units": "ALL"},
                },
            ],
        }

    attempts = []

    # Shape 1: what runner does today
    try:
        r = client._request(
            "PUT",
            f"/accounts/{account_id}/positions/EUR_USD/close",
            json_body={"longUnits": "ALL", "shortUnits": "ALL"},
        )
        attempts.append({"shape": "close_all_both_sides", "ok": True, "resp": r})
        return {"attempts": attempts, "winner": "close_all_both_sides"}
    except OandaError as e:
        attempts.append(
            {"shape": "close_all_both_sides", "ok": False, "error": str(e)[:500]}
        )

    # Shape 2: only the active side
    if long_units > 0:
        body = {"longUnits": "ALL"}
    elif short_units != 0:
        body = {"shortUnits": "ALL"}
    else:
        body = None
    if body:
        try:
            r = client._request(
                "PUT",
                f"/accounts/{account_id}/positions/EUR_USD/close",
                json_body=body,
            )
            attempts.append(
                {"shape": "close_all_active_side_only", "ok": True, "resp": r}
            )
            return {"attempts": attempts, "winner": "close_all_active_side_only"}
        except OandaError as e:
            attempts.append(
                {
                    "shape": "close_all_active_side_only",
                    "ok": False,
                    "error": str(e)[:500],
                }
            )

    # Shape 3: close specific trade by ID
    try:
        r = client._request(
            "PUT",
            f"/accounts/{account_id}/trades/{trade_id}/close",
            json_body={"units": "ALL"},
        )
        attempts.append({"shape": "close_trade_by_id", "ok": True, "resp": r})
        return {"attempts": attempts, "winner": "close_trade_by_id"}
    except OandaError as e:
        attempts.append(
            {"shape": "close_trade_by_id", "ok": False, "error": str(e)[:500]}
        )

    return {"attempts": attempts, "winner": None, "all_shapes_rejected": True}
