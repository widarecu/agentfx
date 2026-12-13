"""PE Managed Agents workspace adapter (v0.8.1 C.2 Phase 2).

What this module does, in plain terms:

PE Phase 1 (`platform_engineer.py`) produces fix proposals as emails.
A human (Wilson) reads the proposal and writes the fix.

Phase 2 is the step up: for HIGH-confidence proposals, instead of
emailing, the fleet hands the proposal to an Anthropic Managed Agents
workspace — a container Anthropic hosts for us — that reads the repo,
writes the fix, runs `make test-unit` inside the container, and opens
a GitHub PR against `main` when tests pass.
Wilson only sees the result (a PR link in his inbox + GitHub
notifications), not the step-by-step reasoning.

The dispatch is tracked in the `agent_workspace_runs` DB table so
Wilson can audit cost + success rate over time.

Why an adapter abstraction (`WorkspaceAdapter`), not a direct SDK
call? Three reasons:

1. **Dark rollout.** This commit ships the orchestration + DB plumbing
   with a `StubWorkspaceAdapter` that doesn't call any external
   service. The real Managed Agents SDK integration lands in a
   follow-up once the SDK shape is verified against current docs
   (the Anthropic SDK's Managed Agents namespace moved between
   betas; writing it blind risks shipping broken code).
2. **Testability.** Tests pin a stub adapter and verify the
   orchestration logic (routing, caps, DB rows) without touching
   Anthropic.
3. **Fallback.** If Anthropic ever retires the Managed Agents beta,
   a self-hosted Docker + Claude Agent SDK adapter is a drop-in
   replacement for `ManagedAgentsAdapter` without touching PE or
   the orchestrator.

Guardrails baked into every adapter path:

- Hard daily dispatch cap (settings-driven, default 2).
- Daily $ cap on container-time + LLM cost (settings-driven,
  default $3; aborts dispatch if we'd exceed).
- PRs target `main` (AFX-125); nothing pushes to `main` directly.
  `CI required` and `pr-policy` gate every merge.
- Workspace TTL (adapter-enforced): abort any run that takes longer
  than the budget allows.
- Only HIGH-confidence proposals dispatch; MEDIUM/LOW keep email
  path. Confidence comes straight from PE's structured output.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from threading import Lock
from typing import Any, Protocol

import requests
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from agentfx.agents.fleet import github_app, llm
from agentfx.api.core.config import settings
from agentfx.api.models import AgentWorkspaceRun, AgentWorkspaceRunStatus
from agentfx.integrations import linear_agent_api
from agentfx.services.platform_warnings import FundingEvent

logger = logging.getLogger(__name__)

# Keep workspace state and spend checks ordered across the fleet and webhook workers.
pe_workspace_operation_lock = Lock()

_DEVIN_API_BASE = "https://api.devin.ai"
_DEVIN_HTTP_TIMEOUT_SECONDS = 30.0
# v3 session `status` values that mean the session is no longer active
# (plus legacy v1 values retained for backward compatibility).
_DEVIN_TERMINAL_STATUSES = {
    "exit",
    "error",
    "suspended",
    "finished",
    "expired",
    "stopped",
    "failed",
}
_DEVIN_TERMINAL_STATUS_DETAILS = {
    "finished",
    "error",
    "usage_limit_exceeded",
    "out_of_credits",
    "out_of_quota",
    "no_quota_allocation",
    "payment_declined",
    "org_usage_limit_exceeded",
    "user_usage_limit_exceeded",
    "total_session_limit_exceeded",
    "contract_expired",
}
_DEVIN_AUTH_HTTP_CODES = frozenset({401, 403})
_DEVIN_AUTH_FAILURE_LIMIT = 3
_DEVIN_AUTH_PROBE_COOLDOWN_SECONDS = 30 * 60


class _DevinPollAuthState:
    """Tracks consecutive Devin poll 401/403 refusals, one-shot Wilson
    alerting, and the dispatch pause gate (AFX-150).

    Per-session counts reset on any 200 for that session so a single
    transient 403 never fails a work order. Once a session hits
    `_DEVIN_AUTH_FAILURE_LIMIT` consecutive 401/403s, Wilson is alerted
    once for the episode and new Devin dispatches pause until a poll (or
    a cooldown recovery probe) succeeds again.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.consecutive_failures: dict[str, int] = {}
        self.paused_reason: str | None = None
        self.paused_at: datetime | None = None
        self.last_probe_at: datetime | None = None
        self.probe_session_id: str | None = None
        self.alert_sent: bool = False
        self.last_success_at: datetime | None = None

    def record_success(self, row_id: str, *, now: datetime) -> None:
        self.consecutive_failures.pop(row_id, None)
        self.last_success_at = now
        self.paused_reason = None
        self.paused_at = None
        self.last_probe_at = None
        self.probe_session_id = None
        self.alert_sent = False

    def record_auth_failure(self, row_id: str) -> int:
        count = self.consecutive_failures.get(row_id, 0) + 1
        self.consecutive_failures[row_id] = count
        return count

    def clear_row(self, row_id: str) -> None:
        self.consecutive_failures.pop(row_id, None)

    def pause(self, *, status_code: int, session_id: str, now: datetime) -> None:
        if self.paused_reason is None:
            self.paused_reason = f"devin_poll_auth_paused:HTTP {status_code}"
            self.paused_at = now
        self.last_probe_at = now
        self.probe_session_id = session_id


_devin_auth_state = _DevinPollAuthState()


def reset_devin_auth_state() -> None:
    """Clear in-memory Devin poll auth-failure and dispatch-pause state.
    Intended for unit tests and manual recovery."""
    _devin_auth_state.reset()


def _format_devin_session_id(session_id: str) -> str:
    """Devin API v3 expects `devin-<hex>` in path parameters."""
    return session_id if session_id.startswith("devin-") else f"devin-{session_id}"


def _devin_session_get_url(org_id: str, session_id: str) -> str:
    return (
        f"{_DEVIN_API_BASE}/v3/organizations/{org_id}/sessions/"
        f"{_format_devin_session_id(session_id)}"
    )


def _extract_devin_pr_url(data: dict) -> str | None:
    """Extract the best PR URL from a Devin v3 (or legacy v1) session payload.

    v3 returns `pull_requests: [{"pr_url": "...", "pr_state": "..."}]`.
    Prefer the latest open/merged PR; fall back to the latest entry with a
    valid URL, then to legacy v1 `pull_request.url`.
    """
    prs = data.get("pull_requests")
    if isinstance(prs, list):
        preferred: str | None = None
        fallback: str | None = None
        for item in prs:
            if not isinstance(item, dict):
                continue
            url = item.get("pr_url") or item.get("url")
            if not isinstance(url, str) or not url:
                continue
            fallback = url
            state = (item.get("pr_state") or item.get("state") or "").lower()
            if state in ("open", "merged"):
                preferred = url
        if preferred:
            return preferred
        if fallback:
            return fallback

    pr_block = data.get("pull_request")
    if isinstance(pr_block, dict):
        url = pr_block.get("url") or pr_block.get("pr_url")
        if isinstance(url, str) and url:
            return url
    return None


def _send_devin_auth_alert_once(
    *,
    status_code: int,
    session_id: str,
    issue_identifier: str | None,
    attempts: int,
    paused: bool,
) -> bool:
    """Send at most one PE alert email to Wilson per Devin auth-outage
    episode. Never raises; never includes credentials."""
    if _devin_auth_state.alert_sent:
        return False
    _devin_auth_state.alert_sent = True
    try:
        from agentfx.notifications.email import send_agent_message

        issue_note = f" (ticket {issue_identifier})" if issue_identifier else ""
        pause_note = (
            "New Devin dispatches have been paused until status checks succeed again."
            if paused
            else "Other Devin sessions are still polling normally, so new "
            "dispatches remain enabled."
        )
        body = (
            f"Devin status checks failed {attempts} consecutive times with "
            f"HTTP {status_code} on session {session_id}{issue_note}.\n\n"
            f"The affected work order has been marked WORKSPACE_FAILED and "
            f"flagged on Linear.\n\n"
            f"{pause_note}\n\n"
            f"Check DEVIN_API_KEY and DEVIN_ORG_ID on staging."
        )
        return send_agent_message(
            agent_role="PE",
            subject=f"Devin status checks refused (HTTP {status_code})",
            body=body,
        )
    except Exception:
        logger.exception("pe_workspace[devin-poll]: failed to send auth alert email")
        return False


def devin_dispatch_pause_reason(*, now: datetime | None = None) -> str | None:
    """Return the pause reason if Devin dispatches are currently paused due
    to repeated poll 401/403 refusals, or None if dispatches may proceed.

    When paused and `_DEVIN_AUTH_PROBE_COOLDOWN_SECONDS` have elapsed since
    the last check, sends one lightweight GET against the last refused
    session to detect recovery automatically (200 or 404 proves auth is
    accepted again). Never raises; never logs credentials.
    """
    reason = _devin_auth_state.paused_reason
    if reason is None:
        return None
    now = now or datetime.now(UTC)
    last_probe = _devin_auth_state.last_probe_at
    probe_sid = _devin_auth_state.probe_session_id
    if (
        last_probe is not None
        and probe_sid
        and (now - last_probe).total_seconds() >= _DEVIN_AUTH_PROBE_COOLDOWN_SECONDS
    ):
        api_key = (getattr(settings, "DEVIN_API_KEY", "") or "").strip()
        org_id = (getattr(settings, "DEVIN_ORG_ID", "") or "").strip()
        _devin_auth_state.last_probe_at = now
        if api_key and org_id:
            try:
                resp = requests.get(
                    _devin_session_get_url(org_id, probe_sid),
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=_DEVIN_HTTP_TIMEOUT_SECONDS,
                )
                if resp.status_code not in _DEVIN_AUTH_HTTP_CODES and (
                    resp.status_code in (200, 404)
                ):
                    logger.info(
                        "pe_workspace[devin]: auth recovery probe returned HTTP %s "
                        "— resuming Devin dispatches",
                        resp.status_code,
                    )
                    _devin_auth_state.record_success(probe_sid, now=now)
                    return None
                logger.warning(
                    "pe_workspace[devin]: auth recovery probe returned HTTP %s "
                    "— keeping Devin dispatches paused",
                    resp.status_code,
                )
            except requests.RequestException:
                logger.warning(
                    "pe_workspace[devin]: auth recovery probe failed — keeping "
                    "Devin dispatches paused"
                )
    return _devin_auth_state.paused_reason


# Managed Agents mounts this repo into every PE session as a
# `github_repository` resource. Its `authorization_token` is what the
# sandbox's git credential helper uses for clone + `git push`. Vault
# `environment_variable` credentials are egress-substituted placeholders
# that work for `gh` but not for git over HTTPS (AFX-73).
_TARGET_REPO_URL = "https://github.com/widarecu/agentfx"
_SANDBOX_REPO_PATH = "/workspace/agentfx"

_REPO_GUIDANCE = (
    'Read `CLAUDE.md` first, then the files its "Read before changing" table '
    "lists for the paths you will touch."
)

_REDACTED = "[REDACTED]"
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
)
_URL_CREDENTIAL_RE = re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@")


def _redact_secrets(text: str) -> str:
    """Strip GitHub tokens from text bound for DB summaries, logs, or
    Linear comments. The PAT must never be logged (AFX-73)."""
    if not text:
        return text
    pat = getattr(settings, "GITHUB_TOKEN", "") or ""
    if pat:
        text = text.replace(pat, _REDACTED)
    for minted in github_app.minted_tokens():
        text = text.replace(minted, _REDACTED)
    text = _GITHUB_TOKEN_RE.sub(_REDACTED, text)
    return _URL_CREDENTIAL_RE.sub(rf"\1{_REDACTED}@", text)


# ─────────────────────────────────────────────────────────────────────
# Adapter contract
# ─────────────────────────────────────────────────────────────────────


@dataclass
class WorkspaceTaskSpec:
    """What PE hands to the adapter.

    2026-11-01 Linear-driven rewrite: `linear_issue_identifier`
    (e.g. "AFX-56") now identifies the dispatch. The legacy
    `pe_proposal_decision_key` field is kept populated with the
    same identifier so historical queries on that column still
    work; both are equal for every post-rewrite dispatch.

    `target_files`/`new_test_paths`/`estimated_profit_impact` are
    retained for the stub-adapter + reflexion path but are empty
    for Linear-driven dispatches — the session discovers all of it
    inside the sandbox.
    """

    task_slug: str  # "afx-56-fix-balance-pnl-ledger-disconnect"
    pe_proposal_decision_key: str
    linear_issue_identifier: str  # "AFX-56" — same string as the key, named for clarity
    title: str
    narrative: str  # Full markdown — becomes the workspace's prompt.
    target_files: list[
        str
    ]  # Repo-relative paths PE expects to edit (empty under Linear-driven).
    new_test_paths: list[str]
    estimated_profit_impact: str
    target_branch: str = "main"
    # "scan" (default) = autonomous PE scan-loop dispatch, subject to
    # both the daily count cap and the daily USD cap.
    # "webhook" = user-initiated via Linear delegation. Skips the count
    # cap (a human just asked for it; capping clicks makes no sense)
    # but KEEPS the USD cap so a runaway webhook flood can't drain
    # budget silently.
    trigger: str = "scan"


@dataclass
class WorkspaceDispatchResult:
    """What the adapter returns to the caller.

    `accepted` tells PE whether the dispatch was accepted into the
    provider's queue (not whether the fix succeeded — that comes
    later via status polling). `workspace_run_id` is the DB row id,
    so PE can reference it in the decision log for Reflexion.
    """

    accepted: bool
    workspace_run_id: str | None = None
    provider_run_id: str | None = None
    agent_branch: str | None = None
    reason: str = ""  # Why rejected, if applicable.


class WorkspaceAdapter(Protocol):
    """Minimal surface every adapter must implement.

    Keep this surface small on purpose — adding methods here forces
    every adapter (including tests) to implement them, which slows
    rollout. New capabilities should live in adapter-specific helpers,
    not the Protocol.
    """

    def dispatch(
        self,
        db: Session,
        *,
        spec: WorkspaceTaskSpec,
        now: datetime | None = None,
    ) -> WorkspaceDispatchResult:
        """Hand the task to the workspace. Must not raise — any
        error returns `accepted=False` with a reason."""
        ...


# ─────────────────────────────────────────────────────────────────────
# Shared pre-dispatch logic — budget + cap + branch creation
# ─────────────────────────────────────────────────────────────────────


_SLUG_SAFE = re.compile(r"[^a-z0-9]+")


def build_task_slug(title: str, *, now: datetime | None = None) -> str:
    """`cost-model-eur-usd-m1-2026-10-15` style slug used for the
    agent sub-branch name. Deterministic given (title, date) so a
    re-dispatch for the same proposal reuses the branch."""
    now = now or datetime.now(UTC)
    cleaned = _SLUG_SAFE.sub("-", title.lower()).strip("-")[:60] or "pe-task"
    return f"{now.date().isoformat()}-{cleaned}"


def dispatches_today(db: Session, *, now: datetime | None = None) -> int:
    """Count how many workspace rows PE created today (any status).

    Caps run against this count — a tests-failed dispatch still
    counts against the daily cap, otherwise a looping proposal could
    chew the budget without Wilson noticing.
    """
    now = now or datetime.now(UTC)
    today_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC)
    return (
        db.query(AgentWorkspaceRun)
        .filter(AgentWorkspaceRun.created_at >= today_start)
        .count()
    )


