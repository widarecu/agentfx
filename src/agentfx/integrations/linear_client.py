"""Linear GraphQL client for fleet agents to file findings (AFX-11).

Agents call `file_finding(...)` from this module when they want Wilson
to see an actionable item on his phone instead of in email. The
module:

- Matches existing issues by fingerprint. Open issues receive only new
  evidence; closed issues are never updated.
- Enforces a per-agent daily cap (default 5 new issues/day) so a
  misbehaving agent can't bury Triage.
- Files every new issue into **Triage** with the right Type / Area /
  Source / `agent-filed` labels. Never sets priority — Wilson owns
  that when he approves out of Triage.
- Authenticates as the "AgentFX QA" Linear application (OAuth
  client-credentials token from `linear_agent_api.get_qa_token`).
- Never raises. Any error (flag off, no credentials, network, GraphQL) is
  swallowed and logged; the agent code calling it keeps working.

Not in scope here (follow-ups):

- Daily email digest for cap-exceeded findings. Today a cap miss is
  logged WARNING and the agent falls back to its own email path.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import requests

from agentfx.api.core.config import settings
from agentfx.integrations import linear_agent_api

logger = logging.getLogger(__name__)

_LINEAR_API_URL = "https://api.linear.app/graphql"
_HTTP_TIMEOUT_SECONDS = 10.0

# Marker Line we embed in every filed description so dedupe can
# match against it with a simple substring search. Kept intentionally
# verbose so a human reading the issue in Linear sees why it's there.
_FINGERPRINT_MARKER = "**Fingerprint:**"
_OPEN_STATES = {"triage", "backlog", "unstarted", "started"}
_EVIDENCE_MARKER = "**Evidence IDs:**"
_EVIDENCE_ID = re.compile(r"[a-zA-Z0-9_-]+")
# Tickets filed before evidence IDs cited an expired pool lease by this text.
_LEGACY_POOL_LEASE = re.compile(
    r"(?<![\w-])(account_id=[^\s;`]+ run_id=[^\s;`]+ lease_expires_at=[^\s;`]+)"
)


@dataclass(frozen=True)
class FindingEvidence:
    id: str
    observed_at: str | None
    detail: str = ""


@dataclass(frozen=True)
class LegacyTradeCitation:
    run_id: str
    entry_minute: str
    exit_minute: str | None = None


# ─────────────────────────────────────────────────────────────────────
# Public shapes
# ─────────────────────────────────────────────────────────────────────


@dataclass
class FindingSpec:
    """What an agent hands to `file_finding` — everything needed to
    land a Triage issue (or comment on the existing one)."""

    fingerprint: str  # Stable id, e.g. "qa:pool-stuck-lease" or "qa:<work-order-hash>"
    title: str  # Issue title — one short line
    body: str  # Markdown body (Agent finding template content)
    source_label: str  # "QA agent" / "PE agent" / "PM agent" / "Research agent"
    type_label: (
        str  # "Bug" / "Feature" / "Improvement" / "Chore" / "Incident" / "Test gap"
    )
    area_label: str  # "Backtest" / "Paper runner" / "Agent fleet" / etc.
    risk_label: str = "Normal"  # "Normal" or "Money-path"
    extra_labels: list[str] = field(default_factory=list)  # e.g. "Found in: Staging"
    evidence: str | None = None
    evidence_items: tuple[FindingEvidence, ...] = ()
    legacy_trade_citations: dict[str, LegacyTradeCitation] = field(default_factory=dict)


@dataclass
class FilingResult:
    """What `file_finding` returns. Never raises; failure cases are
    expressed as `filed=False` with a `reason`."""

    filed: bool
    issue_id: str | None = None  # Linear's internal uuid
    identifier: str | None = None  # Human-readable, e.g. "AFX-42"
    url: str | None = None
    action: str = ""
    reason: str = ""  # Human-readable detail (success → "" / "ok")
    state_name: str | None = (
        None  # Existing or prior Linear state (e.g. "In Progress", "Done")
    )
    matched_identifier: str | None = None
    evidence_items: tuple[FindingEvidence, ...] = ()


# ─────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────


def file_finding(
    spec: FindingSpec,
    *,
    now: datetime | None = None,
    actor: str = "qa",
) -> FilingResult:
    """Agents call this. Dedupes, caps, and files. Never raises.

    - `actor="qa"` (default): authenticates as "AgentFX QA"
      (`LINEAR_QA_CLIENT_ID` / `LINEAR_QA_CLIENT_SECRET`).
    - `actor="pe"`: authenticates as "AgentFX Platform Engineer"
      (`LINEAR_AGENT_CLIENT_ID` / `LINEAR_AGENT_CLIENT_SECRET`).
      Never falls back across roles.
    - If `AGENT_LINEAR_ENABLED=False` → returns `filed=False, action="skipped:flag_off"`.
    - If credentials are missing → `filed=False, action="skipped:no_credentials"`;
      if no token can be minted → `action="skipped:token_error"`.
    - On an open match, comment at most once a UTC night and only with new evidence.
    - On a closed match, only post-fix evidence for a Done case can create
      a new linked ticket. Never change the old ticket.
    - If the per-agent daily cap is already hit → returns
      `filed=False, action="skipped:cap_hit"`. Caller should log /
      email the finding itself.
    - Else creates a Triage issue, returns `filed=True, action="created"`.
    """
    spec = replace(
        spec,
        evidence_items=tuple(
            {
                item.id: item
                for item in spec.evidence_items
                if _EVIDENCE_ID.fullmatch(item.id)
            }.values()
        ),
    )
    try:
        result = _file_finding(
            spec, now=(now or datetime.now(UTC)).astimezone(UTC), actor=actor
        )
    except Exception:
        logger.exception("linear_client: filing failed for %s", spec.fingerprint)
        result = FilingResult(filed=False, action="skipped:linear_read_failed")
    return replace(result, evidence_items=spec.evidence_items)


def _file_finding(spec: FindingSpec, *, now: datetime, actor: str) -> FilingResult:
    if not bool(getattr(settings, "AGENT_LINEAR_ENABLED", False)):
        return FilingResult(filed=False, action="skipped:flag_off")

    if actor == "pe":
        token, token_err = linear_agent_api.get_app_token()
        refresh_fn = _refresh_pe_token
        cred_env_names = "LINEAR_AGENT_CLIENT_ID / LINEAR_AGENT_CLIENT_SECRET"
        actor_label = "AgentFX Platform Engineer"
    else:
        token, token_err = linear_agent_api.get_qa_token()
        refresh_fn = _refresh_qa_token
        cred_env_names = "LINEAR_QA_CLIENT_ID / LINEAR_QA_CLIENT_SECRET"
        actor_label = "AgentFX QA"

    if token is None:
        if token_err == "no_credentials":
            logger.warning(
                "linear_client: AGENT_LINEAR_ENABLED=true but %s not set; "
                "skipping finding %r",
                cred_env_names,
                spec.fingerprint,
            )
            return FilingResult(
                filed=False,
                action="skipped:no_credentials",
                reason=f"{cred_env_names} not set",
            )
        logger.warning(
            "linear_client: could not get an %s token (%s); skipping finding %r",
            actor_label,
            token_err,
            spec.fingerprint,
        )
        return FilingResult(filed=False, action="skipped:token_error", reason=token_err)

    client = _build_client(token, refresh=refresh_fn)
    team_key = getattr(settings, "AGENT_LINEAR_TEAM_KEY", "AFX") or "AFX"

    existing = _search_open_by_fingerprint(client, team_key, spec.fingerprint)
    if existing is not None:
        return _comment_on_open_issue(client, existing, spec, now=now)

    closed_nodes = _search_closed_by_fingerprint(client, team_key, spec.fingerprint)
    closed_match = _pick_closed_candidate(closed_nodes)
    target = None
    recurrence_id = None
    related = []
    if closed_match is not None:

        def resolve(match: dict) -> FilingResult | None:
            nonlocal target, recurrence_id, related
            history = {}
            while True:
                chain = _canonical_chain(client, match)
                target = chain[-1] if chain else match
                if not chain or target["id"] in history:
                    return _matched_result(target, "skipped:unresolved_match")
                history.update((node["id"], node) for node in chain)
                state = _issue_state(target)
                if state == "open":
                    return _comment_on_open_issue(client, target, spec, now=now)
                if state == "canceled":
                    return _matched_result(target, "skipped:declined")
                if state != "done":
                    return _matched_result(target, "skipped:unresolved_match")
                completed_at = _parse_timestamp(target.get("completedAt"))
                if completed_at is None or not any(
                    observed_at > completed_at
                    for item in spec.evidence_items
                    if (observed_at := _parse_timestamp(item.observed_at)) is not None
                ):
                    return _matched_result(target, "skipped:explained")

                # One successor per canonical case, even if an operator re-closes it.
                recurrence_id = _stable_linear_id(f"recurrence:{target['id']}")
                recurrence = _fetch_issue(client, recurrence_id)
                if recurrence is None:
                    history.update((node["id"], node) for node in closed_nodes)
                    related = [
                        node for key, node in history.items() if key != target["id"]
                    ]
                    return None
                if _issue_state(recurrence) == "open":
                    return _matched_result(
                        target, "skipped:recurrence_exists", issue=recurrence
                    )
                match = recurrence

        try:
            outcome = resolve(closed_match)
        except Exception:
            logger.exception(
                "linear_client: could not verify closed match %s",
                closed_match.get("identifier"),
            )
            return _matched_result(target or closed_match, "skipped:linear_read_failed")
        if outcome is not None:
            return outcome

    # 2. Per-agent daily cap — bail out before creating if the cap
    #    is already hit so repeated low-signal findings don't bury
    #    Triage.
    cap = _daily_cap_per_agent()
    try:
        files_today = _count_files_today(
            client, team_key, source_label=spec.source_label, now=now
        )
    except Exception:
        logger.exception(
            "linear_client: cap count failed for source=%s", spec.source_label
        )
        files_today = 0
    if files_today >= cap:
        logger.warning(
            "linear_client: cap hit for source=%s (%d/%d today); finding %r not filed",
            spec.source_label,
            files_today,
            cap,
            spec.fingerprint,
        )
        return _matched_result(target, "skipped:cap_hit")

    # 3. Create new Triage issue.
    try:
        if target is not None and recurrence_id is not None:
            spec = replace(spec, body=_render_recurrence_body(spec, target, related))
            created = _create_triage_issue(
                client, team_key=team_key, spec=spec, now=now, issue_id=recurrence_id
            )
        else:
            created = _create_triage_issue(
                client, team_key=team_key, spec=spec, now=now
            )
    except Exception:
        logger.exception(
            "linear_client: issue create failed for fingerprint=%s",
            spec.fingerprint,
        )
        return _matched_result(target, "skipped:create_failed")

    if created is None:
        return _matched_result(target, "skipped:create_failed")

    logger.info(
        "linear_client: filed Triage issue %s for fingerprint=%s (source=%s)",
        created["identifier"],
        spec.fingerprint,
        spec.source_label,
    )
    return FilingResult(
        filed=True,
        issue_id=created["id"],
        identifier=created["identifier"],
        url=created.get("url"),
        action="created",
        matched_identifier=target["identifier"] if target else None,
    )


# ─────────────────────────────────────────────────────────────────────
# GraphQL helpers (small, no abstraction overhead)
# ─────────────────────────────────────────────────────────────────────


def _refresh_qa_token() -> str | None:
    """Force-refresh the AgentFX QA token (used after a 401)."""
    token, _ = linear_agent_api.get_qa_token(force_refresh=True)
    return token


def _refresh_pe_token() -> str | None:
    """Force-refresh the AgentFX Platform Engineer token (used after a 401)."""
    token, _ = linear_agent_api.get_app_token(force_refresh=True)
    return token


class _BearerSession(requests.Session):
    """Session that sends `Authorization: Bearer <token>` and, on a 401,
    force-refreshes the token once and retries that request once.

    `refresh` is the owning application's own refresh function, so a
    session never refreshes (or uses) another application's token.
    """

    def __init__(self, token: str, refresh: Callable[[], str | None] | None) -> None:
        super().__init__()
        self._refresh = refresh
        self.headers.update(
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        )

    def post(self, url, data=None, json=None, **kwargs):  # type: ignore[override]
        resp = super().post(url, data=data, json=json, **kwargs)
        if resp.status_code == 401 and self._refresh is not None:
            logger.info("linear_client: 401 from Linear; refreshing token once")
            new_token = self._refresh()
            if new_token:
                self.headers["Authorization"] = f"Bearer {new_token}"
                resp = super().post(url, data=data, json=json, **kwargs)
        return resp


def _build_client(
    token: str, *, refresh: Callable[[], str | None] | None = None
) -> requests.Session:
    """Session carrying an OAuth app token as `Authorization: Bearer`.
    One forced refresh and retry on a 401 when `refresh` is given;
    anything still failing goes through the callers' normal failure
    path (never raised to agent code)."""
    return _BearerSession(token, refresh)


def _gql(client: requests.Session, query: str, variables: dict[str, Any]) -> dict:
    """Execute a GraphQL request. Returns the `data` field; raises on
    HTTP error / GraphQL errors so callers can log + swallow uniformly.

    Linear uses HTTP 400 for schema violations + complexity-gate
    rejections, with the actual error in the response body — so we
    parse the body BEFORE `raise_for_status()` and surface the real
    error message. Without this, a 400 only shows "Bad Request" in
    logs, which cost us ~15 min debugging on 2026-10-27.
    """
    resp = client.post(
        _LINEAR_API_URL,
        json={"query": query, "variables": variables},
        timeout=_HTTP_TIMEOUT_SECONDS,
    )
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if payload.get("errors"):
        raise RuntimeError(
            f"linear graphql errors (status={resp.status_code}): {payload['errors']}"
        )
    resp.raise_for_status()
    return payload.get("data") or {}


def _paginated_nodes(fetch: Callable[[str | None], dict]) -> list[dict]:
    nodes: list[dict] = []
    seen = set()
    cursor = None
    while True:
        connection = fetch(cursor)
        nodes.extend(connection["nodes"])
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return nodes
        cursor = page["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("Invalid Linear pagination cursor")
        seen.add(cursor)


def _search_by_fingerprint(
    client: requests.Session, team_key: str, fingerprint: str, *, closed: bool
) -> list[dict]:
    marker = f"{_FINGERPRINT_MARKER} `{fingerprint}`"
    query = """
    query SearchByFingerprint($query: String!, $teamKey: String!, $after: String) {
      issues(
        first: 25, after: $after, includeArchived: true,
        filter: {
          team: { key: { eq: $teamKey } },
          state: { type: { STATE_FILTER: ["completed", "canceled", "duplicate"] } },
          description: { contains: $query }
        }
      ) {
        nodes { id identifier url archivedAt completedAt canceledAt state { name type } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """.replace("STATE_FILTER", "in" if closed else "nin")
    return _paginated_nodes(
        lambda after: _gql(
            client, query, {"query": marker, "teamKey": team_key, "after": after}
        )["issues"]
    )


def _search_open_by_fingerprint(
    client: requests.Session, team_key: str, fingerprint: str
) -> dict | None:
    nodes = _search_by_fingerprint(client, team_key, fingerprint, closed=False)
    return next((node for node in nodes if not node.get("archivedAt")), None) or (
        nodes[0] if nodes else None
    )


def _search_closed_by_fingerprint(
    client: requests.Session, team_key: str, fingerprint: str
) -> list[dict]:
    return _search_by_fingerprint(client, team_key, fingerprint, closed=True)


def _fetch_issue(client: requests.Session, issue_id: str) -> dict | None:
    query = """
    query ReadIssue($id: ID!) {
      issues(first: 1, includeArchived: true, filter: { id: { eq: $id } }) {
        nodes { id identifier url archivedAt completedAt canceledAt description state { name type } }
      }
    }
    """
    nodes = _gql(client, query, {"id": issue_id})["issues"]["nodes"]
    return nodes[0] if nodes else None


def _issue_state(issue: dict) -> str:
    state = issue.get("state") or {}
    if not isinstance(state, dict):
        return "unknown"
    state_type, state_name = state.get("type"), state.get("name")
    if (
        not isinstance(state_type, str)
        or not isinstance(state_name, str)
        or not state_name.strip()
    ):
        return "unknown"
    state_type, state_name = state_type.strip().lower(), state_name.strip().lower()
    if state_type == "duplicate" or state_name == "duplicate":
        return "duplicate"
    if state_type == "canceled" or state_name in {"canceled", "cancelled"}:
        return "canceled"
    if state_type == "completed":
        return "done"
    if (
        state_name != "done"
        and state_type in _OPEN_STATES
        and not issue.get("archivedAt")
    ):
        return "open"
    return "unknown"


def _parse_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp.astimezone(UTC) if timestamp.tzinfo is not None else None


def _pick_closed_candidate(nodes: list[dict]) -> dict | None:
    precedence = {"done": 3, "canceled": 2, "duplicate": 1}
    return max(
        nodes,
        key=lambda issue: (
            precedence.get(_issue_state(issue), 0),
            _parse_timestamp(issue.get("completedAt") or issue.get("canceledAt"))
            or datetime.min.replace(tzinfo=UTC),
            issue["id"],
        ),
        default=None,
    )


def _duplicate_target_id(client: requests.Session, issue_id: str) -> str | None:
    query = """
    query IssueRelations($id: String!, $after: String) {
      issue(id: $id) {
        relations(first: 25, after: $after, includeArchived: true) {
          nodes { type relatedIssue { id } }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    targets = {
        rel["relatedIssue"]["id"]
        for rel in _paginated_nodes(
            lambda after: _gql(client, query, {"id": issue_id, "after": after})[
                "issue"
            ]["relations"]
        )
        if rel["type"] == "duplicate"
    }
    if len(targets) > 1:
        raise ValueError("Multiple Linear duplicate targets")
    return next(iter(targets), None)


def _canonical_chain(client: requests.Session, match: dict) -> list[dict]:
    issue_id = match["id"]
    chain = []
    seen = set()
    while issue_id not in seen:
        seen.add(issue_id)
        issue = _fetch_issue(client, issue_id)
        if issue is None or issue["id"] != issue_id:
            return []
        chain.append(issue)
        state = _issue_state(issue)
        if state not in {"duplicate", "canceled"}:
            return chain
        # Linear can represent a duplicate as a Canceled state plus a relation.
        target = _duplicate_target_id(client, issue_id)
        if target is None:
            return [] if state == "duplicate" else chain
        issue_id = target
    return []


def _matched_result(
    match: dict | None, action: str, *, issue: dict | None = None, filed: bool = False
) -> FilingResult:
    issue = issue or match or {}
    state = issue.get("state")
    state_name = state.get("name") if isinstance(state, dict) else None
    return FilingResult(
        filed=filed,
        issue_id=issue.get("id"),
        identifier=issue.get("identifier"),
        url=issue.get("url"),
        action=action,
        state_name=state_name if isinstance(state_name, str) else None,
        matched_identifier=match.get("identifier") if match else None,
    )


def _stable_linear_id(key: str) -> str:
    name = uuid.uuid5(uuid.NAMESPACE_URL, f"agentfx:linear:{key}")
    # Linear accepts caller-supplied UUIDs with v4 bits; the name keeps retries idempotent.
    return str(uuid.UUID(bytes=name.bytes, version=4))


def _read_comments(client: requests.Session, issue_id: str) -> list[dict]:
    query = """
    query IssueEvidence($id: String!, $after: String) {
      issue(id: $id) {
        comments(first: 50, after: $after, includeArchived: true) {
          nodes { id body }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    return _paginated_nodes(
        lambda after: _gql(client, query, {"id": issue_id, "after": after})["issue"][
            "comments"
        ]
    )


def _cited_evidence_ids(spec: FindingSpec, history: list[str]) -> set[str]:
    cited = set()
    by_detail: dict[str, set[str]] = {}
    for item in spec.evidence_items:
        if item.detail:
            by_detail.setdefault(item.detail, set()).add(item.id)
    for body in history:
        tokens = set(_EVIDENCE_ID.findall(body))
        cited.update(tokens)
        if by_detail:
            for lease in _LEGACY_POOL_LEASE.findall(body):
                cited.update(by_detail.get(lease, ()))
        if spec.source_label == "PE agent" and spec.evidence:
            note = " ".join(spec.evidence.split())
            if any(
                " ".join(paragraph.split()) == note for paragraph in body.split("\n\n")
            ):
                cited.update(item.id for item in spec.evidence_items)
        # Older QA tickets cited a run and an entry→exit time range, not a trade ID.
        for evidence_id, citation in spec.legacy_trade_citations.items():
            exit_pattern = (
                re.escape(citation.exit_minute)
                if citation.exit_minute
                else r"\d{2}:\d{2}"
            )
            if citation.run_id in tokens and re.search(
                rf"(?<![\w]){re.escape(citation.entry_minute)}(?::00)?Z?\s*(?:→|–|-)\s*{exit_pattern}(?!\d)",
                body,
            ):
                cited.add(evidence_id)
    return cited


def _comment_on_open_issue(
    client: requests.Session, issue: dict, spec: FindingSpec, *, now: datetime
) -> FilingResult:
    if _issue_state(issue) != "open":
        return _matched_result(issue, "skipped:unresolved_match")
    if not spec.evidence_items:
        return _matched_result(issue, "skipped:no_new_evidence")
    try:
        comment_id = _stable_linear_id(
            f"evidence:{issue['id']}:{now.date().isoformat()}"
        )
        comments = _read_comments(client, issue["id"])
        if any(comment["id"] == comment_id for comment in comments):
            return _matched_result(issue, "skipped:nightly_comment_limit")
        # Recheck state after comment pagination; an operator may have closed it.
        fresh = _fetch_issue(client, issue["id"])
        if fresh is None or fresh["id"] != issue["id"] or _issue_state(fresh) != "open":
            return _matched_result(fresh or issue, "skipped:unresolved_match")
        history = [fresh["description"] or "", *(c["body"] for c in comments)]
        cited = _cited_evidence_ids(spec, history)
        new_items = tuple(item for item in spec.evidence_items if item.id not in cited)
        if not new_items:
            return _matched_result(fresh, "skipped:no_new_evidence")
    except Exception:
        logger.exception(
            "linear_client: could not verify evidence on %s", issue.get("identifier")
        )
        return _matched_result(issue, "skipped:linear_read_failed")

    comment_spec = replace(spec, evidence_items=new_items)
    if len(new_items) != len(spec.evidence_items):
        comment_spec = replace(comment_spec, evidence="")
    try:
        if _add_comment(
            client,
            issue_id=fresh["id"],
            body=_render_dedupe_comment(comment_spec, now=now),
            comment_id=comment_id,
        ):
            return _matched_result(fresh, "commented", filed=True)
    except Exception:
        logger.exception(
            "linear_client: comment append failed for %s", fresh["identifier"]
        )
    return _matched_result(fresh, "skipped:dedupe_comment_failed")


def _count_files_today(
    client: requests.Session,
    team_key: str,
    *,
    source_label: str,
    now: datetime,
) -> int:
    """Count issues created today in this UTC day that carry the
    agent-filed flag AND this source agent's label. Used to enforce
    the per-agent daily cap."""
    day_start = datetime(now.year, now.month, now.day, tzinfo=UTC).isoformat()
    query = """
    query CountToday($teamKey: String!, $after: DateTimeOrDuration!, $src: String!) {
      issues(
        first: 50,
        filter: {
          team: { key: { eq: $teamKey } },
          createdAt: { gte: $after },
          labels: { name: { in: ["agent-filed", $src] } }
        }
      ) {
        nodes { id labels { nodes { name } } }
      }
    }
    """
    data = _gql(
        client,
        query,
        {"teamKey": team_key, "after": day_start, "src": source_label},
    )
    nodes = (data.get("issues") or {}).get("nodes") or []
    # Linear's label filter is OR-of-names. Count only rows that have
    # BOTH labels so we don't over-count issues merely labelled
    # `agent-filed` by a different agent.
    count = 0
    for n in nodes:
        names = {lab["name"] for lab in (n.get("labels") or {}).get("nodes", [])}
        if "agent-filed" in names and source_label in names:
            count += 1
    return count


def _create_triage_issue(
    client: requests.Session,
    *,
    team_key: str,
    spec: FindingSpec,
    now: datetime,
    issue_id: str | None = None,
) -> dict | None:
    """Resolve team + label ids, then create a Triage issue. Returns
    the created {id, identifier, url} or None on API failure."""
    team_id, label_ids = _resolve_team_and_labels(
        client,
        team_key=team_key,
        names=[
            "agent-filed",
            spec.source_label,
            spec.type_label,
            spec.area_label,
            spec.risk_label,
            *spec.extra_labels,
        ],
    )
    if team_id is None:
        logger.error("linear_client: team %r not found", team_key)
        return None

    recurrence_fields = {}
    if issue_id is not None:
        query = """
        query TriageState($teamId: String!) {
          team(id: $teamId) {
            states(filter: { type: { eq: "triage" } }) { nodes { id } }
          }
        }
        """
        states = _gql(client, query, {"teamId": team_id})["team"]["states"]["nodes"]
        if len(states) != 1:
            return None
        recurrence_fields = {"id": issue_id, "stateId": states[0]["id"]}

    description = _render_body_with_fingerprint(spec, now=now)
    mutation = """
    mutation CreateTriage($input: IssueCreateInput!) {
      issueCreate(input: $input) {
        success
        issue { id identifier url }
      }
    }
    """
    data = _gql(
        client,
        mutation,
        {
            "input": {
                "teamId": team_id,
                "title": spec.title[:255],
                "description": description,
                "labelIds": label_ids,
                **recurrence_fields,
                # Explicit stateId lookup would be nicer but Linear
                # routes newly-created issues through the team's
                # triage flow when no stateId is provided AND the
                # team has triage enabled (confirmed for AFX team).
            }
        },
    )
    created = ((data.get("issueCreate") or {}).get("issue")) or None
    if created is None or not (data.get("issueCreate") or {}).get("success"):
        logger.error("linear_client: issueCreate reported failure for %r", spec.title)
        return None
    return created


def _add_comment(
    client: requests.Session, *, issue_id: str, body: str, comment_id: str
) -> bool:
    mutation = """
    mutation AddComment($input: CommentCreateInput!) {
      commentCreate(input: $input) { success }
    }
    """
    data = _gql(
        client,
        mutation,
        {"input": {"id": comment_id, "issueId": issue_id, "body": body}},
    )
    return bool((data.get("commentCreate") or {}).get("success"))


def _resolve_team_and_labels(
    client: requests.Session, *, team_key: str, names: list[str]
) -> tuple[str | None, list[str]]:
    """Fetch team id + the ids of the named labels in one query.

    Labels that don't exist on the team are silently dropped — Linear
    rejects unknown label ids on `issueCreate`, so attaching only
    recognised ones keeps the filing path robust against a label
    being renamed/retired.

    `first: 50` is chosen deliberately: Linear's GraphQL complexity
    gate rejects anything above ~100 nested label rows (seen
    2026-10-27 as HTTP 400 "Query too complex. Complexity: 15055.
    Maximum: 10000" when using 250). AFX currently has 37 labels, so
    50 is comfortable headroom. If a team ever exceeds 50 labels,
    label resolution would silently miss the overflow — unlikely in
    practice, and `_resolve_team_and_labels` already warns about
    unresolved labels.
    """
    query = """
    query ResolveTeamAndLabels($teamKey: String!) {
      teams(filter: { key: { eq: $teamKey } }) {
        nodes {
          id
          labels(first: 50) { nodes { id name } }
        }
      }
    }
    """
    data = _gql(client, query, {"teamKey": team_key})
    nodes = (data.get("teams") or {}).get("nodes") or []
    if not nodes:
        return None, []
    team = nodes[0]
    team_id = team["id"]
    requested = {n for n in names if n}
    found: dict[str, str] = {}
    for lab in (team.get("labels") or {}).get("nodes", []):
        if lab["name"] in requested:
            found[lab["name"]] = lab["id"]
    # Preserve caller's order; drop unknowns silently.
    label_ids = [found[n] for n in names if n in found]
    missing = requested - set(found.keys())
    if missing:
        logger.warning(
            "linear_client: label(s) not found on team %s, dropping: %s",
            team_key,
            sorted(missing),
        )
    return team_id, label_ids


# ─────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────


def _render_body_with_fingerprint(spec: FindingSpec, *, now: datetime) -> str:
    """Agent finding template body + the fingerprint marker so dedupe
    can match later. The marker lives at the very end so humans see
    the content first."""
    ts = now.strftime("%Y-%m-%d %H:%M UTC")
    sections = [
        spec.body.strip(),
        "",
        "---",
        f"*Filed by {spec.source_label} at {ts}.*",
        "",
        f"{_FINGERPRINT_MARKER} `{spec.fingerprint}`",
        _render_evidence_ids(spec.evidence_items),
    ]
    return "\n".join(sections)


def _render_dedupe_comment(spec: FindingSpec, *, now: datetime) -> str:
    """What we post as a new comment when dedupe matches an existing
    open issue — the fresh evidence, not the whole template again."""
    if spec.evidence is not None:
        return "\n\n".join(
            text
            for text in (
                spec.evidence.strip(),
                _render_evidence_ids(spec.evidence_items),
            )
            if text
        )
    ts = now.strftime("%Y-%m-%d %H:%M UTC")
    body = (
        f"**{spec.source_label} saw this again at {ts}.**\n\n"
        f"{spec.body.strip()}\n\n"
        f"_(Dedupe fingerprint: `{spec.fingerprint}`)_"
    )
    return "\n\n".join(
        text for text in (body, _render_evidence_ids(spec.evidence_items)) if text
    )


def _render_evidence_ids(items: tuple[FindingEvidence, ...]) -> str:
    if not items:
        return ""
    return (
        _EVIDENCE_MARKER
        + " "
        + ", ".join(
            f"`{item.id}`"
            + (
                f" ({timestamp.isoformat()})"
                if (timestamp := _parse_timestamp(item.observed_at))
                else ""
            )
            + (f" — {item.detail}" if item.detail else "")
            for item in items
        )
    )


def _render_recurrence_body(
    spec: FindingSpec, target: dict, related: list[dict]
) -> str:
    def link(issue: dict) -> str:
        if not issue.get("identifier") or not issue.get("url"):
            raise ValueError("Missing Linear issue link")
        return f"[{issue['identifier']}]({issue['url']})"

    header = f"**Recurrence of:** {link(target)}"
    if related:
        header += "\n\n**Related earlier tickets:** " + ", ".join(map(link, related))
    return f"{header}\n\n{spec.body}"


def _daily_cap_per_agent() -> int:
    val = getattr(settings, "AGENT_LINEAR_DAILY_CAP_PER_AGENT", 5)
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 5


_FOLLOWUP_HEADING_RE = re.compile(
    r"^\s*#{2,3}\s+follow[\s-]?up\s+findings\s*$", re.IGNORECASE
)
_ANY_H2_RE = re.compile(r"^\s*#{1,2}\s+\S")
_FOLLOWUP_FIELD_RE = re.compile(
    r"^\s*[-*]\s*(?:\*\*)?(Title|Type|Area|Risk|Fingerprint|Details)(?::\*\*|\*\*\s*:|:)\s*(.+?)\s*$",
    re.IGNORECASE,
)


def _followup_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or "finding"


def parse_followup_findings(
    final_message: str, *, source_issue: str = ""
) -> list[FindingSpec]:
    """Extract structured follow-up findings from a PE session's final message.

    The PE prompt (AFX-183) tells the session not to write to Linear
    directly; instead, out-of-scope discoveries go under a
    `## Follow-up findings` section with `- **Title:** ...` items and
    optional `Type`, `Area`, `Risk`, `Fingerprint`, and `Details`
    sub-bullets. The backend then files each into Triage as the PE app.
    """
    if not final_message:
        return []

    lines = final_message.splitlines()
    in_section = False
    raw_items: list[dict[str, str]] = []
    current: dict[str, str] | None = None

    for line in lines:
        if _FOLLOWUP_HEADING_RE.match(line):
            in_section = True
            continue
        if not in_section:
            continue
        if _ANY_H2_RE.match(line):
            break
        m = _FOLLOWUP_FIELD_RE.match(line)
        if m:
            key = m.group(1).lower()
            val = m.group(2).strip()
            if key == "title":
                if current is not None and current.get("title"):
                    raw_items.append(current)
                current = {"title": val}
            elif current is not None:
                current[key] = val

    if current is not None and current.get("title"):
        raw_items.append(current)

    specs: list[FindingSpec] = []
    for item in raw_items:
        title = item["title"]
        if title.lower() in ("none", "(none)", "n/a"):
            continue
        fp = item.get("fingerprint") or f"pe-followup:{_followup_slug(title)}"
        details = item.get("details") or title
        evidence_items = (
            (
                FindingEvidence(
                    f"pe_note_{_stable_linear_id(' '.join(details.split()))}", None
                ),
            )
            if item.get("details")
            else ()
        )
        body_parts = [details]
        if source_issue:
            body_parts.append(f"\nDiscovered during PE session on {source_issue}.")
        specs.append(
            FindingSpec(
                fingerprint=fp,
                title=title,
                body="\n".join(body_parts),
                source_label="PE agent",
                type_label=item.get("type") or "Improvement",
                area_label=item.get("area") or "Agent fleet",
                risk_label=item.get("risk") or "Normal",
                evidence=details if evidence_items else None,
                evidence_items=evidence_items,
            )
        )
    return specs


def file_followup_findings(
    final_message: str,
    *,
    source_issue: str = "",
    now: datetime | None = None,
) -> list[FilingResult]:
    """Parse and file any follow-up findings from a PE session's final
    message into Linear Triage as the PE app (under the existing dedupe
    and daily-cap rules). Never raises."""
    specs = parse_followup_findings(final_message, source_issue=source_issue)
    results: list[FilingResult] = []
    for spec in specs:
        try:
            results.append(file_finding(spec, now=now, actor="pe"))
        except Exception:
            logger.exception(
                "linear_client: unexpected error filing PE follow-up %r",
                spec.fingerprint,
            )
    return results


__all__ = [
    "FindingEvidence",
    "FindingSpec",
    "FilingResult",
    "file_finding",
    "parse_followup_findings",
    "file_followup_findings",
]
