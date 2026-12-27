"""Paper trading router (US-021 / US-023).

Endpoints — all mounted under `/api/v1`:

- `GET  /paper-runs`                — user-scoped list; ADMIN scope=all
- `GET  /paper-runs/approval-queue` — pending validated genomes
- `POST /paper-runs/approve`        — TRADER+, deploy a genome
- `POST /paper-runs/reject`         — TRADER+, decline with reason
- `GET  /paper-runs/{id}`           — RBAC-gated detail
- `POST /paper-runs/{id}/kill`      — TRADER+, request halt
- `DELETE /paper-runs/{id}`         — TRADER+, terminal states only

Ownership scoping (US-018) is enforced via the shared `rbac` helpers
so a stray endpoint can't accidentally leak another user's rows.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

from .. import models, schemas
from ..core import rbac
from ..core.database import get_db
from ..services import paper as paper_service
from ..services import user as user_service

router = APIRouter()


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


def _ensure_trader(current_user: models.User) -> None:
    if current_user.role not in (models.UserRole.TRADER, models.UserRole.ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="TRADER or ADMIN role required",
        )


def _resolve_evolution_run_id(
    db: Session,
    strategy_genome_id: str | None,
) -> str | None:
    """Walk genome → generation → evolution run so the frontend can
    render a link back to the DSL. Returns None if the genome or its
    parents have been deleted since the paper run was approved."""
    if not strategy_genome_id:
        return None
    row = (
        db.query(models.EvolutionRun.id)
        .join(
            models.Generation,
            models.Generation.run_id == models.EvolutionRun.id,
        )
        .join(
            models.StrategyGenome,
            models.StrategyGenome.generation_id == models.Generation.id,
        )
        .filter(models.StrategyGenome.id == strategy_genome_id)
        .first()
    )
    return row[0] if row else None


def _paper_stop_reason(run: models.Run, *, rejected: bool) -> str | None:
    if (
        not run.stop_reason
        and rejected
        and run.status
        in (
            models.RunStatus.RUNNING,
            models.RunStatus.APPROVED,
        )
    ):
        return "OANDA_AUTH_LOST"
    return run.stop_reason


def _to_public(
    run: models.Run,
    *,
    evolution_run_id: str | None = None,
    credentials: models.UserOandaCredentials | None = None,
) -> schemas.PaperRunPublic:
    """Serialise a Run row into the public view. Handles both enum and
    plain-string values so ORM refreshes don't fluctuate the shape.

    `evolution_run_id` is passed by the caller — resolving it requires
    a DB query, so we keep this helper pure and let the endpoint
    decide whether to spend the roundtrip.
    """
    rejected_at = credentials.auth_rejected_at if credentials is not None else None
    rejected = rejected_at is not None
    params: dict[str, Any] = run.parameters or {}
    stranded = params.get("stranded_positions") or {}
    return schemas.PaperRunPublic(
        id=run.id,
        status=run.status.value if hasattr(run.status, "value") else str(run.status),
        strategy_genome_id=run.strategy_genome_id,
        evolution_run_id=evolution_run_id,
        instrument=run.pair,
        granularity=params.get("granularity") or params.get("timeframe") or "",
        oanda_account_id=run.oanda_account_id,
        oanda_environment=(
            run.oanda_environment.value
            if run.oanda_environment is not None
            and hasattr(run.oanda_environment, "value")
            else run.oanda_environment
        ),
        snapshot_balance=run.snapshot_balance,
        current_balance=run.current_balance,
        pnl=run.pnl,
        risk_config=run.risk_config,
        stop_reason=_paper_stop_reason(run, rejected=rejected),
        credentials_rejected=rejected,
        credentials_rejected_at=rejected_at,
        credentials_rejected_reason=(
            credentials.auth_rejected_reason
            if credentials is not None and rejected
            else None
        ),
        credentials_reconciling=(
            not rejected
            and stranded.get("halt_reason") == "OANDA_AUTH_LOST"
            and run.status in (models.RunStatus.RUNNING, models.RunStatus.APPROVED)
        ),
        stranded_positions=stranded.get("trades"),
        # `crash_detail` is stashed onto `run.parameters` by the
        # subprocess's exception handler (see workers/paper_runner.py
        # `_persist_crash_detail`). Extract it out so the frontend can
        # render a diagnostic panel without knowing about the whole
        # parameters blob (which also contains dsl_json + other run
        # config not meant for the response).
        crash_detail=params.get("crash_detail"),
        kill_requested_at=run.kill_requested_at,
        approved_at=run.approved_at,
        approved_by_user_id=run.approved_by_user_id,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        user_id=run.user_id,
        name=params.get("name"),
        forward_test_contract=params.get("forward_test_contract"),
    )


def _to_list_item(
    run: models.Run, *, rejected: bool = False
) -> schemas.PaperRunListItem:
    return schemas.PaperRunListItem(
        id=run.id,
        status=run.status.value if hasattr(run.status, "value") else str(run.status),
        instrument=run.pair,
        granularity=(run.parameters or {}).get("granularity") or "",
        oanda_account_id=run.oanda_account_id,
        pnl=run.pnl,
        snapshot_balance=run.snapshot_balance,
        name=(run.parameters or {}).get("name"),
        stop_reason=_paper_stop_reason(run, rejected=rejected),
        created_at=run.created_at,
    )


# ─────────────────────────────────────────────────────────────────────
# List
# ─────────────────────────────────────────────────────────────────────


@router.get("/paper-runs", response_model=schemas.PaperRunList)
def list_paper_runs(
    page: int = 1,
    page_size: int = 10,
    status_filter: str | None = None,
    instrument: str | None = None,
    scope: rbac.Scope = "my",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperRunList:
    rbac.require_admin_for_scope_all(current_user, scope)
    created_by_filter = (
        None
        if current_user.role == models.UserRole.ADMIN and scope == "all"
        else current_user.id
    )
    skip = (page - 1) * page_size
    items, total = paper_service.list_paper_runs(
        db,
        skip=skip,
        limit=page_size,
        status=status_filter,
        instrument=instrument,
        created_by=created_by_filter,
    )
    active_owners = {
        run.user_id
        for run in items
        if run.status in (models.RunStatus.RUNNING, models.RunStatus.APPROVED)
    }
    rejected_owners = (
        {
            user_id
            for (user_id,) in db.query(models.UserOandaCredentials.user_id)
            .filter(
                models.UserOandaCredentials.user_id.in_(active_owners),
                models.UserOandaCredentials.auth_rejected_at.is_not(None),
            )
            .all()
        }
        if active_owners
        else set()
    )
    return schemas.PaperRunList(
        items=[_to_list_item(r, rejected=r.user_id in rejected_owners) for r in items],
        total=total,
        page=page,
        page_size=page_size,
    )


# ─────────────────────────────────────────────────────────────────────
# Approval queue + approve + reject
# ─────────────────────────────────────────────────────────────────────


@router.get(
    "/paper-runs/approval-queue",
    response_model=schemas.ApprovalQueueList,
)
def list_approval_queue(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.ApprovalQueueList:
    _ensure_trader(current_user)
    result = paper_service.list_approval_queue_for_user(db, current_user.id)
    items: list[schemas.ApprovalQueueItem] = []
    for g in result.items:
        # Pull evolution run + instrument info via the parent
        # generation → run chain. Kept explicit because the schemas
        # module doesn't own model relationships.
        gen = getattr(g, "generation", None)
        evorun = gen.run if gen is not None else None
        # DSL exit block → surface pre-populated SL/TP for the modal
        # (v0.6.1 UAT feedback). Skip on any parse anomaly rather than
        # error the whole queue.
        dsl_exit: schemas.DslExitPublic | None = None
        exit_block = (g.dsl_json or {}).get("exit") if g.dsl_json else None
        if isinstance(exit_block, dict):
            try:
                dsl_exit = schemas.DslExitPublic(
                    stop_pips=int(exit_block["stop_pips"]),
                    target_pips=int(exit_block["target_pips"]),
                    max_hold_bars=int(exit_block["max_hold_bars"]),
                    min_hold_bars=int(exit_block.get("min_hold_bars", 0)),
                    opposite_signal=bool(exit_block.get("opposite_signal", True)),
                )
            except (KeyError, TypeError, ValueError):
                dsl_exit = None
        items.append(
            schemas.ApprovalQueueItem(
                strategy_genome_id=g.id,
                # In v0.6.0 the approval queue and paper run share an
                # id — before approve, this stays the same value the
                # UI shows on the /paper/approvals card.
                run_id=g.id,
                instrument=evorun.instrument if evorun is not None else "",
                granularity=evorun.granularity if evorun is not None else "",
                fitness=g.fitness,
                metrics_summary=g.metrics_json,
                created_at=g.created_at,
                dsl_exit=dsl_exit,
                # v0.7.x cross-user sharing: exposes the exporter's
                # email on genomes whose parent evolution run is a
                # shadow row from an import. NULL for native genomes.
                imported_from_email=(
                    getattr(evorun, "imported_from_email", None)
                    if evorun is not None
                    else None
                ),
            )
        )
    return schemas.ApprovalQueueList(
        items=items,
        total=len(items),
        meta=result.meta,
    )


@router.post(
    "/paper-runs/approve",
    response_model=schemas.PaperRunApproval,
    status_code=status.HTTP_202_ACCEPTED,
)
def approve_paper_run(
    body: schemas.DeployPaperRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperRunApproval:
    _ensure_trader(current_user)
    try:
        run = paper_service.approve_and_deploy(db, body, current_user=current_user)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e

    # Schedule the subprocess — lazy import so tests that don't
    # exercise the runner don't have to import multiprocessing.
    from ..workers.paper_runner import schedule_paper_run

    background_tasks.add_task(schedule_paper_run, run.id)

    return schemas.PaperRunApproval(
        run_id=run.id,
        status=run.status.value if hasattr(run.status, "value") else str(run.status),
        approval_status="APPROVED",
        status_url=f"/api/v1/paper-runs/{run.id}",
    )


@router.post(
    "/paper-runs/suggest-name",
    response_model=schemas.SuggestDeploymentNameResponse,
)
def suggest_deployment_name(
    body: schemas.SuggestDeploymentNameRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.SuggestDeploymentNameResponse:
    """LLM-suggested short deployment name for the approve modal (v0.6.2).

    - `ValueError` (genome not found / not owned / not validated) → 400
    - `RuntimeError` (no ANTHROPIC_API_KEY, empty LLM response) → 502
    """
    _ensure_trader(current_user)
    try:
        name = paper_service.suggest_deployment_name(
            db, body.strategy_genome_id, current_user
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except RuntimeError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e)
        ) from e
    return schemas.SuggestDeploymentNameResponse(suggested_name=name)


@router.post("/paper-runs/reject")
def reject_paper_run(
    body: schemas.RejectGenomeRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> dict[str, bool | str]:
    _ensure_trader(current_user)
    try:
        paper_service.reject_genome(
            db,
            strategy_genome_id=body.strategy_genome_id,
            reason=body.reason,
            current_user=current_user,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return {"success": True, "message": "Genome rejected"}


# ─────────────────────────────────────────────────────────────────────
# US-025 — trades / decisions / equity read endpoints
# ─────────────────────────────────────────────────────────────────────


def _load_owned_paper_run(
    db: Session, run_id: str, current_user: models.User
) -> models.Run:
    """Fetch a paper run and enforce owner-or-ADMIN access.

    404 if the run doesn't exist; 403 if it exists but the caller isn't
    the owner and isn't ADMIN. Extracted so the four read endpoints
    below share one enforcement point.
    """
    run = paper_service.get_paper_run(db, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paper run not found"
        )
    _require_paper_run_owner(run, current_user)
    return run


def _decision_to_public(row: models.DecisionLog) -> schemas.PaperDecisionPublic:
    outputs = row.outputs_json or {}
    return schemas.PaperDecisionPublic(
        id=row.id,
        timestamp=row.created_at,
        action=row.action,
        agent_type=row.agent_type,
        actor_user_id=row.user_id,
        reason=row.reasoning_text,
        metadata_json=outputs,
    )


@router.get(
    "/paper-runs/{run_id}/trades",
    response_model=schemas.PaperTradeList,
)
def list_paper_run_trades(
    run_id: str,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperTradeList:
    run = _load_owned_paper_run(db, run_id, current_user)
    items, total = paper_service.list_trades_for_run(
        db, run.id, limit=limit, offset=offset
    )
    return schemas.PaperTradeList(
        items=[
            schemas.PaperTradePublic(
                id=t.id,
                entry_timestamp=t.entry_timestamp,
                exit_timestamp=t.exit_timestamp,
                side=t.side,
                quantity=t.quantity,
                entry_price=t.entry_price,
                exit_price=t.exit_price,
                pnl=t.pnl,
                pnl_pct=t.pnl_pct,
                origin=t.origin,
                signal_reason=t.signal_reason,
                exit_reason=t.exit_reason,
                financing=t.financing,
                commission=t.commission,
                # net_pnl = pnl + financing - commission. Compute here so
                # the frontend never has to redo the arithmetic and can't
                # accidentally omit one of the three components.
                net_pnl=(
                    None
                    if t.pnl is None
                    else float(t.pnl)
                    + float(t.financing or 0.0)
                    - float(t.commission or 0.0)
                ),
            )
            for t in items
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/paper-runs/{run_id}/decisions",
    response_model=schemas.PaperDecisionList,
)
def list_paper_run_decisions(
    run_id: str,
    limit: int = 100,
    offset: int = 0,
    since: datetime | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperDecisionList:
    run = _load_owned_paper_run(db, run_id, current_user)
    items, total = paper_service.list_decisions_for_run(
        db, run.id, limit=limit, offset=offset, since=since
    )
    return schemas.PaperDecisionList(
        items=[_decision_to_public(d) for d in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/paper-runs/{run_id}/equity",
    response_model=schemas.EquityList,
)
def list_paper_run_equity(
    run_id: str,
    from_ts: datetime | None = None,
    to_ts: datetime | None = None,
    # Wilson UAT 2026-07-27: bumped from 5000 to 20000. The earlier
    # `list_equity_for_run` fix (returns newest N samples via ORDER BY
    # DESC + reverse) was silently overridden by THIS router-level
    # default — Wilson's 9-day EUR_USD run had ~9,500 samples but the
    # chart still saw only the newest 5,000, meaning nothing before
    # Jul 22 rendered. Trade markers from Jul 17–21 got snapped to
    # the earliest available sample at Jul 22 balance ($97,750),
    # appearing "outside the balance line" while the flat anchor
    # ran across days at snapshot balance ($98,303). 20,000 samples
    # covers ~14 days of the runner's ~60s equity write cadence,
    # comfortably above the horizon Wilson runs paper trades over.
    limit: int = 20_000,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.EquityList:
    run = _load_owned_paper_run(db, run_id, current_user)
    items = paper_service.list_equity_for_run(
        db, run.id, from_ts=from_ts, to_ts=to_ts, limit=limit
    )
    return schemas.EquityList(
        items=[
            schemas.EquitySnapshotPublic(
                timestamp=s.timestamp,
                balance=float(s.balance),
                unrealized_pnl=float(s.unrealized_pnl or 0.0),
            )
            for s in items
        ],
        run_started_at=run.started_at,
        snapshot_balance=run.snapshot_balance,
    )


@router.get(
    "/paper-runs/{run_id}/backtest-overlay",
    response_model=schemas.BacktestOverlayResponse,
)
def get_paper_run_backtest_overlay(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.BacktestOverlayResponse:
    run = _load_owned_paper_run(db, run_id, current_user)
    result = paper_service.get_backtest_overlay(db, run)
    return schemas.BacktestOverlayResponse(
        items=[
            schemas.BacktestOverlayPoint(
                timestamp_relative_seconds=p["timestamp_relative_seconds"],
                balance=p["balance"],
            )
            for p in result["items"]
        ],
        source=result["source"],
        reason=result["reason"],
    )


def _forward_test_to_public(
    run_id: str,
    evaluation,
) -> schemas.ForwardTestEvaluationPublic:
    return schemas.ForwardTestEvaluationPublic(
        run_id=run_id,
        status=evaluation.status,
        eligible_for_live=evaluation.eligible_for_live,
        closed_trades=evaluation.closed_trades,
        min_closed_trades=evaluation.min_closed_trades,
        trades_remaining=evaluation.trades_remaining,
        progress_pct=evaluation.progress_pct,
        progress_label=evaluation.progress_label,
        early_failure=evaluation.early_failure,
        criteria=[
            schemas.ForwardTestCriterionPublic(
                name=c.name,
                label=c.label,
                status=c.status,
                actual=c.actual,
                threshold=c.threshold,
                message=c.message,
            )
            for c in evaluation.criteria
        ],
        failures=list(evaluation.failures),
        metrics=dict(evaluation.metrics),
        contract=(
            schemas.ForwardTestContractPublic(**evaluation.contract)
            if evaluation.contract is not None
            else None
        ),
    )


@router.get(
    "/paper-runs/{run_id}/forward-test",
    response_model=schemas.ForwardTestEvaluationPublic,
)
def get_paper_run_forward_test(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.ForwardTestEvaluationPublic:
    """Return progress and per-criterion pass/fail status against the
    paper run's locked forward-test contract (AFX-154)."""
    run = _load_owned_paper_run(db, run_id, current_user)
    evaluation = paper_service.evaluate_paper_run_forward_test(db, run)
    return _forward_test_to_public(run.id, evaluation)


