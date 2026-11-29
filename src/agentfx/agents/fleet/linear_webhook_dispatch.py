"""Webhook-triggered dispatch orchestrator (AFX-66 Phase 2).

When Linear POSTs an `AgentSessionEvent` with `action=created` to our
webhook endpoint, we need to:

1. Emit a `thought` activity back to Linear within 10s so the session
   doesn't mark as unresponsive.
2. Run the budget pre-flight — if over the daily cap, emit an `error`
   activity and stop. Otherwise the session hangs with no feedback.
3. Resolve the worker adapter, build a `WorkspaceTaskSpec` from the
   webhook payload (Linear's `promptContext` is already a well-formed
   prompt — we don't need to rebuild it), and call `adapter.dispatch`.
4. Link the created `agent_workspace_runs` row back to the Linear
   session via `linear_agent_session_id` + `linear_webhook_delivery_id`
   so the resume path (Phase 3) can find it.
5. Emit a confirmation `thought` ("Session sesn_... started") or an
   `error` activity carrying the failure reason.

This module is the webhook-driven peer of
`platform_engineer.scan_and_dispatch`. It reuses the same
`WorkspaceAdapter`, the same budget helpers, and the same row
schema — only the trigger shape differs.

Design rules:

- Never raise. The webhook handler schedules this as a background
  task; an uncaught exception would be invisible to the operator
  (no 5xx, no retry).
- Opens its own DB Session (`SessionLocal`) — the FastAPI
  request-scoped session has already closed by the time this runs.
- Idempotency key: `linear_agent_session_id`. If a row already
  carries this session id, we don't dispatch again.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from agentfx.api.core.database import SessionLocal
from agentfx.api.models.agent_workspace_run import (
    AgentWorkspaceRun,
    AgentWorkspaceRunStatus,
)
from agentfx.integrations.linear_agent_api import (
    emit_error,
    emit_thought,
    managed_session_url,
    update_agent_session_urls,
)

logger = logging.getLogger(__name__)


_THOUGHT_PICKED_UP_TEMPLATE = "Picking up {identifier}, scoping the work..."
_THOUGHT_DISPATCHED_TEMPLATE = (
    "Dispatched to Managed Agents workspace. Session: `{provider_id}`. "
    "Branch: `{branch}`. Watching for PR."
)
_ERROR_BUDGET_TEMPLATE = (
    "**Daily dispatch cap reached** — can't start this session today "
    "({reason}). I'll pick it up when the cap resets at 00:00 UTC. "
    "If this is urgent, Wilson can raise `AGENT_PE_WORKSPACE_MAX_PER_DAY` "
    "or `AGENT_PE_WORKSPACE_DAILY_USD_CAP` on Railway."
)
_ERROR_ADAPTER_REFUSED_TEMPLATE = (
    "Workspace adapter refused the dispatch: {reason}. No PR will "
    "open. Check the Railway logs for `pe_agent:` entries around "
    "this timestamp for the full trace."
)
# Claim refused: the shared claim (AFX-142) turned this ticket down, so
# no session starts. `reason` is the claim's own plain-words answer, for
# example "AFX-9 is already claimed by Claude Code" or "AFX-9 is
# 'In Review', not 'Ready'".
_ERROR_CLAIM_REFUSED_TEMPLATE = (
    "**Not started — I couldn't claim this ticket.** {reason}. Only a "
    "ticket in Ready can be taken, by one taker at a time; if it is "
    "In Progress or In Review, another taker already has it. Move it "
    "back to Ready and delegate again if that is wrong."
)
# Claim could not be attempted at all (Linear off, GitHub credential
# missing or the PE App token could not be minted, or an error).
_ERROR_CLAIM_UNAVAILABLE_TEMPLATE = (
    "**Not started — the claim step failed, so nothing was dispatched.** "
    "{reason}. The ticket was left as it was. Check Railway logs for "
    "`linear_pe_queue` entries around this timestamp."
)
_ERROR_UNEXPECTED_TEMPLATE = (
    "Unexpected error while dispatching: `{exc_type}`. No PR will "
    "open. Check Railway logs."
)
_ERROR_DUPLICATE_TEMPLATE = (
    "Already dispatched for this agent session (workspace run "
    "`{run_id}`). If that run is stuck, cancel it in the Managed "
    "Agents console and reopen the ticket."
)
# Emitted when the adapter accepted the row (so the scan loop won't
# retry the proposal) but the underlying provider call failed — e.g.
# Anthropic 400'd `sessions.create`. Without this the webhook caller
# would see the generic "Dispatched to Managed Agents workspace.
# Watching for PR." success thought even though nothing actually
# dispatched. `summary` comes from the AgentWorkspaceRun row.
_THOUGHT_PROMPTED_RECEIVED = "Received your reply — passing it to the active session..."
_THOUGHT_PROMPTED_RESUMED_TEMPLATE = (
    "Passed your reply to session `{provider_id}`. Resuming work."
)
_ERROR_SESSION_NOT_RESUMABLE_TEMPLATE = (
    "**Cannot resume this session** — Managed Agents session `{provider_id}` "
    "can no longer accept new messages ({reason}). No second session was "
    "started automatically; delegate the ticket again to start a fresh run."
)
_ERROR_PROMPTED_EMPTY = (
    "Received a reply with no message text to forward to the session."
)


_ERROR_DISPATCH_PERSISTED_BUT_FAILED_TEMPLATE = (
    "**Dispatch failed** — workspace row recorded (run `{run_id}`) but "
    "the underlying provider call did not start a session: {summary}. "
    "No PR will open. Check Railway logs for `pe_workspace[managed]` "
    "entries around this timestamp for the full trace."
)


def dispatch_from_linear_webhook(
    *,
    delivery_id: str,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Dispatch or resume a Managed Agents session from a Linear
    agent-session event (`action=created` or `action=prompted`).

    Opens its own DB session so it can safely run as a background
    task after the webhook request has returned. Never raises.

    Returns `(handled, reason)` for logging.
    """
    extracted = _extract_payload_fields(payload)
    if extracted is None:
        return False, "payload_missing_required_fields"

    action = payload.get("action")
    event_action = action if isinstance(action, str) and action else "created"
    session_id = extracted["agent_session_id"]
    identifier = extracted["issue_identifier"]
    title = extracted["issue_title"]
    narrative = extracted["narrative"]
    user_prompt = extracted["user_prompt"]

    # Step 1 — Emit the immediate acknowledgement `thought` FIRST.
    # Linear's 10s responsiveness timer starts at webhook-send.
    ack_text = (
        _THOUGHT_PROMPTED_RECEIVED
        if event_action == "prompted"
        else _THOUGHT_PICKED_UP_TEMPLATE.format(identifier=identifier)
    )
    ok, err = emit_thought(session_id, ack_text)
    if not ok:
        logger.warning(
            "linear_webhook_dispatch: emit_thought (ack) failed "
            "session=%s action=%s reason=%s — continuing",
            session_id,
            event_action,
            err,
        )

    from agentfx.agents.fleet.pe_workspace import pe_workspace_operation_lock

    with pe_workspace_operation_lock:
        return _dispatch_workspace(
            delivery_id=delivery_id,
            event_action=event_action,
            session_id=session_id,
            identifier=identifier,
            title=title,
            narrative=narrative,
            user_prompt=user_prompt,
            now=now or datetime.now(UTC),
        )