def spent_usd_today(db: Session, *, now: datetime | None = None) -> float:
    """Sum of (container_usd + llm_usd) for every workspace row
    created today. Used to check against the daily $ cap before
    dispatching. Rows with null costs count as zero (dispatch may
    still be in flight; cost is only known at completion)."""
    now = now or datetime.now(UTC)
    today_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC)
    rows = (
        db.query(AgentWorkspaceRun)
        .filter(AgentWorkspaceRun.created_at >= today_start)
        .all()
    )
    total = 0.0
    for r in rows:
        total += r.container_usd or 0.0
        total += r.llm_usd or 0.0
    return total


def _max_dispatches_per_day() -> int:
    """Settings-backed daily cap. Read lazily so tests can monkey-patch
    `settings` without a restart.

    Note: `0` is a legitimate cap value (freeze all dispatches) — don't
    use `or` as a default-coalesce, it treats 0 as falsy.
    """
    val = getattr(settings, "AGENT_PE_WORKSPACE_MAX_PER_DAY", 2)
    return int(val if val is not None else 2)


def _max_usd_per_day() -> float:
    val = getattr(settings, "AGENT_PE_WORKSPACE_DAILY_USD_CAP", 3.00)
    return float(val if val is not None else 3.00)


# Row-summary prefixes for outcomes decided from a Managed Agents
# session's own events (AFX-182). They sit at the START of the summary so
# a consumer can recognise them with `startswith`, and so a final message
# that happens to quote a stuck-session tag is never mistaken for one.
SESSION_OUTCOME_PREFIX = "[session-outcome]"
OUTCOME_COMPLETED_NO_PR = f"{SESSION_OUTCOME_PREFIX} completed_without_pr"
OUTCOME_FAILED = f"{SESSION_OUTCOME_PREFIX} failed"
OUTCOME_FAILED_BILLING = f"{SESSION_OUTCOME_PREFIX} failed billing_error"
BILLING_ERROR_TYPE = "billing_error"
_BILLING_LOOKBACK = timedelta(days=2)