@router.post(
    "/paper-runs/{run_id}/live-eligibility",
    response_model=schemas.ForwardTestEvaluationPublic,
)
def check_paper_run_live_eligibility(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.ForwardTestEvaluationPublic:
    """Gate check for live nomination (AFX-154).

    Returns 200 with the passing evaluation when eligible for live
    nomination; returns 409 Conflict with structured failure reasons
    when the run has insufficient closed trades, lacks a locked
    contract, or fails any locked pass criterion. Never auto-deploys
    to live.
    """
    _ensure_trader(current_user)
    run = _load_owned_paper_run(db, run_id, current_user)
    try:
        evaluation = paper_service.assert_live_eligible(db, run)
    except paper_service.LiveEligibilityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "status": exc.evaluation.status,
                "progress_label": exc.evaluation.progress_label,
                "failures": exc.evaluation.failures,
            },
        ) from exc
    return _forward_test_to_public(run.id, evaluation)


# ─────────────────────────────────────────────────────────────────────
# Detail / kill / delete
# ─────────────────────────────────────────────────────────────────────


@router.get("/paper-runs/{run_id}", response_model=schemas.PaperRunPublic)
def get_paper_run(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperRunPublic:
    run = paper_service.get_paper_run(db, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paper run not found"
        )
    _require_paper_run_owner(run, current_user)
    evolution_run_id = _resolve_evolution_run_id(db, run.strategy_genome_id)
    credentials = (
        db.query(models.UserOandaCredentials)
        .filter(models.UserOandaCredentials.user_id == run.user_id)
        .one_or_none()
    )
    return _to_public(run, evolution_run_id=evolution_run_id, credentials=credentials)


@router.post(
    "/paper-runs/{run_id}/kill",
    response_model=schemas.KillPaperRunResponse,
)
def kill_paper_run(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.KillPaperRunResponse:
    _ensure_trader(current_user)
    run = paper_service.get_paper_run(db, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paper run not found"
        )
    _require_paper_run_owner(run, current_user)
    if run.status in _TERMINAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Run is {run.status.value}; already terminal. "
                "Delete instead if you want it out of the list."
            ),
        )
    updated = paper_service.request_kill(db, run, current_user=current_user)
    return schemas.KillPaperRunResponse(
        run_id=updated.id,
        kill_requested_at=updated.kill_requested_at,
    )