def _dispatch_workspace(
    *,
    delivery_id: str,
    event_action: str,
    session_id: str,
    identifier: str,
    title: str,
    narrative: str,
    user_prompt: str,
    now: datetime,
) -> tuple[bool, str]:
    # Everything from here on needs a DB session. Open a fresh one —
    # the FastAPI request-scoped Depends(get_db) session closed when
    # the webhook handler returned.
    db: Session = SessionLocal()
    try:
        # Step 2 — Check for an existing workspace run linked to this
        # Linear agent session.
        existing = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.linear_agent_session_id == session_id)
            .first()
        )
        if existing is not None:
            if event_action == "prompted":
                return _resume_existing_session(
                    db,
                    existing=existing,
                    session_id=session_id,
                    user_prompt=user_prompt,
                    now=now,
                )
            logger.info(
                "linear_webhook_dispatch: session=%s already dispatched as "
                "workspace_run=%s — skipping",
                session_id,
                existing.id,
            )
            emit_error(
                session_id,
                _ERROR_DUPLICATE_TEMPLATE.format(run_id=existing.id[:8]),
            )
            return False, f"already_dispatched:{existing.id}"

        # Lazy imports keep Phase 1-only installs (webhook receiver
        # without dispatch) from pulling the Managed Agents stack on
        # import.
        from agentfx.agents.fleet import linear_pe_queue
        from agentfx.agents.fleet.pe_workspace import (
            build_task_slug,
            check_budget_before_dispatch,
            resolve_adapter,
            sweep_stuck_runs,
        )

        sweep_stuck_runs(db, now=now)

        # Step 3 — Budget pre-flight. Over cap → emit error activity
        # so Wilson sees the reason in Linear, not just Railway logs.
        # trigger="webhook" skips the count cap (user-initiated) but
        # keeps the USD cap as the real runaway-cost guardrail.
        budget_ok, budget_reason = check_budget_before_dispatch(
            db, now=now, trigger="webhook"
        )
        if not budget_ok:
            logger.info(
                "linear_webhook_dispatch: budget denied session=%s reason=%s",
                session_id,
                budget_reason,
            )
            emit_error(
                session_id,
                _ERROR_BUDGET_TEMPLATE.format(reason=budget_reason),
            )
            return False, f"budget:{budget_reason}"

        # Step 4 — Build the task spec. Linear's `promptContext` is
        # the ready-made prompt (issue + labels + project + blocked-by).
        # We prepend the user's own trigger message so the agent knows
        # what the human asked, then the context.
        spec = _build_task_spec(
            identifier=identifier,
            title=title,
            narrative=narrative,
            now=now,
            slug_fn=build_task_slug,
        )

        # Step 4b — Claim the ticket BEFORE any session starts (AFX-180),
        # exactly as the scheduled scan does: the worker's kickoff tells
        # it the fleet already claimed the ticket. Refused or failed →
        # no dispatch, one error activity saying why.
        claim = linear_pe_queue.claim_for_dispatch(
            identifier, link=f"branch `agent/{spec.task_slug}`"
        )
        if not claim.ok:
            logger.info(
                "linear_webhook_dispatch: claim not taken session=%s %s: %s",
                session_id,
                identifier,
                claim.reason,
            )
            template = (
                _ERROR_CLAIM_REFUSED_TEMPLATE
                if claim.refused
                else _ERROR_CLAIM_UNAVAILABLE_TEMPLATE
            )
            from agentfx.agents.fleet.pe_workspace import _redact_secrets

            # The reason can carry an upstream error's text; scrub it before
            # it is shown in Linear.
            emit_error(
                session_id, template.format(reason=_redact_secrets(claim.reason))
            )
            return False, f"claim_refused:{claim.reason}"

        # Step 5 — Dispatch via the resolved adapter. From here the
        # ticket is In Progress: every outcome where no session started
        # puts it back to Ready, as the scan does.
        adapter = resolve_adapter()
        try:
            result = adapter.dispatch(db, spec=spec, now=now)
        except Exception as exc:  # noqa: BLE001 — never raise
            logger.exception(
                "linear_webhook_dispatch: adapter raised — session=%s",
                session_id,
            )
            linear_pe_queue.rollback_to_ready(
                identifier, reason_summary=f"adapter_exception: {type(exc).__name__}"
            )
            emit_error(
                session_id,
                _ERROR_UNEXPECTED_TEMPLATE.format(exc_type=type(exc).__name__),
            )
            return False, f"adapter_exception:{type(exc).__name__}"

        if not result.accepted:
            logger.info(
                "linear_webhook_dispatch: adapter refused session=%s reason=%s",
                session_id,
                result.reason,
            )
            linear_pe_queue.rollback_to_ready(
                identifier, reason_summary=f"adapter_refused: {result.reason}"
            )
            emit_error(
                session_id,
                _ERROR_ADAPTER_REFUSED_TEMPLATE.format(reason=result.reason),
            )
            return False, f"adapter_refused:{result.reason}"

        # Step 6 — Link the row back to the Linear session so the
        # resume path (Phase 3, action=prompted) can find it. Also
        # fetch the row so Step 7 can check whether the adapter's
        # provider-side call actually succeeded — `accepted=True` is
        # scan-loop-friendly (don't retry) but doesn't by itself mean
        # a session is live. The row's status is the source of truth.
        run_id = result.workspace_run_id
        row: AgentWorkspaceRun | None = None
        if run_id:
            row = (
                db.query(AgentWorkspaceRun)
                .filter(AgentWorkspaceRun.id == run_id)
                .first()
            )
            if row is not None:
                row.linear_agent_session_id = session_id
                row.linear_webhook_delivery_id = delivery_id
                db.commit()
            else:
                logger.warning(
                    "linear_webhook_dispatch: adapter returned run_id=%s but "
                    "no such row found — link skipped",
                    run_id,
                )

        # Step 7 — Surface the real outcome to Linear. The adapter
        # may have persisted a WORKSPACE_FAILED row (e.g. Anthropic
        # 400'd sessions.create from a billing cap) while still
        # returning `accepted=True` to spare the scan loop a futile
        # retry. For a webhook-initiated dispatch we want Wilson to
        # see the actual failure, not a false "Watching for PR".
        row_failed = (
            row is not None and row.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        )
        if row_failed:
            linear_pe_queue.rollback_to_ready(
                identifier,
                reason_summary=((row.summary or "") if row is not None else "")[:400],
            )
            emit_error(
                session_id,
                _ERROR_DISPATCH_PERSISTED_BUT_FAILED_TEMPLATE.format(
                    run_id=(row.id[:8] if row is not None else "<unknown>"),
                    summary=(
                        (row.summary or "no summary recorded")
                        if row is not None
                        else "no summary recorded"
                    ),
                ),
            )
            logger.info(
                "linear_webhook_dispatch: adapter persisted-but-failed "
                "session=%s workspace_run=%s summary=%r",
                session_id,
                run_id,
                row.summary if row is not None else None,
            )
            return False, "adapter_persisted_but_failed"

        if result.provider_run_id:
            update_agent_session_urls(
                session_id,
                added_external_urls=[
                    {
                        "label": "Managed Agents session",
                        "url": managed_session_url(result.provider_run_id),
                    }
                ],
            )

        emit_thought(
            session_id,
            _THOUGHT_DISPATCHED_TEMPLATE.format(
                provider_id=result.provider_run_id or "<unknown>",
                branch=result.agent_branch or "<unknown>",
            ),
        )

        logger.info(
            "linear_webhook_dispatch: dispatched session=%s workspace_run=%s "
            "provider=%s branch=%s",
            session_id,
            run_id,
            result.provider_run_id,
            result.agent_branch,
        )
        return True, "ok"

    except Exception as exc:  # noqa: BLE001 — final catch-all
        logger.exception(
            "linear_webhook_dispatch: unexpected failure session=%s",
            session_id,
        )
        emit_error(
            session_id,
            _ERROR_UNEXPECTED_TEMPLATE.format(exc_type=type(exc).__name__),
        )
        return False, f"exception:{type(exc).__name__}"
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────
# Payload parsing + task-spec construction
# ─────────────────────────────────────────────────────────────────────