def _next_utc_midnight(value: datetime) -> datetime:
    """The first UTC midnight after `value` (naive values are read as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    return datetime.combine(
        value.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
    )


def billing_pause_until(db: Session, *, now: datetime | None = None) -> datetime | None:
    """When new Anthropic sessions are paused until, or None when they are not.

    Derived from existing rows (no table of its own, so it survives the
    restart every deploy causes): walk the finished Managed Agents runs
    newest first. The first one that succeeded (PR opened, merged, or
    completed without a PR) ends any pause. The first one that failed on
    a billing error pauses dispatch until the next UTC midnight after it
    ended. Other failures are skipped: only a billing error pauses.
    """
    now = now or datetime.now(UTC)
    rows = (
        db.query(AgentWorkspaceRun)
        .filter(AgentWorkspaceRun.adapter == "managed_agents")
        .filter(AgentWorkspaceRun.ended_at.isnot(None))
        .filter(AgentWorkspaceRun.ended_at >= now - _BILLING_LOOKBACK)
        .order_by(AgentWorkspaceRun.ended_at.desc())
        .all()
    )
    for r in rows:
        summary = r.summary or ""
        if r.status in (
            AgentWorkspaceRunStatus.PR_OPEN,
            AgentWorkspaceRunStatus.MERGED,
            AgentWorkspaceRunStatus.COMPLETED_NO_PR,
        ):
            return None
        if r.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED and summary.startswith(
            OUTCOME_FAILED_BILLING
        ):
            until = _next_utc_midnight(r.ended_at)
            return until if now < until else None
    return None


def check_budget_before_dispatch(
    db: Session,
    *,
    now: datetime | None = None,
    trigger: str = "scan",
    anthropic_billing_pause: bool = True,
) -> tuple[bool, str]:
    """Returns `(ok, reason)` — reason is empty when ok=True.

    Called by every adapter before any provider-side work so the
    stub and real adapters share the same guardrails.

    `trigger` governs which caps apply:
    - `"scan"` (default) — autonomous scan-loop dispatch. Both caps
      enforced; the count cap bounds how many autonomous dispatches
      the loop can start per day.
    - `"webhook"` — user clicked "Delegate" on a Linear issue. The
      count cap is skipped (a human just asked for this; blocking on
      a 2/day budget designed for autonomous dispatches is wrong),
      but the USD cap is kept as the real $ guardrail.

    A billing failure on an Anthropic session pauses new dispatches for
    BOTH triggers until the next UTC day (see `billing_pause_until`).
    The Devin adapter passes `anthropic_billing_pause=False`: Anthropic's
    billing says nothing about Devin.
    """
    if anthropic_billing_pause:
        until = billing_pause_until(db, now=now)
        if until is not None:
            return False, (
                "anthropic_billing_paused: the Anthropic account is out of "
                "credit or has hit its spend limit; new PE sessions resume "
                f"after {until.strftime('%Y-%m-%d %H:%M UTC')} or once a "
                "session succeeds"
            )

    if trigger != "webhook":
        count = dispatches_today(db, now=now)
        cap = _max_dispatches_per_day()
        if count >= cap:
            return False, f"daily_dispatch_cap_hit:{count}/{cap}"

    spent = spent_usd_today(db, now=now)
    usd_cap = _max_usd_per_day()
    if spent >= usd_cap:
        return False, f"daily_usd_cap_hit:${spent:.2f}/${usd_cap:.2f}"

    return True, ""


def _persist_dispatch_row(
    db: Session,
    *,
    spec: WorkspaceTaskSpec,
    adapter_name: str,
    now: datetime,
) -> AgentWorkspaceRun:
    """Create the PENDING row before the adapter touches the
    provider. Any downstream failure updates this row in-place so
    there's always a single source of truth for the dispatch."""
    row = AgentWorkspaceRun(
        id=uuid.uuid4().hex,
        pe_proposal_decision_key=spec.pe_proposal_decision_key,
        linear_issue_identifier=spec.linear_issue_identifier,
        target_branch=spec.target_branch,
        agent_branch=f"agent/{spec.task_slug}",
        adapter=adapter_name,
        status=AgentWorkspaceRunStatus.PENDING,
        created_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ─────────────────────────────────────────────────────────────────────
# StubWorkspaceAdapter — the Phase-2 dark-rollout default
# ─────────────────────────────────────────────────────────────────────


class StubWorkspaceAdapter:
    """Non-dispatching adapter: records the task as "would dispatch"
    but never calls any external service. The row ends up in state
    WORKSPACE_FAILED with `summary="stub adapter — no provider call"`
    so Wilson can see what WOULD have been dispatched without any
    cost or side effects.

    This is the default while:
    - AGENT_PE_WORKSPACE_ENABLED is False (shipping dark).
    - OR the real `ManagedAgentsAdapter` fails its availability
      check at startup.

    Also what the test suite uses.
    """

    def dispatch(
        self,
        db: Session,
        *,
        spec: WorkspaceTaskSpec,
        now: datetime | None = None,
    ) -> WorkspaceDispatchResult:
        now = now or datetime.now(UTC)
        trigger = spec.trigger
        ok, reason = check_budget_before_dispatch(db, now=now, trigger=trigger)
        if not ok:
            logger.info("pe_workspace[stub]: budget refusal — %s", reason)
            return WorkspaceDispatchResult(accepted=False, reason=reason)

        row = _persist_dispatch_row(db, spec=spec, adapter_name="stub", now=now)
        row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
        row.summary = (
            "stub adapter — no provider call was made. "
            "AGENT_PE_WORKSPACE_ENABLED=False or no real adapter wired."
        )
        row.started_at = now
        row.ended_at = now
        db.commit()
        logger.info(
            "pe_workspace[stub]: recorded intended dispatch for proposal=%s "
            "(task_slug=%s). Set AGENT_PE_WORKSPACE_ENABLED=true + wire "
            "ManagedAgentsAdapter to dispatch for real.",
            spec.pe_proposal_decision_key,
            spec.task_slug,
        )
        return WorkspaceDispatchResult(
            accepted=True,
            workspace_run_id=row.id,
            agent_branch=row.agent_branch,
            reason="stub",
        )


# ─────────────────────────────────────────────────────────────────────
# ManagedAgentsAdapter — real Anthropic SDK integration
# ─────────────────────────────────────────────────────────────────────


def _update_vault_credential(
    client: object, vault_id: str, credential_id: str, auth: dict, *, what: str
) -> str | None:
    """Write a fresh secret into a vault credential. Returns None on
    success, else a refusal reason. The reason and logs carry only the
    exception class and an HTTP status code, never the secret."""
    try:
        # `environment_variable` is a valid `auth` type on the API (same
        # beta header) but only has a type hint from anthropic 2.14.0;
        # a plain dict works on 0.100.0 too.
        client.beta.vaults.credentials.update(  # type: ignore[attr-defined]
            credential_id, vault_id=vault_id, auth=auth
        )
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        detail = f"{type(exc).__name__}" + (f" (HTTP {status})" if status else "")
        return f"could not update the vault credential for the {what} — {detail}"
    return None


class ManagedAgentsAdapter:
    """Dispatches to Anthropic Managed Agents (Beta).

    SDK integration against `anthropic` ≥0.100 — namespaces:
    `client.beta.agents` (persistent agent configs),
    `client.beta.environments` (compute profiles),
    `client.beta.vaults` + `vaults.credentials` (secret storage),
    `client.beta.sessions` (one running workspace per dispatch),
    `sessions.events.send/list` (talk to and observe the agent).

    Division of responsibility:

    - **Pre-created once by the operator** (via console or a one-off
      setup script): the agent config, the environment, the vault +
      GitHub PAT credential. Their IDs live in settings
      (`AGENT_PE_WORKSPACE_AGENT_ID` / `_ENVIRONMENT_ID` / `_VAULT_ID`).
      That boundary keeps our code idempotent and lets Wilson rotate
      the PAT or tune the agent without a redeploy.

    - **Per-dispatch (what this adapter does)**: create a session
      against those IDs with `widarecu/agentfx` mounted as a
      `github_repository` resource (authorized by `GITHUB_TOKEN`, so
      `git push` works in the sandbox), send the user message with the
      task narrative, persist `provider_run_id = session_id`, flip the
      row to RUNNING. The outer polling loop
      (`agent_orchestrator._pe_workspace_poll_loop`) then
      transitions RUNNING → PR_OPEN / TESTS_FAILED /
      WORKSPACE_FAILED by calling `sessions.retrieve` +
      `sessions.events.list`.

    Any missing config, missing SDK, or SDK exception → the row
    is marked WORKSPACE_FAILED with an operator-readable summary;
    the dispatch returns `accepted=True` (the row IS persisted and
    audit-visible) so PE's scan loop doesn't retry the same
    proposal next tick.
    """

    def __init__(self, *, timeout_minutes: int = 20) -> None:
        # Container TTL — abort any workspace that runs longer than
        # this. 20 min is enough for a small fix + test loop; a
        # proposal that needs more exploration should go back through
        # QA + PE first.
        self.timeout_minutes = timeout_minutes

    def dispatch(
        self,
        db: Session,
        *,
        spec: WorkspaceTaskSpec,
        now: datetime | None = None,
    ) -> WorkspaceDispatchResult:
        now = now or datetime.now(UTC)
        trigger = spec.trigger
        ok, reason = check_budget_before_dispatch(db, now=now, trigger=trigger)
        if not ok:
            return WorkspaceDispatchResult(accepted=False, reason=reason)

        row = _persist_dispatch_row(
            db, spec=spec, adapter_name="managed_agents", now=now
        )
        return self._dispatch_managed(db, row=row, spec=spec, now=now)

    def _resolve_client(self) -> tuple[object | None, str | None]:
        """Return `(client, missing_reason)` — exactly one is non-None.

        Separated so tests can patch cleanly and so missing-config
        paths are explicit, not implicit `try/except`.
        """
        try:
            import anthropic  # noqa: F401 (checked for availability)
        except ImportError:
            return None, "anthropic SDK not installed"

        agent_id = getattr(settings, "AGENT_PE_WORKSPACE_AGENT_ID", "") or ""
        env_id = getattr(settings, "AGENT_PE_WORKSPACE_ENVIRONMENT_ID", "") or ""
        vault_id = getattr(settings, "AGENT_PE_WORKSPACE_VAULT_ID", "") or ""
        github_token = getattr(settings, "GITHUB_TOKEN", "") or ""
        app_state = github_app.app_state()
        if app_state == "partial":
            return None, (
                "GitHub App misconfigured — set both "
                "AGENT_PE_GITHUB_APP_CLIENT_ID and "
                "AGENT_PE_GITHUB_APP_PRIVATE_KEY, or neither"
            )
        checks = [
            ("AGENT_PE_WORKSPACE_AGENT_ID", agent_id),
            ("AGENT_PE_WORKSPACE_ENVIRONMENT_ID", env_id),
            ("AGENT_PE_WORKSPACE_VAULT_ID", vault_id),
        ]
        if app_state == "off":
            checks.append(("GITHUB_TOKEN", github_token))
        missing = [name for name, val in checks if not val]
        if missing:
            return None, (
                "missing managed-agents config — "
                f"{', '.join(missing)} empty. "
                "Create the resources via Anthropic console or a setup "
                "script and set the IDs on Railway staging."
            )

        import anthropic

        return anthropic.Anthropic(max_retries=2), None

    def _dispatch_managed(
        self,
        db: Session,
        *,
        row: AgentWorkspaceRun,
        spec: WorkspaceTaskSpec,
        now: datetime,
    ) -> WorkspaceDispatchResult:
        """Create a Managed Agents session + send the task narrative
        as the first user message. On success the row transitions
        PENDING → RUNNING with `provider_run_id` set to the session
        id. The polling loop takes it from there."""
        client, missing_reason = self._resolve_client()
        if client is None:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = f"ManagedAgentsAdapter: {missing_reason}"
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.warning(
                "pe_workspace[managed]: dispatch degraded — %s", missing_reason
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=missing_reason or "config_missing",
            )

        agent_id = settings.AGENT_PE_WORKSPACE_AGENT_ID
        env_id = settings.AGENT_PE_WORKSPACE_ENVIRONMENT_ID
        vault_id = settings.AGENT_PE_WORKSPACE_VAULT_ID

        # One GitHub App token per dispatch, used for BOTH routes: the
        # mounted repo's authorization_token (git) and the vault's
        # `GITHUB_TOKEN` environment-variable credential (`gh`). Never
        # falls back to the personal token once the App is configured.
        #
        # Overlap: the vault credential is shared, so a later dispatch
        # replaces the GitHub token seen by a session still running.
        # That is safe because every token is valid for an hour from its
        # own minting, and the kickoff tells the agent to publish within
        # about 40 minutes.
        repo_token = settings.GITHUB_TOKEN
        refusal = None
        if github_app.app_state() == "on":
            credential_id = (
                getattr(settings, "AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID", "") or ""
            )
            if not credential_id:
                refusal = (
                    "GitHub App is configured but AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID "
                    "is empty, so `gh` would keep using the personal token"
                )
            else:
                owner, _, repo_name = _TARGET_REPO_URL.removeprefix(
                    "https://github.com/"
                ).partition("/")
                minted = github_app.mint_installation_token(owner=owner, repo=repo_name)
                if not minted.ok:
                    refusal = f"GitHub App token could not be minted — {minted.reason}"
                else:
                    repo_token = minted.token
                    refusal = _update_vault_credential(
                        client,
                        vault_id,
                        credential_id,
                        {"type": "environment_variable", "secret_value": repo_token},
                        what="GitHub token (gh)",
                    )
        linear_credential_id = (
            getattr(settings, "AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID", "") or ""
        )
        if refusal is None and linear_credential_id:
            linear_token, linear_err = linear_agent_api.get_app_token()
            if not linear_token:
                refusal = f"Linear app token unavailable — {linear_err}"
            else:
                refusal = _update_vault_credential(
                    client,
                    vault_id,
                    linear_credential_id,
                    {"type": "static_bearer", "token": linear_token},
                    what="Linear connector token",
                )
        if refusal is not None:
            refusal = _redact_secrets(refusal)
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = f"ManagedAgentsAdapter: {refusal}"
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.error("pe_workspace[managed]: dispatch refused — %s", refusal)
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=refusal,
            )

        try:
            session = client.beta.sessions.create(
                # 2026-11-01 fix: the SDK requires a selector `type`
                # on the agent discriminated union — without it the
                # Anthropic API returns
                # `agent.selector.type: Field required` (400).
                # Pinned-form object with just `type` + `id` is the
                # documented shape; omitting `version` picks the
                # latest.
                agent={"type": "agent", "id": agent_id},
                environment_id=env_id,
                vault_ids=[vault_id],
                resources=[
                    {
                        "type": "github_repository",
                        "url": _TARGET_REPO_URL,
                        "authorization_token": repo_token,
                        "mount_path": _SANDBOX_REPO_PATH,
                        "checkout": {"type": "branch", "name": spec.target_branch},
                    }
                ],
                # Title is operator-facing in the Managed Agents console;
                # the task slug keeps sessions correlated with the
                # agent/<slug> branch they produce.
                title=spec.task_slug,
                metadata={
                    "pe_proposal_decision_key": spec.pe_proposal_decision_key,
                    "linear_issue_identifier": spec.linear_issue_identifier,
                    "agent_branch": row.agent_branch or "",
                    "target_branch": spec.target_branch,
                },
            )
        except Exception as exc:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            # The request carried the PAT; never let it reach the row
            # summary (copied into Linear comments) or a traceback.
            if llm.is_billing_error(exc):
                llm.log_billing_error()
                row.summary = OUTCOME_FAILED_BILLING
                row.started_at = row.ended_at = now
                db.commit()
                return WorkspaceDispatchResult(
                    accepted=True,
                    workspace_run_id=row.id,
                    agent_branch=row.agent_branch,
                    reason=BILLING_ERROR_TYPE,
                )
            error_text = _redact_secrets(f"{type(exc).__name__}: {exc}")[:400]
            row.summary = f"ManagedAgentsAdapter: sessions.create failed — {error_text}"
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.error(
                "pe_workspace[managed]: sessions.create failed for proposal=%s — %s",
                spec.pe_proposal_decision_key,
                error_text,
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=f"sessions_create_failed:{type(exc).__name__}",
            )

        session_id = getattr(session, "id", None) or ""
        if not session_id:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = "ManagedAgentsAdapter: session created but no id returned"
            row.started_at = now
            row.ended_at = now
            db.commit()
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason="session_id_missing",
            )

        # Send the kickoff user message — the narrative explicitly
        # calls out the three-tier branch gate.
        #
        # 2026-11-02 fix: the Managed Agents events API wants
        # dot-separated event type names (`user.message`,
        # `user.define_outcome`, …). We were sending `user_message`
        # (underscore) and every call returned
        # `events[0].type: "user_message" is not a valid value`,
        # which is why no session has ever received its kickoff
        # since AFX-9 shipped — session was created, immediately
        # abandoned, no code work done, no PR opened.
        try:
            client.beta.sessions.events.send(
                session_id=session_id,
                events=[
                    {
                        "type": "user.message",
                        "content": [
                            {
                                "type": "text",
                                "text": _build_managed_kickoff(
                                    spec=spec, agent_branch=row.agent_branch or ""
                                ),
                            },
                        ],
                    }
                ],
            )
        except Exception as exc:
            # Session was created but the kickoff failed — mark the
            # row failed, but DO NOT lose the session id (it may still
            # cost container-time; operator can inspect in console).
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.provider_run_id = session_id
            if llm.is_billing_error(exc):
                llm.log_billing_error()
                row.summary = OUTCOME_FAILED_BILLING
                row.started_at = row.ended_at = now
                db.commit()
                return WorkspaceDispatchResult(
                    accepted=True,
                    workspace_run_id=row.id,
                    provider_run_id=session_id,
                    agent_branch=row.agent_branch,
                    reason=BILLING_ERROR_TYPE,
                )
            row.summary = _redact_secrets(
                f"ManagedAgentsAdapter: events.send failed — "
                f"{type(exc).__name__}: {str(exc)[:400]}"
            )
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.exception(
                "pe_workspace[managed]: events.send failed session=%s",
                session_id,
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                provider_run_id=session_id,
                agent_branch=row.agent_branch,
                reason=f"events_send_failed:{type(exc).__name__}",
            )

        # Happy path — session live, first message sent. The polling
        # loop will transition this row the rest of the way.
        row.provider_run_id = session_id
        row.status = AgentWorkspaceRunStatus.RUNNING
        row.started_at = now
        db.commit()
        logger.info(
            "pe_workspace[managed]: dispatched proposal=%s → session=%s "
            "(agent_branch=%s)",
            spec.pe_proposal_decision_key,
            session_id,
            row.agent_branch,
        )
        return WorkspaceDispatchResult(
            accepted=True,
            workspace_run_id=row.id,
            provider_run_id=session_id,
            agent_branch=row.agent_branch,
            reason="dispatched",
        )

    def dispatch_ci_fix_successor(
        self,
        db: Session,
        *,
        parent_row: AgentWorkspaceRun,
        ci_prompt: str,
        now: datetime | None = None,
    ) -> WorkspaceDispatchResult:
        """Spawn a same-branch successor Managed Agents session when the
        originating session can no longer be resumed to fix a failed
        `CI required` check (AFX-183). Checks out `parent_row.agent_branch`
        directly instead of `main` and inherits PR + Linear linkage."""
        now = now or datetime.now(UTC)
        branch = parent_row.agent_branch or ""
        if not branch:
            return WorkspaceDispatchResult(
                accepted=False, reason="missing_agent_branch"
            )
        spec = WorkspaceTaskSpec(
            pe_proposal_decision_key=f"{parent_row.pe_proposal_decision_key}:ci-fix:{parent_row.ci_fix_attempts}",
            task_slug=f"{(parent_row.agent_branch or 'ci-fix').removeprefix('agent/')}-ci-fix-{parent_row.ci_fix_attempts}",
            linear_issue_identifier=parent_row.linear_issue_identifier or "",
            narrative=ci_prompt,
            target_branch=branch,
            trigger="ci_fix",
            linear_agent_session_id=parent_row.linear_agent_session_id,
            linear_webhook_delivery_id=parent_row.linear_webhook_delivery_id,
        )
        row = AgentWorkspaceRun(
            pe_proposal_decision_key=spec.pe_proposal_decision_key,
            linear_issue_identifier=parent_row.linear_issue_identifier,
            adapter="managed_agents",
            status=AgentWorkspaceRunStatus.PENDING,
            target_branch=branch,
            agent_branch=branch,
            pr_url=parent_row.pr_url,
            pr_number=parent_row.pr_number,
            linear_agent_session_id=parent_row.linear_agent_session_id,
            linear_webhook_delivery_id=parent_row.linear_webhook_delivery_id,
            ci_fix_attempts=parent_row.ci_fix_attempts,
            last_ci_failure_sha=parent_row.last_ci_failure_sha,
            ci_watch_done=False,
            created_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        result = self._dispatch_managed(db, row=row, spec=spec, now=now)
        if row.status == AgentWorkspaceRunStatus.RUNNING:
            parent_row.ci_watch_done = True
            db.commit()
        return result


_SESSION_ARCHIVED = "session is already archived"
_SESSION_TERMINATED = "session is terminated"
_SESSION_NOT_FOUND = "session not found"
_SESSION_NO_PROVIDER_ID = "not a managed_agents session with a provider id"
PERMANENT_SESSION_RESUME_FAILURES = frozenset(
    {
        _SESSION_ARCHIVED,
        _SESSION_TERMINATED,
        _SESSION_NOT_FOUND,
        _SESSION_NO_PROVIDER_ID,
    }
)


def resume_managed_session(
    db: Session,
    *,
    row: AgentWorkspaceRun,
    message: str,
    now: datetime | None = None,
    client: object | None = None,
) -> tuple[bool, str]:
    """Send a follow-up `user.message` event into an existing Managed
    Agents session (used for Linear `prompted` replies and bounded CI
    failure retries, AFX-183).

    Checks that the session is neither archived nor terminated before
    sending. Refreshes the vault GitHub App token when configured so a
    session resuming after >1h still has valid git/gh auth. Never
    silently starts a second session; returns `(False, reason)` when
    the session cannot be resumed.
    """
    now = now or datetime.now(UTC)
    if row.adapter != "managed_agents" or not row.provider_run_id:
        return False, _SESSION_NO_PROVIDER_ID

    session_id = row.provider_run_id
    if client is None:
        client = _managed_client_or_none()
    if client is None:
        return False, "anthropic SDK not available"

    try:
        session = client.beta.sessions.retrieve(session_id=session_id)  # type: ignore[attr-defined]
    except Exception as exc:
        if getattr(exc, "status_code", None) in (404, 410):
            return False, _SESSION_NOT_FOUND
        return False, f"sessions.retrieve failed ({type(exc).__name__})"

    status = (getattr(session, "status", "") or "").lower()
    archived_at = getattr(session, "archived_at", None)
    if archived_at is not None:
        return False, _SESSION_ARCHIVED
    if status == _SESSION_TERMINAL_STATUS:
        return False, _SESSION_TERMINATED

    # Best-effort GitHub App vault token refresh in case the session
    # sat idle past the 1-hour installation token TTL.
    if github_app.app_state() == "on":
        vault_id = getattr(settings, "AGENT_PE_WORKSPACE_VAULT_ID", "") or ""
        credential_id = (
            getattr(settings, "AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID", "") or ""
        )
        if vault_id and credential_id:
            minted = github_app.mint_installation_token(
                owner=_TARGET_OWNER, repo=_TARGET_REPO
            )
            if minted.ok and minted.token:
                _update_vault_credential(
                    client,
                    vault_id,
                    credential_id,
                    {"type": "environment_variable", "secret_value": minted.token},
                    what="GitHub token (gh)",
                )

    try:
        client.beta.sessions.events.send(  # type: ignore[attr-defined]
            session_id=session_id,
            events=[
                {
                    "type": "user.message",
                    "content": [{"type": "text", "text": message}],
                }
            ],
        )
    except Exception as exc:
        if getattr(exc, "status_code", None) in (404, 410):
            return False, _SESSION_NOT_FOUND
        return (
            False,
            _redact_secrets(
                f"events.send failed ({type(exc).__name__}: {str(exc)[:200]})"
            ),
        )

    # The token cap measures this turn, not the session's lifetime (AFX-241).
    # A message into a session still working continues that turn's
    # budget; an idle session (done, or waiting on input) starts a new one.
    if status not in _WORKING_SESSION_STATUSES:
        base_in, base_out = _session_token_usage(session)
        row.session_input_tokens_at_start = base_in
        row.session_output_tokens_at_start = base_out
    row.status = AgentWorkspaceRunStatus.RUNNING
    row.ended_at = None
    row.elicitation_sent_at = None
    row.started_at = now
    db.commit()
    return True, "resumed"


# ─────────────────────────────────────────────────────────────────────
# DevinWorkspaceAdapter — Cognition Labs backend (AFX-79)
# ─────────────────────────────────────────────────────────────────────


class DevinWorkspaceAdapter:
    """Pluggable PE worker backend using Devin (devin.ai / Cognition Labs).

    Devin is a direct alternative to Anthropic Managed Agents for the
    "give a ticket, get a PR" shape. On every dispatch we:

    1. POST `/v3/organizations/{org_id}/sessions` with the task prompt
       (narrative + target repo + target branch instructions baked in)
       and a per-session ACU cap.
    2. Record the returned session id as `provider_run_id` on the row,
       flip status PENDING → RUNNING.
    3. The outer `poll_running_dispatches` loop later polls
       `GET /v1/sessions/{id}` to transition RUNNING → PR_OPEN /
       WORKSPACE_FAILED as Devin's `status_enum` + `pull_request.url`
       fields update.

    Devin pricing is ACU-based (~15 min of active work = 1 ACU, ~$2.25
    per ACU PAYG per Nov-2026 third-party figures). Trial cost
    comparisons vs ManagedAgentsAdapter live in the `agent_workspace_runs`
    table — `llm_usd` is populated from `acu_consumed × DEVIN_ACU_USD_RATE`
    when the poll loop sees a terminal status.

    Any missing config (API key, org id), network error, or non-2xx
    response marks the row WORKSPACE_FAILED with an operator-readable
    summary and returns `accepted=True` (scan-loop semantic — don't
    retry the same proposal next tick). The webhook orchestrator
    re-reads `row.status` after dispatch and emits an error activity
    on Linear when WORKSPACE_FAILED, so a dispatch failure is still
    surfaced to the user.

    Secrets (API key) are NEVER logged. Devin's error responses are
    truncated to 400 chars in summaries to avoid pasting a long body
    that could echo header context.
    """

    def dispatch(
        self,
        db: Session,
        *,
        spec: WorkspaceTaskSpec,
        now: datetime | None = None,
    ) -> WorkspaceDispatchResult:
        now = now or datetime.now(UTC)
        pause_reason = devin_dispatch_pause_reason(now=now)
        if pause_reason is not None:
            logger.warning("pe_workspace[devin]: dispatch refused — %s", pause_reason)
            return WorkspaceDispatchResult(accepted=False, reason=pause_reason)
        trigger = spec.trigger
        ok, reason = check_budget_before_dispatch(
            db, now=now, trigger=trigger, anthropic_billing_pause=False
        )
        if not ok:
            return WorkspaceDispatchResult(accepted=False, reason=reason)

        row = _persist_dispatch_row(db, spec=spec, adapter_name="devin", now=now)
        return self._dispatch_devin(db, row=row, spec=spec, now=now)

    def _resolve_credentials(
        self,
    ) -> tuple[tuple[str, str] | None, str | None]:
        """Return ((api_key, org_id), None) on success or (None, reason)
        on missing config. Credentials are never logged by this method
        or its callers."""
        api_key = (getattr(settings, "DEVIN_API_KEY", "") or "").strip()
        org_id = (getattr(settings, "DEVIN_ORG_ID", "") or "").strip()
        missing = [
            name
            for name, val in [
                ("DEVIN_API_KEY", api_key),
                ("DEVIN_ORG_ID", org_id),
            ]
            if not val
        ]
        if missing:
            return None, f"missing devin config — {', '.join(missing)} empty"
        return (api_key, org_id), None

    def _dispatch_devin(
        self,
        db: Session,
        *,
        row: AgentWorkspaceRun,
        spec: WorkspaceTaskSpec,
        now: datetime,
    ) -> WorkspaceDispatchResult:
        creds, missing_reason = self._resolve_credentials()
        if creds is None:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = f"DevinWorkspaceAdapter: {missing_reason}"
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.warning(
                "pe_workspace[devin]: dispatch degraded — %s", missing_reason
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=missing_reason or "config_missing",
            )

        api_key, org_id = creds
        prompt = _build_devin_prompt(spec=spec, agent_branch=row.agent_branch or "")
        max_acu = int(getattr(settings, "DEVIN_MAX_ACU_PER_SESSION", 10) or 10)

        url = f"{_DEVIN_API_BASE}/v3/organizations/{org_id}/sessions"
        payload = {
            "prompt": prompt,
            "limits": {"max_acu_limit": max_acu},
        }

        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=_DEVIN_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = (
                f"DevinWorkspaceAdapter: sessions.create request failed — "
                f"{type(exc).__name__}"
            )
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.exception(
                "pe_workspace[devin]: sessions.create request failed proposal=%s",
                spec.pe_proposal_decision_key,
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=f"request_failed:{type(exc).__name__}",
            )

        if resp.status_code not in (200, 201):
            body_snippet = (resp.text or "")[:400]
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = (
                f"DevinWorkspaceAdapter: sessions.create HTTP "
                f"{resp.status_code}: {body_snippet}"
            )
            row.started_at = now
            row.ended_at = now
            db.commit()
            logger.warning(
                "pe_workspace[devin]: sessions.create HTTP %s body=%r",
                resp.status_code,
                body_snippet,
            )
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason=f"sessions_create_failed:HTTP {resp.status_code}",
            )

        try:
            data = resp.json()
        except ValueError:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = "DevinWorkspaceAdapter: sessions.create returned non-JSON"
            row.started_at = now
            row.ended_at = now
            db.commit()
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason="malformed_response",
            )

        session_id = data.get("session_id") or data.get("id") or ""
        if not isinstance(session_id, str) or not session_id:
            row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
            row.summary = (
                "DevinWorkspaceAdapter: sessions.create succeeded but no "
                "session id in response"
            )
            row.started_at = now
            row.ended_at = now
            db.commit()
            return WorkspaceDispatchResult(
                accepted=True,
                workspace_run_id=row.id,
                agent_branch=row.agent_branch,
                reason="session_id_missing",
            )

        # Happy path — Devin accepted the session, we have its id.
        row.provider_run_id = session_id
        row.status = AgentWorkspaceRunStatus.RUNNING
        row.started_at = now
        db.commit()
        logger.info(
            "pe_workspace[devin]: dispatched proposal=%s → session=%s "
            "(agent_branch=%s, max_acu=%d)",
            spec.pe_proposal_decision_key,
            session_id,
            row.agent_branch,
            max_acu,
        )
        return WorkspaceDispatchResult(
            accepted=True,
            workspace_run_id=row.id,
            provider_run_id=session_id,
            agent_branch=row.agent_branch,
            reason="dispatched",
        )