@router.post(
    "/paper-runs/{run_id}/resume",
    response_model=schemas.PaperRunPublic,
)
def resume_paper_run_endpoint(
    run_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> schemas.PaperRunPublic:
    """Un-halt a HALTED_MANUAL run and re-schedule the runner subprocess.

    Snapshot balance is preserved so the P&L % denominator stays
    coherent across the halt boundary. If the user wanted a fresh
    baseline they'd redeploy from /paper/approvals instead.
    """
    _ensure_trader(current_user)
    run = paper_service.get_paper_run(db, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paper run not found"
        )
    _require_paper_run_owner(run, current_user)
    try:
        updated = paper_service.resume_paper_run(db, run, current_user=current_user)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e

    # Re-schedule the subprocess — lazy import so tests that patch the
    # scheduler can intercept.
    from ..workers.paper_runner import schedule_paper_run

    background_tasks.add_task(schedule_paper_run, updated.id)
    evolution_run_id = _resolve_evolution_run_id(db, updated.strategy_genome_id)
    return _to_public(updated, evolution_run_id=evolution_run_id)


@router.delete("/paper-runs/{run_id}")
def delete_paper_run(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(user_service.get_current_active_user),
) -> dict[str, bool | str]:
    _ensure_trader(current_user)
    run = paper_service.get_paper_run(db, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paper run not found"
        )
    _require_paper_run_owner(run, current_user)
    if run.status not in _TERMINAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Run is {run.status.value}; kill it first before deleting."),
        )
    paper_service.delete_paper_run(db, run)
    return {"success": True, "message": "Paper run deleted"}


# ─────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────


def _require_paper_run_owner(run: models.Run, current_user: models.User) -> None:
    """Same fail-closed semantics as `rbac.require_owner_or_admin` but
    reads `run.user_id` (paper runs) instead of `created_by`.
    """
    if current_user.role == models.UserRole.ADMIN:
        return
    if run.user_id is None or run.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to access this paper run",
        )


_TERMINAL_STATUSES = {
    models.RunStatus.COMPLETED,
    models.RunStatus.ERROR,
    models.RunStatus.HALTED_MANUAL,
}