def _extract_payload_fields(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Pull the fields Phase 2 needs from the Linear webhook body.

    Returns None if any required field is missing — callers treat
    that as "can't dispatch, nothing to log back to Linear because
    we don't even know which session."

    Shape pinned against a real 2026-11-05 delivery stored in
    `linear_webhook_deliveries` (see AFX-66 Phase 1 saved payload).
    """
    agent_session = payload.get("agentSession")
    if not isinstance(agent_session, dict):
        return None

    session_id = agent_session.get("id")
    if not isinstance(session_id, str) or not session_id:
        return None

    issue = agent_session.get("issue")
    if not isinstance(issue, dict):
        return None

    identifier = issue.get("identifier")
    if not isinstance(identifier, str) or not identifier:
        return None

    title = issue.get("title") if isinstance(issue.get("title"), str) else identifier

    # Narrative preference order:
    # 1. Linear's pre-formatted promptContext (XML-ish with issue +
    #    labels + project + blocked-by relations).
    # 2. agentActivity.content.body — the user's trigger message.
    # 3. Fallback: just the identifier + title.
    narrative_parts: list[str] = []

    activity = payload.get("agentActivity")
    user_prompt = ""
    if isinstance(activity, dict):
        content = activity.get("content")
        if isinstance(content, dict):
            body = content.get("body")
            if isinstance(body, str) and body.strip():
                user_prompt = body.strip()
        if not user_prompt:
            direct_body = activity.get("body")
            if isinstance(direct_body, str) and direct_body.strip():
                user_prompt = direct_body.strip()

    prompt_context = payload.get("promptContext")
    if isinstance(prompt_context, str) and prompt_context.strip():
        if user_prompt:
            narrative_parts.append(f"## User request\n\n{user_prompt}\n")
        narrative_parts.append(prompt_context.strip())
    elif user_prompt:
        narrative_parts.append(user_prompt)
    else:
        narrative_parts.append(f"# {identifier} — {title}")

    narrative = "\n\n".join(narrative_parts)

    return {
        "agent_session_id": session_id,
        "issue_identifier": identifier,
        "issue_title": title,
        "narrative": narrative,
        "user_prompt": user_prompt,
    }


def _resume_existing_session(
    db: Session,
    *,
    existing: AgentWorkspaceRun,
    session_id: str,
    user_prompt: str,
    now: datetime,
) -> tuple[bool, str]:
    """Pass Wilson's `prompted` reply into the existing Managed Agents
    session if it can still be resumed; otherwise say so plainly in the
    Linear thread and do NOT silently start a second session (AFX-183)."""
    if not user_prompt.strip():
        emit_error(session_id, _ERROR_PROMPTED_EMPTY)
        return False, "prompted_empty"

    from agentfx.agents.fleet.pe_workspace import (
        _redact_secrets,
        resume_managed_session,
    )

    ok, reason = resume_managed_session(db, row=existing, message=user_prompt, now=now)
    if ok:
        emit_thought(
            session_id,
            _THOUGHT_PROMPTED_RESUMED_TEMPLATE.format(
                provider_id=existing.provider_run_id or "<unknown>"
            ),
        )
        logger.info(
            "linear_webhook_dispatch: resumed session=%s provider=%s",
            session_id,
            existing.provider_run_id,
        )
        return True, "resumed"

    logger.info(
        "linear_webhook_dispatch: cannot resume session=%s provider=%s reason=%s",
        session_id,
        existing.provider_run_id,
        reason,
    )
    emit_error(
        session_id,
        _ERROR_SESSION_NOT_RESUMABLE_TEMPLATE.format(
            provider_id=existing.provider_run_id or "(none)",
            reason=_redact_secrets(reason),
        ),
    )
    return False, f"not_resumable:{reason}"


def _build_task_spec(
    *,
    identifier: str,
    title: str,
    narrative: str,
    now: datetime,
    slug_fn,
) -> Any:
    """Construct the `WorkspaceTaskSpec` for the resolved adapter.

    Lazy-imports WorkspaceTaskSpec so this module doesn't drag the
    full pe_workspace stack when it's only needed for parsing tests.
    """
    from agentfx.agents.fleet.pe_workspace import WorkspaceTaskSpec

    task_slug = slug_fn(f"{identifier}-{title}", now=now)
    return WorkspaceTaskSpec(
        task_slug=task_slug,
        # Use the Linear identifier as the proposal key. That keeps
        # the audit trail obvious (the "proposal" here is Wilson's
        # delegation, not a PE-generated one).
        pe_proposal_decision_key=f"linear:{identifier}",
        linear_issue_identifier=identifier,
        title=f"{identifier}: {title}",
        narrative=narrative,
        target_files=[],  # Agent discovers these inside the sandbox.
        new_test_paths=[],
        estimated_profit_impact="see Linear issue",
        # Webhook dispatches skip the daily count cap — Wilson clicking
        # Delegate is a deliberate human action, not autonomous fleet
        # churn. The USD cap is still enforced by the adapter.
        trigger="webhook",
    )


__all__ = [
    "dispatch_from_linear_webhook",
]