def _build_managed_kickoff(*, spec: WorkspaceTaskSpec, agent_branch: str) -> str:
    """Kickoff message for a Managed Agents session: the PE narrative
    plus sandbox-specific publish instructions. The repo is pre-mounted
    with push credentials (see `_dispatch_managed`), so `git push`
    is the primary publish path."""
    branch = agent_branch or f"agent/{spec.task_slug}"
    lines = [
        spec.narrative or "(no narrative provided)",
        "",
        "## Repository + publishing (sandbox)",
        "",
        f"- `widarecu/agentfx` is already cloned at `{_SANDBOX_REPO_PATH}` "
        f"(checked out on `{spec.target_branch}`) with git push credentials "
        "configured. Work in that checkout.",
        f"- {_REPO_GUIDANCE}",
        "- Do NOT `git clone` the repo again or change the `origin` remote — "
        "a fresh clone has no push credentials.",
        f"- Publish with `git push -u origin {branch}`, then open the PR with "
        f"`gh pr create --base {spec.target_branch}`. If the push is refused, "
        "follow the Publishing fallback sequence above (gh api git/commits + "
        "git/refs, then `afx.py block` on the ticket) — never stop silently.",
        "- `git` and `gh` both act as the AgentFX GitHub App identity "
        "(`agentfx-pe[bot]`). Its credential expires one hour after this "
        "session starts. Push your branch and open the PR well within the hour "
        "(aim for 40 minutes); if a push is refused with an auth error "
        "after that, stop and report it rather than retrying.",
        "- Never print, echo, or commit tokens or credential files "
        "(e.g. `env`, `git config --list --show-origin`, `~/.git-credentials`).",
    ]
    return "\n".join(lines)


def _build_devin_prompt(*, spec: WorkspaceTaskSpec, agent_branch: str) -> str:
    """Build the single-string prompt Devin takes on sessions.create.

    Devin's API has no explicit `target_branch` / `agent_branch` fields
    — everything goes in the prompt. We embed the task narrative,
    pin the target repo via an @owner/repo reference token (so Devin's
    repo-indexer picks it up), and explicitly tell Devin to:

    - Base its PR against `spec.target_branch` (never push to it).
    - Use `agent_branch` as the head branch name if possible, so our
      poll/tracking reconciles with the `agent/<slug>` convention
      established by the Managed Agents adapter.
    - Include the Linear issue identifier (if any) in the PR title so
      Linear's GitHub integration auto-links it.
    """
    lines = [
        "# Task",
        "",
        spec.narrative or "(no narrative provided)",
        "",
        "# Repository + branch instructions",
        "",
        "- Work in the `@widarecu/agentfx` repository.",
        f"- {_REPO_GUIDANCE}",
        f"- Base your PR against the `{spec.target_branch}` branch. "
        "Never push to it directly.",
    ]
    if agent_branch:
        lines.append(
            f"- Prefer the head branch name `{agent_branch}` so the "
            "AgentFX poller can reconcile the session with its tracking "
            "row. If Cognition's branch policy overrides this, proceed "
            "with Devin's chosen name — the poller falls back to PR URL."
        )
    identifier = spec.linear_issue_identifier
    if identifier:
        lines.append(
            f"- Prefix the PR title with `{identifier}:` so Linear's "
            "GitHub integration auto-links the PR to the ticket."
        )
    lines += [
        "- All code changes must be covered by unit tests. Add or "
        "update tests alongside the fix. Do not land a PR without "
        "`make test-unit` green locally in the sandbox.",
        "- Use only the Docker test profile; never touch `dev`/`uat` profiles "
        "or push directly to `main`.",
    ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Adapter resolution — one place that picks the right adapter per env
# ─────────────────────────────────────────────────────────────────────


def _parse_backend_route(route_str: str) -> dict[str, str]:
    """Parse `AGENT_PE_BACKEND_ROUTE` as `label:backend,label:backend,...`.
    Tolerant of surrounding whitespace, trailing commas, and empty
    entries. Invalid entries are logged + skipped (not an error)."""
    out: dict[str, str] = {}
    if not route_str:
        return out
    for raw in route_str.split(","):
        pair = raw.strip()
        if not pair:
            continue
        if ":" not in pair:
            logger.warning(
                "pe_workspace: AGENT_PE_BACKEND_ROUTE entry %r missing `:` — skipping.",
                pair,
            )
            continue
        label, backend = pair.split(":", 1)
        label = label.strip()
        backend = backend.strip().lower()
        if not label or not backend:
            continue
        out[label] = backend
    return out


def _route_backend_for_spec(spec: WorkspaceTaskSpec | None) -> str | None:
    """Return the backend name to use based on label routing, or None
    if no spec labels match a route rule."""
    if spec is None:
        return None
    labels: list[str] = list(getattr(spec, "labels", []) or [])
    if not labels:
        return None
    route = _parse_backend_route(getattr(settings, "AGENT_PE_BACKEND_ROUTE", "") or "")
    if not route:
        return None
    for label in labels:
        backend = route.get(label)
        if backend:
            return backend
    return None


def resolve_adapter(spec: WorkspaceTaskSpec | None = None) -> WorkspaceAdapter:
    """Return the adapter the orchestrator should use.

    Legacy call sites pass no spec and get the global-flag default
    backend. New Linear-driven call sites pass the spec so per-label
    routing (`AGENT_PE_BACKEND_ROUTE`) can steer specific ticket
    classes to a specific backend during the Devin trial.

    - Flag off → always `StubWorkspaceAdapter`.
    - Flag on + routed to `devin` → `DevinWorkspaceAdapter`.
    - Flag on + routed to `managed_agents` + no GitHub PAT →
      `StubWorkspaceAdapter` (fail-safe).
    - Flag on + routed to `managed_agents` + PAT set →
      `ManagedAgentsAdapter`.
    - Unknown backend string → logged warning + fall back to
      `managed_agents` default (never silently switch to stub).
    """
    enabled = bool(getattr(settings, "AGENT_PE_WORKSPACE_ENABLED", False))
    if not enabled:
        return StubWorkspaceAdapter()

    # Per-spec route wins over the global default. Route evaluator
    # tolerates no-spec / no-labels calls by returning None.
    routed = _route_backend_for_spec(spec)
    backend = (
        routed
        or (getattr(settings, "AGENT_PE_BACKEND", "managed_agents") or "managed_agents")
    ).lower()

    if backend == "devin":
        return DevinWorkspaceAdapter()

    if backend != "managed_agents":
        logger.warning(
            "pe_workspace: unknown AGENT_PE_BACKEND=%r — falling back to "
            "managed_agents",
            backend,
        )
        backend = "managed_agents"

    pat = getattr(settings, "GITHUB_TOKEN", "") or ""
    # With any GitHub App setting present the adapter itself decides
    # (mint, or refuse a half-configured App with a clear reason).
    if not pat and github_app.app_state() == "off":
        logger.warning(
            "pe_workspace: AGENT_PE_WORKSPACE_ENABLED=true but GITHUB_TOKEN is "
            "empty; falling back to stub adapter so no cost is incurred."
        )
        return StubWorkspaceAdapter()
    return ManagedAgentsAdapter()


# ─────────────────────────────────────────────────────────────────────
# Operational helper: age-out stuck rows
# ─────────────────────────────────────────────────────────────────────


_STUCK_RUN_TTL_HOURS = 4

# A Devin session can keep working (and spending) after it opens its PR;
# its PR_OPEN row is re-polled for cost until the session ends, for at
# most this long — longer than the UTC day the daily $ cap counts.
_PR_OPEN_COST_REFRESH_HOURS = 24


def _max_tokens_per_session() -> int:
    """Token cap for one turn of a session (the dispatch, or one resume),
    applied separately to input and output tokens. `0` disables it."""
    val = getattr(settings, "AGENT_PE_WORKSPACE_MAX_TOKENS_PER_SESSION", 100_000)
    return int(val if val is not None else 100_000)


def _cancel_managed_session(client: object, session_id: str) -> bool:
    """Stop a Managed Agents session without deleting it. Never raises.

    The SDK (`anthropic` 2.x, beta `managed-agents-2026-04-01`) has no
    `sessions.cancel`; the equivalent is a `user.interrupt` event
    (stops the agent mid-turn) followed by `sessions.archive` (no new
    work). `sessions.cancel` is used if a later SDK adds it. Never
    `sessions.delete` — that drops the event log, which is where the
    agent leaves its recovery instructions (AFX-40 lost a commit that
    way).
    """
    if not session_id:
        return False
    sessions = client.beta.sessions  # type: ignore[attr-defined]
    cancel = getattr(sessions, "cancel", None)
    if callable(cancel):
        try:
            cancel(session_id=session_id)
            return True
        except Exception:
            logger.warning(
                "pe_workspace: sessions.cancel failed session=%s",
                session_id,
                exc_info=True,
            )
            return False
    ok = True
    try:
        sessions.events.send(session_id=session_id, events=[{"type": "user.interrupt"}])
    except Exception:
        ok = False
        logger.warning(
            "pe_workspace: user.interrupt failed session=%s (already terminated?)",
            session_id,
            exc_info=True,
        )
    try:
        sessions.archive(session_id=session_id)
    except Exception:
        ok = False
        logger.warning(
            "pe_workspace: sessions.archive failed session=%s",
            session_id,
            exc_info=True,
        )
    return ok


def _managed_client_or_none() -> object | None:
    try:
        import anthropic

        return anthropic.Anthropic(max_retries=2)
    except Exception:
        logger.warning("pe_workspace: no Anthropic client for cancel", exc_info=True)
        return None


def _is_repeat_stuck_failure(db: Session, row: AgentWorkspaceRun) -> bool:
    """True when the dispatch immediately before `row` on the same
    Linear issue was also a stuck-session failure."""
    from agentfx.agents.fleet.linear_pe_queue import stuck_session_signature

    prior = (
        db.query(AgentWorkspaceRun)
        .filter(
            AgentWorkspaceRun.linear_issue_identifier == row.linear_issue_identifier
        )
        .filter(AgentWorkspaceRun.id != row.id)
        .filter(AgentWorkspaceRun.created_at <= row.created_at)
        .order_by(AgentWorkspaceRun.created_at.desc())
        .first()
    )
    return (
        prior is not None
        and prior.status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
        and bool(stuck_session_signature(prior.summary))
    )


def _render_stuck_session_comment(
    row: AgentWorkspaceRun,
    *,
    reason: str,
    now: datetime,
    escalate: bool,
    cancelled: bool,
) -> str:
    started = row.started_at or row.created_at
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if started is not None:
        minutes = int((now - started).total_seconds() // 60)
        duration = f"{minutes // 60}h {minutes % 60:02d}m"
        dispatched = started.strftime("%Y-%m-%d %H:%M UTC")
    else:
        duration = dispatched = "unknown"
    session_id = row.provider_run_id or "(none)"
    if row.adapter == "devin" and row.provider_run_id:
        recover = f"https://app.devin.ai/sessions/{row.provider_run_id}"
    elif row.provider_run_id:
        recover = f"Managed Agents console, session `{session_id}` " + (
            "(interrupted + archived, not deleted — the event log and "
            "the agent's final message are still there)"
            if cancelled
            else "(cancel failed — check whether it is still running)"
        )
    else:
        recover = "n/a"
    if escalate:
        next_step = (
            "**Second consecutive stuck session on this ticket — not "
            "retrying.** Left In Progress and labelled `needs-wilson`. "
            "Remove the label and move it to Ready to retry."
        )
    else:
        next_step = (
            "Left In Progress and labelled `needs-wilson`: the session had "
            "started, so the PE does not roll it back. Remove the label and "
            "move it to Ready to retry."
        )
    lines = [
        "**PE session reclaimed.**",
        "",
        f"- Reason: {reason}",
        f"- Dispatched: {dispatched}",
        f"- Duration: {duration}",
        f"- Session: `{session_id}` ({row.adapter})",
        f"- Recover: {recover}",
    ]
    if row.pr_url:
        lines.append(f"- PR: {row.pr_url}")
    lines += ["", next_step]
    return _redact_secrets("\n".join(lines))


def _reclaim_stuck_session(
    db: Session | None,
    row: AgentWorkspaceRun,
    *,
    reason: str,
    summary_line: str,
    now: datetime,
    client: object | None = None,
) -> None:
    """Shared path for sweeper TTL, per-session cost cap, publish-failed,
    and Devin poll auth refusal: cancel the provider session
    (managed_agents only), flip the row to WORKSPACE_FAILED, then Linear
    hygiene. Never raises; caller commits."""
    cancelled = False
    if row.adapter == "managed_agents" and row.provider_run_id and client is not None:
        try:
            cancelled = _cancel_managed_session(client, row.provider_run_id)
        except Exception:
            logger.exception(
                "pe_workspace: cancel failed session=%s", row.provider_run_id
            )

    row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
    row.summary = ((row.summary or "") + "\n" + summary_line).strip()
    row.ended_at = now

    if not row.linear_issue_identifier and not row.linear_agent_session_id:
        return
    try:
        from agentfx.agents.fleet.linear_pe_queue import handle_stuck_session_failure

        escalate = _is_repeat_stuck_failure(db, row) if db is not None else False
        body = _render_stuck_session_comment(
            row, reason=reason, now=now, escalate=escalate, cancelled=cancelled
        )
        emitted = False
        if row.linear_agent_session_id:
            emitted, err = linear_agent_api.emit_error(
                row.linear_agent_session_id, body
            )
            if not emitted:
                logger.warning(
                    "pe_workspace: emit_error failed on reclaim session=%s (%s) — "
                    "falling back to ordinary PE comment",
                    row.linear_agent_session_id,
                    err,
                )
        if row.linear_issue_identifier:
            if emitted:
                handle_stuck_session_failure(
                    row.linear_issue_identifier,
                    comment_body=body,
                    escalate=escalate,
                    post_comment=False,
                )
            else:
                handle_stuck_session_failure(
                    row.linear_issue_identifier,
                    comment_body=body,
                    escalate=escalate,
                )
    except Exception:
        logger.exception(
            "pe_workspace: Linear hygiene failed for row=%s issue=%s",
            row.id,
            row.linear_issue_identifier,
        )


def sweep_stuck_runs(db: Session, *, now: datetime | None = None) -> int:
    """Reclaim RUNNING workspace rows that have aged past the global
    TTL: cancel the provider session, mark the row WORKSPACE_FAILED,
    and roll the Linear issue back (or escalate on a repeat). Called
    by the orchestrator before any new dispatch so a crashed
    workspace doesn't pin the daily cap.

    Returns the number of rows reclaimed. Never raises.
    """
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=_STUCK_RUN_TTL_HOURS)
    try:
        rows = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.status == AgentWorkspaceRunStatus.RUNNING)
            .filter(AgentWorkspaceRun.started_at.isnot(None))
            .filter(AgentWorkspaceRun.started_at <= cutoff)
            .all()
        )
        client = None
        if any(r.adapter == "managed_agents" and r.provider_run_id for r in rows):
            client = _managed_client_or_none()
        reclaimed = 0
        for row in rows:
            # A Devin session that opened its PR is done, not stuck: one
            # last poll records it instead of flagging the ticket (AFX-134).
            if row.adapter == "devin" and row.provider_run_id:
                poll_outcome = _poll_devin_row(row, now=now, db=db)
                if poll_outcome == "pr_open":
                    logger.info(
                        "pe_workspace: not reclaiming row id=%s — its PR is open (%s)",
                        row.id,
                        row.pr_url,
                    )
                    continue
                if row.status != AgentWorkspaceRunStatus.RUNNING:
                    # Final poll already transitioned the row (e.g. 404 or
                    # consecutive 401/403 auth refusal); don't reclaim twice.
                    reclaimed += 1
                    continue
            reclaimed += 1
            logger.warning(
                "pe_workspace: reclaiming stuck RUNNING row id=%s started_at=%s",
                row.id,
                row.started_at,
            )
            _reclaim_stuck_session(
                db,
                row,
                reason=f"TTL — exceeded {_STUCK_RUN_TTL_HOURS}h without terminating",
                summary_line=(
                    f"[sweeper] exceeded {_STUCK_RUN_TTL_HOURS}h TTL, "
                    "marked WORKSPACE_FAILED"
                ),
                now=now,
                client=client,
            )
        if rows:
            db.commit()
        return reclaimed
    except Exception:
        logger.exception("pe_workspace: sweep_stuck_runs failed")
        return 0


def _session_token_usage(session: object) -> tuple[int, int]:
    """(input_tokens, output_tokens) from `sessions.retrieve(...).usage`
    (`BetaManagedAgentsSessionUsage`; cumulative across turns). Missing
    fields count as 0."""
    usage = getattr(session, "usage", None)
    if usage is None:
        return 0, 0
    in_tok = getattr(usage, "input_tokens", None)
    out_tok = getattr(usage, "output_tokens", None)
    return (
        in_tok if isinstance(in_tok, int) else 0,
        out_tok if isinstance(out_tok, int) else 0,
    )


def _turn_token_usage(
    row: AgentWorkspaceRun, session_in: int, session_out: int
) -> tuple[int, int]:
    """Tokens spent since this row started or last resumed the session
    (AFX-241): the session's cumulative usage minus the totals recorded
    on the row at resume. Never negative."""
    base_in = row.session_input_tokens_at_start or 0
    base_out = row.session_output_tokens_at_start or 0
    return max(0, session_in - base_in), max(0, session_out - base_out)


# ─────────────────────────────────────────────────────────────────────
# Status polling — transition RUNNING → terminal state
# ─────────────────────────────────────────────────────────────────────


# Managed Agents status strings per the SDK (`rescheduling`, `running`,
# `idle`, `terminated`). `terminated` is final. `idle` is final too when
# the session's own events say so (`decide_session_outcome`, AFX-182);
# the stuck-row sweeper handles a session that never settles.
_SESSION_TERMINAL_STATUS = "terminated"


# Hint strings we look for in the final events to classify the
# session's outcome. Keep conservative — a false positive wrongly
# claims a PR exists; a false negative just means Wilson gets an
# "unclear outcome" email that still has the full event tail for him
# to eyeball.
_PR_URL_PATTERNS = ("https://github.com/",)  # The PR URL `gh pr create` prints.
_TESTS_FAILED_PATTERNS = (
    "test failures remain after 3 iterations",
    "tests still fail",
    "pytest exit code 1",
)


# The narrative tells the agent to end its final message with this
# line when every publish fallback failed. Line-anchored so the
# instruction text itself (mid-sentence in the kickoff prompt, which
# also shows up in the event tail) doesn't match.
_PUBLISH_FAILED_RE = re.compile(r"^\s*PUBLISH FAILED AFTER FALLBACKS\b", re.MULTILINE)


def _detect_publish_failed(events_text: str) -> bool:
    return bool(events_text) and bool(_PUBLISH_FAILED_RE.search(events_text))


def _detect_needs_design(events_text: str) -> bool:
    """Legacy (old PRs): True if a session opened a `[NEEDS DESIGN]` PR instead of
    a normal one. Case-insensitive substring match on the final-
    events tail, where `gh pr create` echoes the title back.
    """
    if not events_text:
        return False
    return "[NEEDS DESIGN]" in events_text.upper().replace(
        "[NEEDSDESIGN]", "[NEEDS DESIGN]"
    )


def _flag_needs_design_on_linear(row: AgentWorkspaceRun, pr_url: str) -> None:
    """Side-effect only: comment on the Linear issue + add
    `needs-wilson`. Never raises — a Linear failure must not
    stop the poll loop from committing the row."""
    try:
        from agentfx.agents.fleet.linear_pe_queue import flag_needs_design

        issue_identifier = row.linear_issue_identifier or ""
        if not issue_identifier:
            return
        # The flag_needs_design helper takes the Linear uuid, but the
        # row only stores the identifier. We resolve via a lookup
        # inside the helper when it executes GraphQL — the helper
        # just needs the identifier for its narrative, and the
        # uuid lookup is a one-liner on Linear's side. For now,
        # pass the identifier as `issue_id`; `flag_needs_design`
        # accepts either shape and resolves if needed.
        flag_needs_design(issue_identifier, pr_url=pr_url)
    except Exception:
        logger.exception(
            "pe_workspace[poll]: flag_needs_design failed for row=%s", row.id
        )


def _classify_session_outcome(
    events_text: str,
) -> tuple[AgentWorkspaceRunStatus, str | None]:
    """Scan the concatenated final-events text for a PR URL or a
    tests-failed signal and return the target status + extracted
    PR URL (or None).

    Deliberately simple string matching: the first PR URL we find
    wins. A richer parse (regex, structured event tags) is a
    follow-up when real sessions show us the actual event shape.
    """
    import re

    # First-URL-wins — pick the GitHub PR URL closest to the end of
    # the event stream, which is almost always the "PR opened: …"
    # line from gh.
    pr_url = None
    m = re.findall(r"https://github\.com/\S+/pull/\d+", events_text)
    if m:
        pr_url = m[-1]
    if pr_url:
        return AgentWorkspaceRunStatus.PR_OPEN, pr_url

    lower = events_text.lower()
    for pat in _TESTS_FAILED_PATTERNS:
        if pat in lower:
            return AgentWorkspaceRunStatus.TESTS_FAILED, None

    # Terminated with no PR URL and no clear tests-failed signal —
    # likely the agent gave up or hit the TTL. Operator-visible.
    return AgentWorkspaceRunStatus.WORKSPACE_FAILED, None


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read `name` from an SDK model object or a plain dict. Events and
    their nested `error` / `stop_reason` can be either, depending on the
    SDK version the production image runs."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _type_of(obj: Any) -> str:
    value = _field(obj, "type", "")
    return value if isinstance(value, str) else ""


def _text_parts(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    parts: list[str] = []
    if isinstance(value, (list, tuple)):
        for p in value:
            t = _field(p, "text")
            if isinstance(t, str) and t:
                parts.append(t)
    return parts


def _events_to_text(events: Sequence[Any]) -> str:
    """Flatten events (chronological) to text for PR-link and
    publish/tests-failed detection. Anything we can see as text counts:
    matching is substring-based, so recall matters more than structure."""
    parts: list[str] = []
    for ev in events:
        for attr in ("content", "output", "result", "stdout"):
            parts.extend(_text_parts(_field(ev, attr)))
    return "\n".join(parts)


def _last_agent_message(events: Sequence[Any]) -> str:
    for ev in reversed(list(events)):
        if _type_of(ev) == "agent.message":
            text = "\n".join(_text_parts(_field(ev, "content"))).strip()
            if text:
                return text
    return ""


class SessionOutcomeKind(str, Enum):
    PR_OPENED = "pr_opened"
    COMPLETED_NO_PR = "completed_without_pr"
    FAILED = "failed"
    WAITING = "waiting"
    WORKING = "working"
    # The session ended (`terminated`) without saying why. The caller
    # classifies from the event text, exactly as before AFX-182.
    TERMINATED = "terminated"


@dataclass(frozen=True)
class SessionOutcome:
    kind: SessionOutcomeKind
    pr_url: str | None = None
    # FAILED only: the `session.error` type (e.g. "billing_error"),
    # "retries_exhausted" for an idle stop, or "" when unknown.
    error_type: str = ""
    reason: str = ""
    final_message: str = ""


_FINAL_RETRY_STATUSES = ("terminal", "exhausted")
_WORKING_SESSION_STATUSES = ("running", "rescheduling")


def decide_session_outcome(
    events: Sequence[Any], session_status: str = "", pr_url: str | None = None
) -> SessionOutcome:
    """How a Managed Agents session ended, from what the service reports.

    Pure: no I/O. `events` are in chronological order (oldest first);
    `session_status` is `sessions.retrieve(...).status`.

    The LAST relevant status event wins, so a session that went idle and
    was then sent another message (`session.status_running`) is working
    again. Rules:

    - `session.error` with `retry_status` terminal or exhausted, not
      followed by the session running again -> FAILED (type + message).
      Errors still retrying leave the session working.
    - `session.status_idle` + `stop_reason` end_turn -> COMPLETED_NO_PR;
      requires_action -> WAITING; retries_exhausted -> FAILED.
    - `session.status_terminated` (or session status `terminated`) with
      no error -> TERMINATED (caller classifies from text, as before).
    - Anything else, including event, error or stop types this code does
      not know, is WORKING: never success, never a crash. The 4h sweeper
      catches a session that never settles.

    `pr_url` is what GitHub says about the run's branch (the caller asks,
    only once the session has settled): a pull request whose head is the
    branch the session was told to push. When given, it wins over every
    settled outcome (the PR is the deliverable). A link in the session's
    text decides nothing.
    """
    status = (session_status or "").lower()
    if status in _WORKING_SESSION_STATUSES:
        return SessionOutcome(SessionOutcomeKind.WORKING)

    state = ""  # "", "working", "idle", "terminated"
    stop = ""
    error: dict[str, str] | None = None
    for ev in events:
        et = _type_of(ev)
        if et in ("session.status_running", "session.status_rescheduled"):
            state, stop, error = "working", "", None
        elif et == "session.status_idle":
            state, stop = "idle", _type_of(_field(ev, "stop_reason"))
        elif et == "session.status_terminated":
            state = "terminated"
        elif et == "session.error":
            err = _field(ev, "error")
            retry = _type_of(_field(err, "retry_status"))
            if retry in _FINAL_RETRY_STATUSES:
                message = _field(err, "message")
                error = {
                    "type": _type_of(err) or "unknown_error",
                    "message": message if isinstance(message, str) else "",
                }

    if status == "terminated":
        state = "terminated"
    if error is None and state not in ("idle", "terminated"):
        return SessionOutcome(SessionOutcomeKind.WORKING)

    final_message = _last_agent_message(events)

    if pr_url:
        return SessionOutcome(
            SessionOutcomeKind.PR_OPENED, pr_url=pr_url, final_message=final_message
        )
    if error is not None:
        return SessionOutcome(
            SessionOutcomeKind.FAILED,
            error_type=error["type"],
            reason=f"{error['type']}: {error['message']}".strip(": "),
            final_message=final_message,
        )
    if state == "terminated":
        return SessionOutcome(
            SessionOutcomeKind.TERMINATED, final_message=final_message
        )
    if stop == "end_turn":
        return SessionOutcome(
            SessionOutcomeKind.COMPLETED_NO_PR, final_message=final_message
        )
    if stop == "requires_action":
        return SessionOutcome(SessionOutcomeKind.WAITING, final_message=final_message)
    if stop == "retries_exhausted":
        return SessionOutcome(
            SessionOutcomeKind.FAILED,
            error_type="retries_exhausted",
            reason="retries_exhausted: the session used up its retry budget",
            final_message=final_message,
        )
    # Idle with a stop reason we do not know: not success, keep watching.
    return SessionOutcome(SessionOutcomeKind.WORKING)


def _fetch_session_events(client: object, session_id: str) -> list[Any] | None:
    """The session's most recent events, oldest first, or None when the
    list call fails (the caller leaves the row for the next poll).

    Asks for the newest events first: the default order is oldest first,
    so a plain `limit=` returns the START of the session and misses the
    status events that decide the outcome."""
    try:
        resp = client.beta.sessions.events.list(  # type: ignore[attr-defined]
            session_id=session_id, limit=100, order="desc"
        )
        items = list(_field(resp, "data") or [])
    except Exception:
        logger.exception(
            "pe_workspace[poll]: events.list failed session=%s", session_id
        )
        return None
    items.reverse()
    return items


_TARGET_OWNER, _, _TARGET_REPO = _TARGET_REPO_URL.removeprefix(
    "https://github.com/"
).partition("/")
_GITHUB_API_ROOT = "https://api.github.com"
_GITHUB_HTTP_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class BranchPr:
    """What GitHub says about a run's branch. `ok=False` means the lookup
    could not be made; `url=None` with `ok=True` means no PR exists."""

    ok: bool
    url: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class PrCiStatus:
    """What GitHub says about a PR's latest commit and its `CI required`
    check (AFX-183).

    `ci_state` is one of:
    - `"pending"`: `CI required` has not completed yet on `head_sha`
    - `"passed"`: `CI required` completed with success/neutral/skipped
    - `"failed"`: `CI required` completed with failure/timed_out/cancelled/...
    - `"closed"`: PR is already closed or merged
    """

    ok: bool
    ci_state: str = "pending"
    head_sha: str = ""
    pr_url: str = ""
    failed_checks: tuple[dict[str, str], ...] = ()
    reason: str = ""
    review_pending: bool = False


_CI_REQUIRED_CHECK_NAME = "CI required"
_CI_PASS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_CI_WATCH_MAX_AGE_HOURS = 24


class BranchPrFinder:
    """Asks GitHub whether a session opened a PR from its branch.

    A PR was opened by a session if and only if the repo has a pull
    request whose head is the run's `agent_branch`. One finder serves one
    poll: the token is obtained once (a minted App token costs a GitHub
    call) and a failure to get one is remembered, so it is reported once.
    Never raises; never falls back to guessing from text.
    """

    def __init__(self) -> None:
        self._token: str | None = None
        self._token_error: str = ""
        self._have_token = False

    def _get_token(self) -> str | None:
        if not self._have_token:
            self._have_token = True
            token, reason = github_app.fleet_token(
                owner=_TARGET_OWNER,
                repo=_TARGET_REPO,
                fallback=getattr(settings, "GITHUB_TOKEN", "") or "",
            )
            if not token:
                reason = reason or "no GitHub token is configured"
                logger.warning(
                    "pe_workspace[poll]: cannot ask GitHub about PRs (%s); "
                    "settled runs stay open until the next poll",
                    reason,
                )
                self._token_error = reason
            else:
                self._token = token
        return self._token

    def find(self, branch: str | None) -> BranchPr:
        if not branch:
            return BranchPr(ok=True)  # No branch recorded: nothing to find.
        token = self._get_token()
        if not token:
            return BranchPr(ok=False, reason=self._token_error)
        try:
            resp = requests.get(
                f"{_GITHUB_API_ROOT}/repos/{_TARGET_OWNER}/{_TARGET_REPO}/pulls",
                params={
                    "head": f"{_TARGET_OWNER}:{branch}",
                    "state": "all",
                    "per_page": 5,
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=_GITHUB_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            reason = f"GitHub PR lookup failed: network error ({type(exc).__name__})"
            logger.warning("pe_workspace[poll]: %s branch=%s", reason, branch)
            return BranchPr(ok=False, reason=reason)
        if resp.status_code != 200:
            reason = f"GitHub PR lookup failed: HTTP {resp.status_code}"
            logger.warning("pe_workspace[poll]: %s branch=%s", reason, branch)
            return BranchPr(ok=False, reason=reason)
        try:
            pulls = [p for p in resp.json() if isinstance(p, dict)]
        except ValueError:
            reason = "GitHub PR lookup failed: response was not JSON"
            logger.warning("pe_workspace[poll]: %s branch=%s", reason, branch)
            return BranchPr(ok=False, reason=reason)
        pulls = [p for p in pulls if isinstance(p.get("html_url"), str)]
        if not pulls:
            return BranchPr(ok=True)
        newest = max(pulls, key=lambda p: p.get("number") or 0)
        return BranchPr(ok=True, url=newest["html_url"])

    def inspect_pr_ci(self, pr_number: int) -> PrCiStatus:
        """Inspect a PR's open/closed state and the `CI required` check
        on its latest commit SHA. Never raises."""
        token = self._get_token()
        if not token:
            return PrCiStatus(ok=False, reason=self._token_error)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            pr_resp = requests.get(
                f"{_GITHUB_API_ROOT}/repos/{_TARGET_OWNER}/{_TARGET_REPO}/pulls/{pr_number}",
                headers=headers,
                timeout=_GITHUB_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            return PrCiStatus(
                ok=False,
                reason=f"GitHub PR fetch failed: {type(exc).__name__}",
            )
        if pr_resp.status_code != 200:
            return PrCiStatus(
                ok=False, reason=f"GitHub PR fetch HTTP {pr_resp.status_code}"
            )
        try:
            pr_data = pr_resp.json()
        except ValueError:
            return PrCiStatus(ok=False, reason="GitHub PR response not JSON")
        if not isinstance(pr_data, dict):
            return PrCiStatus(ok=False, reason="GitHub PR payload malformed")

        pr_url = pr_data.get("html_url") or ""
        head = pr_data.get("head") or {}
        head_sha = head.get("sha") if isinstance(head, dict) else ""
        if pr_data.get("state") != "open" or pr_data.get("merged"):
            return PrCiStatus(
                ok=True, ci_state="closed", head_sha=head_sha or "", pr_url=pr_url
            )
        if not head_sha:
            return PrCiStatus(ok=False, reason="GitHub PR missing head.sha")

        try:
            checks_resp = requests.get(
                f"{_GITHUB_API_ROOT}/repos/{_TARGET_OWNER}/{_TARGET_REPO}/commits/{head_sha}/check-runs",
                params={"per_page": 100},
                headers=headers,
                timeout=_GITHUB_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            return PrCiStatus(
                ok=False,
                reason=f"GitHub check-runs fetch failed: {type(exc).__name__}",
            )
        if checks_resp.status_code != 200:
            return PrCiStatus(
                ok=False,
                reason=f"GitHub check-runs HTTP {checks_resp.status_code}",
            )
        try:
            checks_data = checks_resp.json()
        except ValueError:
            return PrCiStatus(ok=False, reason="GitHub check-runs not JSON")

        runs = checks_data.get("check_runs") if isinstance(checks_data, dict) else None
        if not isinstance(runs, list):
            return PrCiStatus(
                ok=True, ci_state="pending", head_sha=head_sha, pr_url=pr_url
            )

        ci_req = [
            r
            for r in runs
            if isinstance(r, dict) and r.get("name") == _CI_REQUIRED_CHECK_NAME
        ]
        if not ci_req:
            return PrCiStatus(
                ok=True, ci_state="pending", head_sha=head_sha, pr_url=pr_url
            )
        latest = max(ci_req, key=lambda r: r.get("id") or 0)
        if latest.get("status") != "completed":
            return PrCiStatus(
                ok=True, ci_state="pending", head_sha=head_sha, pr_url=pr_url
            )
        conclusion = (latest.get("conclusion") or "").lower()
        if conclusion in _CI_PASS_CONCLUSIONS:
            return PrCiStatus(
                ok=True,
                ci_state="passed",
                head_sha=head_sha,
                pr_url=pr_url,
                review_pending=settings.AGENT_REVIEWER_ENABLED
                and self._review_pending(pr_number, head_sha, headers),
            )

        # Collect details from every failed check run on this SHA so the
        # session sees the exact failing job + output excerpt.
        failed_checks: list[dict[str, str]] = []
        for r in runs:
            if not isinstance(r, dict):
                continue
            if r.get("status") != "completed":
                continue
            c = (r.get("conclusion") or "").lower()
            if not c or c in _CI_PASS_CONCLUSIONS:
                continue
            out = r.get("output") if isinstance(r.get("output"), dict) else {}
            snippet_parts = [
                str(out.get(k) or "").strip()
                for k in ("title", "summary", "text")
                if out.get(k)
            ]
            failed_checks.append(
                {
                    "name": str(r.get("name") or "unknown"),
                    "conclusion": c,
                    "url": str(r.get("html_url") or ""),
                    "output": "\n".join(snippet_parts)[:1200],
                }
            )
        return PrCiStatus(
            ok=True,
            ci_state="failed",
            head_sha=head_sha,
            pr_url=pr_url,
            failed_checks=tuple(failed_checks),
        )

    def _pull_items(
        self,
        pr_number: int,
        resource: str,
        headers: dict[str, str],
        *,
        limit: int | None = None,
    ) -> list[dict] | None:
        items: list[dict] = []
        page = 1
        while limit is None or len(items) < limit:
            try:
                response = requests.get(
                    f"{_GITHUB_API_ROOT}/repos/{_TARGET_OWNER}/{_TARGET_REPO}/pulls/{pr_number}/{resource}",
                    params={"per_page": 100, "page": page},
                    headers=headers,
                    timeout=_GITHUB_HTTP_TIMEOUT_SECONDS,
                )
                if response.status_code != 200:
                    return None
                batch = response.json()
            except (requests.RequestException, ValueError):
                return None
            if not isinstance(batch, list) or any(
                not isinstance(item, dict) for item in batch
            ):
                return None
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items

    def _review_pending(
        self, pr_number: int, head_sha: str, headers: dict[str, str]
    ) -> bool:
        """Every PR waits for the independent reviewer's verdict (AFX-243)."""
        login = settings.AGENT_REVIEWER_GITHUB_LOGIN.strip().casefold()
        reviews = self._pull_items(pr_number, "reviews", headers)
        for review in reversed(reviews or []):
            user = review.get("user")
            if (
                isinstance(user, dict)
                and user.get("type") == "Bot"
                and str(user.get("login") or "").casefold() == login
                and review.get("state")
                in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
            ):
                return not (
                    review["state"] == "APPROVED"
                    and review.get("commit_id") == head_sha
                )
        return True


def _archive_managed_session(client: object, session_id: str) -> bool:
    """Archive a finished session (never delete: the event log keeps the
    agent's final message). A finished session needs no interrupt. Never
    raises."""
    try:
        client.beta.sessions.archive(session_id=session_id)  # type: ignore[attr-defined]
        return True
    except Exception:
        logger.warning(
            "pe_workspace[poll]: sessions.archive failed session=%s",
            session_id,
            exc_info=True,
        )
        return False


_COMMENT_MESSAGE_LIMIT = 1500


def _plain_failure_reason(outcome: SessionOutcome) -> str:
    if outcome.error_type == BILLING_ERROR_TYPE:
        return "the Anthropic account is out of credit or has hit its spend limit" + (
            f" (Anthropic said: {outcome.reason})" if outcome.reason else ""
        )
    if outcome.error_type == "retries_exhausted":
        return "the session used up its retry budget without finishing"
    return f"the session hit an error and could not continue ({outcome.reason})"


def _render_outcome_comment(
    row: AgentWorkspaceRun,
    outcome: SessionOutcome,
    *,
    tests_failed: bool = False,
    pause_until: datetime | None = None,
) -> str:
    """The one ticket comment for a run closed from its session's events."""
    session_id = row.provider_run_id or "(none)"
    if outcome.kind == SessionOutcomeKind.COMPLETED_NO_PR:
        lines = [
            "**PE session finished without opening a PR.**",
            "",
            "The session ended its turn normally, so this is not a failure to "
            "start or a timeout. It did not open a PR."
            + (" It reported failing tests." if tests_failed else ""),
        ]
        message = outcome.final_message.strip()
        if message:
            if len(message) > _COMMENT_MESSAGE_LIMIT:
                message = message[:_COMMENT_MESSAGE_LIMIT].rstrip() + " [trimmed]"
            lines += ["", "Its final message:", ""]
            lines += [f"> {ln}" if ln else ">" for ln in message.splitlines()]
        else:
            lines += ["", "It left no final message."]
        next_step = (
            "Decide whether the ticket should be closed or needs another attempt. "
            "A successful `afx block` has already handed it back to you; otherwise it may "
            "still be In Progress. To retry, remove "
            "the `needs-wilson` label and move it to Ready."
        )
    else:
        lines = [
            "**PE session failed.**",
            "",
            f"Reason: {_plain_failure_reason(outcome)}.",
        ]
        if outcome.error_type == BILLING_ERROR_TYPE and pause_until is not None:
            lines += [
                "",
                "New PE sessions are paused until "
                f"{pause_until.strftime('%Y-%m-%d %H:%M UTC')}, or until a "
                "session succeeds.",
            ]
        next_step = (
            "Left In Progress and labelled `needs-wilson`. Once the cause is "
            "fixed, remove the label and move the ticket to Ready to retry."
        )
    lines += ["", f"Session: `{session_id}` ({row.adapter})", "", next_step]
    return _redact_secrets("\n".join(lines))


def _file_followups_safe(
    final_message: str, *, source_issue: str, now: datetime
) -> list[str]:
    """File any `## Follow-up findings` from the session's final message
    into Linear Triage as the PE app (AFX-183). Returns the identifiers
    of newly created issues. Never raises."""
    if not final_message or "follow" not in final_message.lower():
        return []
    try:
        from agentfx.integrations.linear_client import file_followup_findings

        results = file_followup_findings(
            final_message, source_issue=source_issue, now=now
        )
        return [r.identifier for r in results if r.action == "created" and r.identifier]
    except Exception:
        logger.exception(
            "pe_workspace: follow-up finding filing failed source=%s", source_issue
        )
        return []


def _render_pr_opened_response(
    row: AgentWorkspaceRun,
    *,
    pr_url: str,
    final_message: str,
    filed_followups: list[str],
) -> str:
    """Build the closing `response` activity body for a PR-opened run."""
    lines = [f"**PR opened:** {pr_url}"]
    msg = (final_message or "").strip()
    if msg:
        if len(msg) > _COMMENT_MESSAGE_LIMIT:
            msg = msg[:_COMMENT_MESSAGE_LIMIT].rstrip() + " [trimmed]"
        lines += ["", msg]
    if filed_followups:
        lines += [
            "",
            "Filed follow-up findings into Triage: " + ", ".join(filed_followups) + ".",
        ]
    lines += [
        "",
        f"Session: `{row.provider_run_id or '(none)'}` (`{row.agent_branch or ''}`)",
    ]
    return _redact_secrets("\n".join(lines))


def _report_pr_opened_to_linear(
    row: AgentWorkspaceRun,
    *,
    pr_url: str,
    final_message: str,
    now: datetime,
) -> None:
    """Emit the closing `response` activity (or one fallback PE comment)
    for a PR-opened run and file any follow-up findings (AFX-183)."""
    filed = _file_followups_safe(
        final_message,
        source_issue=row.linear_issue_identifier or "",
        now=now,
    )
    body = _render_pr_opened_response(
        row, pr_url=pr_url, final_message=final_message, filed_followups=filed
    )
    emitted = False
    if row.linear_agent_session_id:
        pr_label = f"PR #{row.pr_number}" if row.pr_number else "Pull Request"
        linear_agent_api.update_agent_session_urls(
            row.linear_agent_session_id,
            added_external_urls=[{"label": pr_label, "url": pr_url}],
        )
        emitted, err = linear_agent_api.emit_response(row.linear_agent_session_id, body)
        if not emitted:
            logger.warning(
                "pe_workspace: emit_response failed for PR_OPEN session=%s (%s) — "
                "falling back to ordinary PE comment",
                row.linear_agent_session_id,
                err,
            )
    if not emitted and row.linear_issue_identifier:
        try:
            from agentfx.agents.fleet.linear_pe_queue import (
                _comment,
                _linear_enabled,
                _pe_client,
                _resolve_issue_uuid,
            )

            ok, _ = _linear_enabled()
            if ok:
                client = _pe_client()
                if client is not None:
                    issue_uuid = _resolve_issue_uuid(
                        client, row.linear_issue_identifier
                    )
                    if issue_uuid:
                        _comment(client, issue_id=issue_uuid, body=body)
        except Exception:
            logger.exception(
                "pe_workspace: fallback PE comment failed for PR_OPEN row=%s",
                row.id,
            )


def _emit_waiting_elicitation(
    row: AgentWorkspaceRun, outcome: SessionOutcome, *, now: datetime
) -> None:
    """Emit ONE `elicitation` activity when a Managed Agents session
    pauses for Wilson's input (`WAITING`). Falls back to `needs-wilson`
    + comment if Linear activity delivery fails or no session ID exists."""
    if row.elicitation_sent_at is not None:
        return
    msg = (outcome.final_message or "").strip()
    if msg:
        if len(msg) > _COMMENT_MESSAGE_LIMIT:
            msg = msg[:_COMMENT_MESSAGE_LIMIT].rstrip() + " [trimmed]"
        body = _redact_secrets(msg)
    else:
        body = (
            "The PE session is waiting for your input before it can continue. "
            "Reply in this thread to resume the session."
        )
    emitted = False
    if row.linear_agent_session_id:
        emitted, err = linear_agent_api.emit_elicitation(
            row.linear_agent_session_id, body
        )
        if not emitted:
            logger.warning(
                "pe_workspace: emit_elicitation failed session=%s (%s) — "
                "falling back to ordinary PE comment",
                row.linear_agent_session_id,
                err,
            )
    if not emitted and row.linear_issue_identifier:
        from agentfx.agents.fleet.linear_pe_queue import add_needs_wilson_label

        add_needs_wilson_label(row.linear_issue_identifier, comment_body=body)
    row.elicitation_sent_at = now


def _close_run_from_outcome(
    row: AgentWorkspaceRun,
    outcome: SessionOutcome,
    events_text: str,
    *,
    now: datetime,
) -> str:
    """Close a run whose session reported COMPLETED_NO_PR or FAILED:
    record it on the row, emit the closing Linear agent activity
    (`response` or `error`, falling back to one PE comment if delivery
    fails or no agent session exists), file any follow-up findings, and
    add `needs-wilson`. Returns "completed_no_pr" or "failed".
    Never raises; caller commits."""
    from agentfx.agents.fleet.linear_pe_queue import handle_stuck_session_failure

    tests_failed = False
    filed_followups: list[str] = []
    if outcome.kind == SessionOutcomeKind.COMPLETED_NO_PR:
        lower = events_text.lower()
        tests_failed = any(pat in lower for pat in _TESTS_FAILED_PATTERNS)
        row.status = (
            AgentWorkspaceRunStatus.TESTS_FAILED
            if tests_failed
            else AgentWorkspaceRunStatus.COMPLETED_NO_PR
        )
        row.summary = _redact_secrets(
            f"{OUTCOME_COMPLETED_NO_PR}\n"
            f"{outcome.final_message or '(no final message)'}"
        )[:4000]
        result = "completed_no_pr"
        filed_followups = _file_followups_safe(
            outcome.final_message,
            source_issue=row.linear_issue_identifier or "",
            now=now,
        )
    else:
        row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
        prefix = (
            OUTCOME_FAILED_BILLING
            if outcome.error_type == BILLING_ERROR_TYPE
            else f"{OUTCOME_FAILED} {outcome.error_type or 'unknown_error'}"
        )
        row.summary = _redact_secrets(f"{prefix}: {outcome.reason}")[:4000]
        result = "failed"
    row.ended_at = now

    pause_until = None
    if outcome.error_type == BILLING_ERROR_TYPE:
        pause_until = _next_utc_midnight(now)
        logger.warning(
            "pe_workspace[poll]: Anthropic billing error on session=%s: new "
            "PE sessions paused until %s",
            row.provider_run_id,
            pause_until,
            extra=FundingEvent.BILLING.log_extra,
        )
    if not row.linear_issue_identifier and not row.linear_agent_session_id:
        return result
    try:
        body = _render_outcome_comment(
            row, outcome, tests_failed=tests_failed, pause_until=pause_until
        )
        if filed_followups:
            body += (
                "\n\nFiled follow-up findings into Triage: "
                + ", ".join(filed_followups)
                + "."
            )
        emitted = False
        if row.linear_agent_session_id:
            if outcome.kind == SessionOutcomeKind.COMPLETED_NO_PR:
                emitted, err = linear_agent_api.emit_response(
                    row.linear_agent_session_id, body
                )
            else:
                emitted, err = linear_agent_api.emit_error(
                    row.linear_agent_session_id, body
                )
            if not emitted:
                logger.warning(
                    "pe_workspace: closing activity failed session=%s (%s) — "
                    "falling back to ordinary PE comment",
                    row.linear_agent_session_id,
                    err,
                )
        if row.linear_issue_identifier:
            if emitted:
                handle_stuck_session_failure(
                    row.linear_issue_identifier,
                    comment_body=body,
                    escalate=False,
                    post_comment=False,
                )
            else:
                handle_stuck_session_failure(
                    row.linear_issue_identifier,
                    comment_body=body,
                    escalate=False,
                )
    except Exception:
        logger.exception(
            "pe_workspace: Linear hygiene failed for row=%s issue=%s",
            row.id,
            row.linear_issue_identifier,
        )
    return result


def poll_running_dispatches(db: Session, *, now: datetime | None = None) -> dict:
    """Poll each RUNNING workspace row's provider status and
    transition terminated ones to PR_OPEN / TESTS_FAILED /
    WORKSPACE_FAILED. Returns a small counts dict for operator
    logging. Never raises.

    Handles both `adapter="managed_agents"` rows (Anthropic session
    retrieve + events) and `adapter="devin"` rows (Cognition Labs
    HTTP GET on `/v3/organizations/{org_id}/sessions/{devin_id}`). Devin
    rows use the row's `provider_run_id` and `DEVIN_API_KEY`/`DEVIN_ORG_ID`.
    """
    now = now or datetime.now(UTC)
    counts = {
        "checked": 0,
        "pr_open": 0,
        "tests_failed": 0,
        "failed": 0,
        "completed_no_pr": 0,
    }

    # Managed Agents rows need the anthropic SDK; Devin rows don't.
    # If the SDK isn't installed we skip managed_agents rows but still
    # poll Devin rows (if any).
    try:
        import anthropic  # noqa: F401

        has_anthropic = True
    except ImportError:
        has_anthropic = False

    try:
        refresh_cutoff = now - timedelta(hours=_PR_OPEN_COST_REFRESH_HOURS)
        rows = (
            db.query(AgentWorkspaceRun)
            .filter(
                or_(
                    AgentWorkspaceRun.status == AgentWorkspaceRunStatus.RUNNING,
                    # Devin session still live after its PR opened: keep
                    # its cost current for the daily $ cap (AFX-135).
                    and_(
                        AgentWorkspaceRun.adapter == "devin",
                        AgentWorkspaceRun.status == AgentWorkspaceRunStatus.PR_OPEN,
                        AgentWorkspaceRun.ended_at.is_(None),
                        AgentWorkspaceRun.created_at >= refresh_cutoff,
                    ),
                )
            )
            .filter(AgentWorkspaceRun.provider_run_id.isnot(None))
            .filter(AgentWorkspaceRun.adapter.in_(("managed_agents", "devin")))
            .all()
        )
    except Exception:
        logger.exception("pe_workspace[poll]: row scan failed")
        return counts

    if not rows:
        ci_counts = poll_open_pr_ci(db, now=now)
        counts.update(ci_counts)
        return counts

    devin_rows = [r for r in rows if r.adapter == "devin"]
    managed_rows = [r for r in rows if r.adapter == "managed_agents" and has_anthropic]

    # Devin rows first — they don't need the Anthropic SDK and the HTTP
    # client is cheap. Updates go through `_poll_devin_row`.
    devin_cycle_had_success = False
    for row in devin_rows:
        counts["checked"] += 1
        was_running = row.status == AgentWorkspaceRunStatus.RUNNING
        outcome = _poll_devin_row(
            row,
            now=now,
            db=db,
            other_session_succeeded=devin_cycle_had_success,
        )
        if outcome in ("pr_open", "still_running") or (
            outcome == "failed"
            and row.summary
            and "[devin-poll] auth refused" not in row.summary
        ):
            devin_cycle_had_success = True
        if outcome == "pr_open" and was_running:
            counts["pr_open"] += 1
        elif outcome == "tests_failed":
            counts["tests_failed"] += 1
        elif outcome == "failed":
            counts["failed"] += 1
        # "still_running" / "poll_error" → no counter bump; row untouched.

    if not managed_rows:
        try:
            db.commit()
        except Exception:
            logger.exception("pe_workspace[poll]: commit failed (devin-only)")
        ci_counts = poll_open_pr_ci(db, now=now)
        counts.update(ci_counts)
        return counts

    import anthropic as anth

    client = anth.Anthropic(max_retries=2)

    pr_finder = BranchPrFinder()  # one token per poll, not per session
    just_opened_ids: set[str] = set()
    for row in managed_rows:
        counts["checked"] += 1
        session_id = row.provider_run_id or ""
        try:
            session = client.beta.sessions.retrieve(session_id=session_id)
        except Exception as exc:
            logger.exception(
                "pe_workspace[poll]: sessions.retrieve failed session=%s", session_id
            )
            # Don't flip the row — let the stuck-row sweeper handle
            # it on TTL. A transient retrieve error shouldn't lose
            # the dispatch.
            continue
        status = getattr(session, "status", "") or ""
        # The outcome comes from what the service reports (AFX-182): the
        # session's status and its status/error events, never from text or
        # a count of polls. A session whose status is running needs no
        # event read at all.
        if status in _WORKING_SESSION_STATUSES:
            events: list = []
            outcome = SessionOutcome(SessionOutcomeKind.WORKING)
        else:
            fetched = _fetch_session_events(client, session_id)
            if fetched is None and status != _SESSION_TERMINAL_STATUS:
                continue  # Can't see the events; decide on the next poll.
            events = fetched or []
            outcome = decide_session_outcome(events, status)

        if outcome.kind in (SessionOutcomeKind.WORKING, SessionOutcomeKind.WAITING):
            # AFX-183: When the session pauses waiting for Wilson's input,
            # emit ONE `elicitation` activity (or fallback comment) and
            # leave the session unarchived so `prompted` can resume it.
            if outcome.kind == SessionOutcomeKind.WAITING:
                _emit_waiting_elicitation(row, outcome, now=now)
            elif row.elicitation_sent_at is not None:
                row.elicitation_sent_at = None

            # Still working, or waiting on input: leave the row open. The
            # per-turn token cap and the 4h sweeper still apply. A resumed
            # session keeps its lifetime totals, so the cap counts only
            # what this turn spent (AFX-241).
            cap = _max_tokens_per_session()
            total_in, total_out = _session_token_usage(session)
            in_tok, out_tok = _turn_token_usage(row, total_in, total_out)
            if cap > 0 and (in_tok > cap or out_tok > cap):
                logger.warning(
                    "pe_workspace[poll]: cost cap hit session=%s input=%d "
                    "output=%d cap=%d session_input=%d session_output=%d",
                    session_id,
                    in_tok,
                    out_tok,
                    cap,
                    total_in,
                    total_out,
                )
                _reclaim_stuck_session(
                    db,
                    row,
                    reason=(
                        f"cost-cap — exceeded {cap} tokens in this turn "
                        f"(input={in_tok}, output={out_tok})"
                    ),
                    summary_line=(
                        f"[cost-cap] exceeded {cap} tokens in this turn "
                        f"(input={in_tok}, output={out_tok})"
                    ),
                    now=now,
                    client=client,
                )
                counts["failed"] += 1
            continue

        # The session has settled. Whether it opened a PR is a question for
        # GitHub (a PR from the run's branch), not for the session's text.
        # If GitHub can't be asked, leave the run open for the next poll.
        found = pr_finder.find(row.agent_branch)
        if not found.ok:
            continue
        if found.url:
            outcome = decide_session_outcome(events, status, pr_url=found.url)

        events_text = _events_to_text(events)
        # AFX-183: Keep PR_OPENED sessions unarchived while CI is still
        # being watched so a failed `CI required` check can resume the
        # same session. Archive immediately for non-PR terminal outcomes.
        if outcome.kind != SessionOutcomeKind.PR_OPENED and (
            status != _SESSION_TERMINAL_STATUS
            or outcome.kind
            in (
                SessionOutcomeKind.COMPLETED_NO_PR,
                SessionOutcomeKind.FAILED,
            )
        ):
            _archive_managed_session(client, session_id)

        if outcome.kind == SessionOutcomeKind.FAILED or (
            outcome.kind == SessionOutcomeKind.COMPLETED_NO_PR
            and not _detect_publish_failed(events_text)
        ):
            closed = _close_run_from_outcome(row, outcome, events_text, now=now)
            if closed == "completed_no_pr":
                counts["completed_no_pr"] += 1
            else:
                counts["failed"] += 1
            continue

        if outcome.kind == SessionOutcomeKind.PR_OPENED:
            target_status, pr_url = AgentWorkspaceRunStatus.PR_OPEN, outcome.pr_url
        else:
            # GitHub says no PR: a link in the text does not make one.
            lower = events_text.lower()
            target_status = (
                AgentWorkspaceRunStatus.TESTS_FAILED
                if any(pat in lower for pat in _TESTS_FAILED_PATTERNS)
                else AgentWorkspaceRunStatus.WORKSPACE_FAILED
            )
            pr_url = None
        if (
            target_status == AgentWorkspaceRunStatus.WORKSPACE_FAILED
            and _detect_publish_failed(events_text)
        ):
            row.summary = (
                (row.summary or "") + "\n[poll] " + _redact_secrets(events_text)[-2000:]
            )
            _reclaim_stuck_session(
                db,
                row,
                reason=(
                    "explicit failure signature — publish failed after "
                    "fallbacks (git push, gh api, afx.py block). The "
                    "diff + apply commands are in the session's final "
                    "message."
                ),
                summary_line="[publish-failed] publish failed after fallbacks",
                now=now,
            )
            counts["failed"] += 1
            continue
        row.status = target_status
        row.ended_at = now
        # Keep a tail of the events text in the summary so Wilson
        # can see what happened without logging into the Managed
        # Agents console.
        summary_tail = _redact_secrets(events_text or "(no event text extracted)")[
            -2000:
        ]
        row.summary = (row.summary or "") + "\n[poll] " + summary_tail
        if pr_url is not None:
            row.pr_url = pr_url
            import re

            m = re.search(r"/pull/(\d+)", pr_url)
            if m:
                row.pr_number = int(m.group(1))
            counts["pr_open"] += 1
            if row.id:
                just_opened_ids.add(row.id)
            # AFX-183: Emit the closing `response` activity (with PR link
            # + summary) and file any follow-up findings from the session's
            # final message.
            _report_pr_opened_to_linear(
                row,
                pr_url=pr_url,
                final_message=outcome.final_message,
                now=now,
            )
            # 2026-11-01 Linear-driven handoff: if the PR title
            # starts with `[NEEDS DESIGN]`, the session is kicking
            # back a design question. Flag the Linear issue so
            # Wilson sees it in his `needs-wilson` queue instead of
            # the auto-merge CI thinking everything is normal.
            if _detect_needs_design(events_text) and row.linear_issue_identifier:
                _flag_needs_design_on_linear(row, pr_url)
        elif target_status == AgentWorkspaceRunStatus.TESTS_FAILED:
            counts["tests_failed"] += 1
            _report_terminated_failure_to_linear(
                row,
                reason="the session terminated after reporting failing tests",
                final_message=outcome.final_message,
            )
        else:
            counts["failed"] += 1
            _report_terminated_failure_to_linear(
                row,
                reason="the session terminated without opening a PR",
                final_message=outcome.final_message,
            )

    try:
        db.commit()
    except Exception:
        logger.exception("pe_workspace[poll]: commit failed")
        return counts

    ci_counts = poll_open_pr_ci(
        db,
        now=now,
        client=client,
        pr_finder=pr_finder,
        skip_row_ids=just_opened_ids,
    )
    counts.update(ci_counts)
    return counts


def _report_terminated_failure_to_linear(
    row: AgentWorkspaceRun, *, reason: str, final_message: str
) -> None:
    """Emit a closing `error` activity (or one fallback PE comment) when
    a session terminated without a PR and without a structured
    `session.error` event (AFX-183)."""
    if not row.linear_agent_session_id and not row.linear_issue_identifier:
        return
    body = _redact_secrets(
        f"**PE session failed.**\n\nReason: {reason}.\n\n"
        + (
            f"Final message:\n\n{final_message.strip()[:_COMMENT_MESSAGE_LIMIT]}\n\n"
            if final_message and final_message.strip()
            else ""
        )
        + f"Session: `{row.provider_run_id or '(none)'}` ({row.adapter})"
    )
    emitted = False
    if row.linear_agent_session_id:
        emitted, err = linear_agent_api.emit_error(row.linear_agent_session_id, body)
        if not emitted:
            logger.warning(
                "pe_workspace: emit_error failed on terminated session=%s (%s) — "
                "falling back to ordinary PE comment",
                row.linear_agent_session_id,
                err,
            )
    if row.linear_issue_identifier:
        from agentfx.agents.fleet.linear_pe_queue import handle_stuck_session_failure

        if emitted:
            handle_stuck_session_failure(
                row.linear_issue_identifier,
                comment_body=body,
                escalate=False,
                post_comment=False,
            )
        else:
            handle_stuck_session_failure(
                row.linear_issue_identifier,
                comment_body=body,
                escalate=False,
            )


def _render_ci_failure_prompt(
    row: AgentWorkspaceRun,
    ci_status: PrCiStatus,
    *,
    attempt: int,
    max_attempts: int,
) -> str:
    """Prompt sent back to the PE session (or a same-branch successor)
    when `CI required` fails on its PR's latest commit (AFX-183)."""
    short_sha = (ci_status.head_sha or "")[:10]
    lines = [
        f"`CI required` failed on your PR {row.pr_url or ci_status.pr_url} "
        f"(branch `{row.agent_branch}`, commit `{short_sha}`, "
        f"fix attempt {attempt}/{max_attempts}).",
        "",
        "Failing checks:",
    ]
    for chk in ci_status.failed_checks[:6]:
        header = f"- **{chk['name']}** ({chk['conclusion']})"
        if chk.get("url"):
            header += f" — {chk['url']}"
        lines.append(header)
        if chk.get("output"):
            lines.append(f"  ```\n  {chk['output'][:600]}\n  ```")
    lines += [
        "",
        "Please fix the failure on this same branch (`"
        f"{row.agent_branch}`), verify locally with `make lint` and "
        "`make test-unit`, and push a new commit to the existing PR. "
        "Do NOT open a second PR.",
    ]
    return _redact_secrets("\n".join(lines))


def _render_ci_exhausted_error(
    row: AgentWorkspaceRun,
    ci_status: PrCiStatus,
    *,
    max_attempts: int,
) -> str:
    """Plain-language escalation posted when `CI required` still fails
    after all configured fix attempts (AFX-183)."""
    short_sha = (ci_status.head_sha or "")[:10]
    lines = [
        f"**CI failed after {row.ci_fix_attempts}/{max_attempts} fix attempts — "
        "blocked on Wilson.**",
        "",
        f"PR: {row.pr_url or ci_status.pr_url} (commit `{short_sha}`)",
        "",
        "Failing checks:",
    ]
    for chk in ci_status.failed_checks[:6]:
        entry = f"- **{chk['name']}** ({chk['conclusion']})"
        if chk.get("url"):
            entry += f" — {chk['url']}"
        lines.append(entry)
        if chk.get("output"):
            lines.append(f"  > {chk['output'][:400]}")
    lines += [
        "",
        "Labelled `needs-wilson`. No further automated CI fix attempts will be "
        "started for this PR.",
    ]
    return _redact_secrets("\n".join(lines))


def poll_open_pr_ci(
    db: Session,
    *,
    now: datetime | None = None,
    client: object | None = None,
    pr_finder: BranchPrFinder | None = None,
    skip_row_ids: set[str] | None = None,
) -> dict[str, int]:
    """Watch open PE-authored PRs for `CI required` results (AFX-183).

    - Passed CI with no independent review outstanding, or a closed PR ->
      mark `ci_watch_done=True`, archive the Managed Agents session.
    - Failed `CI required` on a new head SHA:
      - If `ci_fix_attempts < AGENT_PE_MAX_CI_FIX_ATTEMPTS`: increment
        attempts and send the failing check output to the originating
        session via `resume_managed_session`, or spawn a same-branch
        successor if the original session is no longer resumable.
      - Otherwise: mark `ci_watch_done=True`, archive the session, emit
        an `error` activity (or fallback PE comment), and add
        `needs-wilson` so it never loops indefinitely.

    Never raises.
    """
    now = now or datetime.now(UTC)
    counts = {
        "ci_checked": 0,
        "ci_passed": 0,
        "ci_retried": 0,
        "ci_exhausted": 0,
    }
    try:
        rows = (
            db.query(AgentWorkspaceRun)
            .filter(AgentWorkspaceRun.adapter == "managed_agents")
            .filter(AgentWorkspaceRun.status == AgentWorkspaceRunStatus.PR_OPEN)
            .filter(AgentWorkspaceRun.ci_watch_done.is_(False))
            .filter(AgentWorkspaceRun.pr_number.isnot(None))
            .all()
        )
    except Exception:
        logger.exception("pe_workspace[ci-watch]: row scan failed")
        return counts

    if not rows:
        return counts

    age_cutoff = now - timedelta(hours=_CI_WATCH_MAX_AGE_HOURS)
    max_attempts = max(
        1, int(getattr(settings, "AGENT_PE_MAX_CI_FIX_ATTEMPTS", 3) or 3)
    )
    finder = pr_finder or BranchPrFinder()
    managed_client = client

    def _get_client() -> object | None:
        nonlocal managed_client
        if managed_client is None:
            managed_client = _managed_client_or_none()
        return managed_client

    for row in rows:
        if skip_row_ids and row.id in skip_row_ids:
            continue
        counts["ci_checked"] += 1
        created = row.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if created < age_cutoff:
                row.ci_watch_done = True
                if row.provider_run_id:
                    c = _get_client()
                    if c is not None:
                        _archive_managed_session(c, row.provider_run_id)
                continue

        ci = finder.inspect_pr_ci(int(row.pr_number))
        if not ci.ok or ci.ci_state == "pending":
            continue

        if ci.ci_state == "passed" and ci.review_pending:
            continue

        if ci.ci_state in ("passed", "closed"):
            row.ci_watch_done = True
            if row.provider_run_id:
                c = _get_client()
                if c is not None:
                    _archive_managed_session(c, row.provider_run_id)
            if ci.ci_state == "passed":
                counts["ci_passed"] += 1
                if row.linear_agent_session_id and row.ci_fix_attempts > 0:
                    linear_agent_api.emit_response(
                        row.linear_agent_session_id,
                        f"`CI required` is now green on {row.pr_url or ci.pr_url}.",
                    )
            continue

        # ci.ci_state == "failed"
        if ci.head_sha and row.last_ci_failure_sha == ci.head_sha:
            continue
        row.last_ci_failure_sha = ci.head_sha or None

        if row.ci_fix_attempts >= max_attempts:
            row.ci_watch_done = True
            if row.provider_run_id:
                c = _get_client()
                if c is not None:
                    _archive_managed_session(c, row.provider_run_id)
            body = _render_ci_exhausted_error(row, ci, max_attempts=max_attempts)
            emitted = False
            if row.linear_agent_session_id:
                emitted, _ = linear_agent_api.emit_error(
                    row.linear_agent_session_id, body
                )
            if row.linear_issue_identifier:
                from agentfx.agents.fleet.linear_pe_queue import (
                    add_needs_wilson_label,
                )

                add_needs_wilson_label(
                    row.linear_issue_identifier,
                    comment_body=None if emitted else body,
                )
            counts["ci_exhausted"] += 1
            continue

        row.ci_fix_attempts += 1
        attempt = row.ci_fix_attempts
        ci_prompt = _render_ci_failure_prompt(
            row, ci, attempt=attempt, max_attempts=max_attempts
        )
        c = _get_client()
        ok, reason = resume_managed_session(
            db, row=row, message=ci_prompt, now=now, client=c
        )
        if ok:
            counts["ci_retried"] += 1
            if row.linear_agent_session_id:
                linear_agent_api.emit_thought(
                    row.linear_agent_session_id,
                    f"`CI required` failed on `{(ci.head_sha or '')[:10]}` — "
                    f"sent failing check output back to session "
                    f"`{row.provider_run_id}` (attempt {attempt}/{max_attempts}).",
                )
            continue

        # Originating session could not be resumed — spawn a same-branch
        # successor session so the PR still gets its bounded CI fix.
        logger.info(
            "pe_workspace[ci-watch]: session=%s not resumable (%s); "
            "spawning same-branch successor for PR #%s",
            row.provider_run_id,
            reason,
            row.pr_number,
        )
        succ = ManagedAgentsAdapter().dispatch_ci_fix_successor(
            db, parent_row=row, ci_prompt=ci_prompt, now=now
        )
        if succ.accepted and succ.provider_run_id:
            counts["ci_retried"] += 1
            if row.linear_agent_session_id:
                linear_agent_api.update_agent_session_urls(
                    row.linear_agent_session_id,
                    added_external_urls=[
                        {
                            "label": f"CI fix session ({attempt}/{max_attempts})",
                            "url": linear_agent_api.managed_session_url(
                                succ.provider_run_id
                            ),
                        }
                    ],
                )
                linear_agent_api.emit_thought(
                    row.linear_agent_session_id,
                    f"`CI required` failed on `{(ci.head_sha or '')[:10]}` — "
                    f"started same-branch successor session "
                    f"`{succ.provider_run_id}` (attempt {attempt}/{max_attempts}).",
                )
            continue

        # Successor dispatch also failed — block on Wilson, never loop.
        row.ci_watch_done = True
        body = _render_ci_exhausted_error(row, ci, max_attempts=max_attempts)
        emitted = False
        if row.linear_agent_session_id:
            emitted, _ = linear_agent_api.emit_error(row.linear_agent_session_id, body)
        if row.linear_issue_identifier:
            from agentfx.agents.fleet.linear_pe_queue import add_needs_wilson_label

            add_needs_wilson_label(
                row.linear_issue_identifier,
                comment_body=None if emitted else body,
            )
        counts["ci_exhausted"] += 1

    try:
        db.commit()
    except Exception:
        logger.exception("pe_workspace[ci-watch]: commit failed")
    return counts


def _poll_devin_row(
    row: AgentWorkspaceRun,
    *,
    now: datetime,
    db: Session | None = None,
    other_session_succeeded: bool = False,
) -> str:
    """Poll one Devin workspace row via the Devin API v3 org endpoint.
    Updates row in place (caller commits). Returns one of:
      - "pr_open"       → row flipped PR_OPEN with pr_url set
      - "tests_failed"  → row flipped TESTS_FAILED
      - "failed"        → row flipped WORKSPACE_FAILED
      - "still_running" → session not terminal; row untouched
      - "poll_error"    → transient fetch error; row untouched

    Never raises. Credentials (DEVIN_API_KEY) never logged.
    """
    api_key = (getattr(settings, "DEVIN_API_KEY", "") or "").strip()
    org_id = (getattr(settings, "DEVIN_ORG_ID", "") or "").strip()
    if not api_key or not org_id:
        # Flag on but credentials/org absent — can't poll. Leave row for
        # the stuck-row sweeper to eventually reclaim on TTL.
        return "poll_error"

    session_id = row.provider_run_id or ""
    if not session_id:
        return "poll_error"

    url = _devin_session_get_url(org_id, session_id)
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=_DEVIN_HTTP_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        logger.exception("pe_workspace[devin-poll]: GET %s failed", url)
        return "poll_error"

    if resp.status_code == 404:
        _devin_auth_state.clear_row(row.id)
        if row.status == AgentWorkspaceRunStatus.PR_OPEN:
            # The PR already shipped; the session just aged out. Stop
            # refreshing its cost but keep the outcome.
            row.ended_at = now
            return "pr_open"
        # Session gone (Devin TTL passed, or wrong org id). Mark failed
        # so the row doesn't poll forever.
        row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
        row.summary = (
            (row.summary or "")
            + "\n[devin-poll] 404 on session retrieve — Devin dropped the "
            "session or the org id changed. Marked WORKSPACE_FAILED."
        ).strip()
        row.ended_at = now
        return "failed"

    if resp.status_code in _DEVIN_AUTH_HTTP_CODES:
        body_snippet = (resp.text or "")[:200]
        count = _devin_auth_state.record_auth_failure(row.id)
        logger.warning(
            "pe_workspace[devin-poll]: HTTP %s on session %s (%d/%d) body=%r",
            resp.status_code,
            session_id,
            count,
            _DEVIN_AUTH_FAILURE_LIMIT,
            body_snippet,
        )
        if count < _DEVIN_AUTH_FAILURE_LIMIT:
            return "poll_error"

        _devin_auth_state.clear_row(row.id)
        should_pause = not other_session_succeeded
        if should_pause:
            _devin_auth_state.pause(
                status_code=resp.status_code, session_id=session_id, now=now
            )
        _send_devin_auth_alert_once(
            status_code=resp.status_code,
            session_id=session_id,
            issue_identifier=row.linear_issue_identifier,
            attempts=count,
            paused=should_pause,
        )
        summary_line = (
            f"[devin-poll] auth refused: {count} consecutive HTTP "
            f"{resp.status_code} responses on session {session_id}"
        )
        if row.status == AgentWorkspaceRunStatus.PR_OPEN:
            row.summary = ((row.summary or "") + "\n" + summary_line).strip()
            row.ended_at = now
            return "pr_open"
        _reclaim_stuck_session(
            db,
            row,
            reason=(
                f"Devin status check refused with HTTP {resp.status_code} "
                f"({count} consecutive checks)"
            ),
            summary_line=summary_line + "; marked WORKSPACE_FAILED.",
            now=now,
        )
        return "failed"

    if resp.status_code != 200:
        body_snippet = (resp.text or "")[:200]
        logger.warning(
            "pe_workspace[devin-poll]: HTTP %s on session %s body=%r",
            resp.status_code,
            session_id,
            body_snippet,
        )
        return "poll_error"

    _devin_auth_state.record_success(row.id, now=now)

    try:
        data = resp.json()
    except ValueError:
        logger.warning(
            "pe_workspace[devin-poll]: non-JSON response for session %s",
            session_id,
        )
        return "poll_error"

    status_enum = (data.get("status") or data.get("status_enum") or "").lower()
    status_detail = (data.get("status_detail") or "").lower()
    pr_url = _extract_devin_pr_url(data)
    # A session that opened its PR has delivered, even while it idles in a
    # non-terminal status (blocked, waiting_for_user) waiting on review (AFX-134).
    has_pr = bool(pr_url)
    session_done = (
        not status_enum
        or status_enum in _DEVIN_TERMINAL_STATUSES
        or status_detail in _DEVIN_TERMINAL_STATUS_DETAILS
    )
    if not session_done and not has_pr:
        return "still_running"
    first_report = row.status != AgentWorkspaceRunStatus.PR_OPEN

    # Terminal or PR opened — record PR url + ACU consumed if present.
    # v3 returns `acus_consumed` (plural); keep v1 `acu_consumed` fallback.
    acu_consumed = data.get("acus_consumed")
    if acu_consumed is None:
        acu_consumed = data.get("acu_consumed")
    rate = float(getattr(settings, "DEVIN_ACU_USD_RATE", 2.25) or 2.25)
    cost_usd = None
    if isinstance(acu_consumed, (int, float)) and acu_consumed >= 0:
        cost_usd = float(acu_consumed) * rate
        row.llm_usd = cost_usd

    summary_tail = json.dumps(
        {
            "status": status_enum or "<missing>",
            "status_detail": status_detail or None,
            "pull_request_url": pr_url,
            "acus_consumed": acu_consumed,
            "estimated_usd": (round(cost_usd, 4) if cost_usd is not None else None),
        },
        default=str,
    )
    if first_report or session_done:
        row.summary = (row.summary or "") + "\n[devin-poll] " + summary_tail
    # A session still live after its PR keeps ended_at unset, so the
    # poller refreshes its cost until it ends (AFX-135).
    if session_done:
        row.ended_at = now

    if has_pr:
        row.status = AgentWorkspaceRunStatus.PR_OPEN
        row.pr_url = pr_url
        m = re.search(r"/pull/(\d+)", pr_url)
        if m:
            row.pr_number = int(m.group(1))
        return "pr_open"

    # Terminal without a PR URL — treat as WORKSPACE_FAILED. Devin's
    # terminal status without a pull_request means the session
    # completed but didn't ship code (ran out of ACUs, hit a block,
    # etc.). TESTS_FAILED could be inferred from session events in a
    # follow-up; for the initial trial we classify as plain failed.
    row.status = AgentWorkspaceRunStatus.WORKSPACE_FAILED
    return "failed"


__all__ = [
    "WorkspaceTaskSpec",
    "WorkspaceDispatchResult",
    "WorkspaceAdapter",
    "StubWorkspaceAdapter",
    "ManagedAgentsAdapter",
    "DevinWorkspaceAdapter",
    "build_task_slug",
    "dispatches_today",
    "spent_usd_today",
    "check_budget_before_dispatch",
    "billing_pause_until",
    "decide_session_outcome",
    "SessionOutcome",
    "SessionOutcomeKind",
    "devin_dispatch_pause_reason",
    "reset_devin_auth_state",
    "resolve_adapter",
    "sweep_stuck_runs",
    "poll_running_dispatches",
    "poll_open_pr_ci",
    "resume_managed_session",
    "PrCiStatus",
]
