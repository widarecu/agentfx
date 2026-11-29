"""Linear-driven work queue for the PE agent (2026-11-01 rewrite).

The PE loop used to read QA `agent_decisions` rows from the DB and
dispatch HIGH-confidence Opus-generated proposals. That was wrong:
Wilson promotes tickets Triage → Ready in Linear expecting the PE
agent to act on them, but the DB-driven path never looked at Linear
state. CLAUDE.md's rule "agents work Ready only" was enforced
nowhere.

Linear is now the queue. The DB (`agent_workspace_runs`) is just a
local cache tracking individual dispatch attempts and their session
lifecycle.

Flow:
  QA finds divergence → files Linear ticket (Triage, agent-filed)
                              ↓
              Wilson promotes Triage → Ready
                              ↓
  PE scan tick lists Ready issues via `list_ready_dispatch_candidates`
                              ↓
  For each candidate (up to PE_LINEAR_MAX_DISPATCH_PER_SCAN):
    1. `transition_to_in_progress` (atomic lock — second scan sees
        In Progress and skips)
    2. insert AgentWorkspaceRun(PENDING, linear_issue_identifier=…)
    3. sessions.create via Managed Agents adapter
    4a. Success → row=RUNNING; session runs; PR opens → Linear's
         own GitHub integration moves issue to In Review.
    4b. Workspace failure → row=WORKSPACE_FAILED; the PE undoes its
         own claim (Ready, via `rollback_to_ready`) because no
         workspace started; next scan picks it up unless the retry
         gate stops it. A started session is never rolled back.

Retry gate: if an issue has ≥2 WORKSPACE_FAILED rows and the last
two share a failure signature (same error class + message prefix,
ignoring run ids / timestamps), stop retrying — label it
`needs-wilson` and post a comment with both signatures. See
`should_file_for_attention`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import requests

from agentfx.api.core.config import settings
from agentfx.integrations import linear_agent_api, linear_delivery
from agentfx.integrations.claim_store import ClaimStoreError, GitHubClaims, Taker
from agentfx.integrations.linear_client import _build_client, _gql

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Shapes
# ─────────────────────────────────────────────────────────────────────


MAX_PROMPT_COMMENTS = 20
MAX_COMMENT_CHARS = 4000
_CLAIM_COMMENT_PREFIX = "<!-- afx:claim"


@dataclass
class IssueComment:
    """One human or agent comment on a ticket, as the prompt shows it."""

    author: str
    created_at: str  # ISO timestamp
    body: str


def _parse_comments(raw: Any) -> list[IssueComment]:
    """Comments from a Linear `comments` connection: machine claim
    comments dropped, the 20 most recent kept, oldest first, each body
    cut to ~4000 characters."""
    nodes = (raw or {}).get("nodes") or []
    comments = [
        IssueComment(
            author=((n.get("user") or {}).get("name") or "unknown"),
            created_at=n.get("createdAt") or "",
            body=(n.get("body") or "").strip()[:MAX_COMMENT_CHARS],
        )
        for n in nodes
        if (n.get("body") or "").strip()
        and not (n.get("body") or "").lstrip().startswith(_CLAIM_COMMENT_PREFIX)
    ]
    comments.sort(key=lambda c: c.created_at)
    return comments[-MAX_PROMPT_COMMENTS:]


@dataclass
class ReadyIssue:
    """One Ready-state Linear issue PE might dispatch to a workspace.

    Everything the dispatcher needs to build a session prompt — no
    GraphQL noise, no label-id → name resolution — is captured here.
    """

    id: str  # Linear internal uuid
    identifier: str  # "AFX-56" (used as the branch slug + PR link)
    title: str
    description: str  # Markdown body as filed; may be empty
    url: str
    priority: int  # 0 (none) → 4 (urgent)
    labels: list[
        str
    ]  # label NAMES (not ids) — e.g. ["agent-filed", "Bug", "Paper runner"]
    created_at: str  # ISO timestamp, for FIFO tie-breaking
    pr_urls: list[str] = field(default_factory=list)  # linked attachment URLs
    comments: list[IssueComment] = field(default_factory=list)  # oldest first

    @property
    def is_money_path(self) -> bool:
        """Money-path PRs still auto-merge into `feat/agent-fleet`;
        Wilson reviews them on the promote PR to `main`. The dispatch
        prompt calls the risk out to the session."""
        return "Money-path" in self.labels

    @property
    def is_feature(self) -> bool:
        """Feature-type tickets may need a design decision — the
        prompt tells the session to ask on the ticket with
        `afx.py block` when it can't resolve ambiguity on its own."""
        return "Feature" in self.labels


# ─────────────────────────────────────────────────────────────────────
# Config helpers
# ─────────────────────────────────────────────────────────────────────


def _linear_enabled() -> tuple[bool, str]:
    """Shared gate — returns (ok, reason). The PE scan loop checks
    this before every Linear API call so a missing key doesn't
    spam logs."""
    if not settings.AGENT_LINEAR_ENABLED:
        return False, "AGENT_LINEAR_ENABLED is False"
    if not settings.LINEAR_AGENT_CLIENT_ID or not settings.LINEAR_AGENT_CLIENT_SECRET:
        return False, "LINEAR_AGENT_CLIENT_ID / LINEAR_AGENT_CLIENT_SECRET not set"
    return True, ""


def _refresh_pe_token() -> str | None:
    token, _ = linear_agent_api.get_app_token(force_refresh=True)
    return token


def _pe_client() -> requests.Session | None:
    """GraphQL session authenticated as the "AgentFX Platform Engineer"
    app. Returns None (and logs the reason) when no token can be had;
    callers then take their normal Linear-failure path. Only the PE
    credentials are ever used here."""
    token, err = linear_agent_api.get_app_token()
    if token is None:
        logger.warning(
            "linear_pe_queue: could not get AgentFX Platform Engineer token (%s)", err
        )
        return None
    return _build_client(token, refresh=_refresh_pe_token)


# ─────────────────────────────────────────────────────────────────────
# Public API — called by platform_engineer.scan_and_dispatch
# ─────────────────────────────────────────────────────────────────────


def list_ready_dispatch_candidates(limit: int) -> list[ReadyIssue]:
    """Return Ready-state AFX issues that PE should consider for
    dispatch, sorted by priority desc then createdAt asc.

    Filters:
      - team.key == AGENT_LINEAR_TEAM_KEY
      - state.id == PE_LINEAR_READY_STATE_ID
      - label `agent-filed` present (so manually-filed work is
        left alone unless Wilson adds the label himself)
      - label `needs-wilson` absent (any issue blocked on Wilson
        stays off the PE queue until he removes the label)

    Assignee is not a filter (AFX-142): Wilson stays the accountable
    assignee on Ready work, and the shared claim in
    `transition_to_in_progress` is what keeps a second taker off it.

    Never raises; on Linear failure returns [].
    """
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: list skipped — %s", reason)
        return []

    client = _pe_client()
    if client is None:
        return []
    # 2026-11-08 — needs-wilson exclusion moved from the GraphQL filter
    # to a Python post-filter. Linear's `labels: { id: { nin: [...] } }`
    # on a nested collection matches issues where AT LEAST ONE label
    # isn't in the exclude list, not issues where NO label is — since
    # every issue has multiple labels, that filter was effectively a
    # no-op, and already-flagged tickets (AFX-50/52/73) kept coming
    # back every 15 min, triggering the retry gate's comment storm.
    # Filtering in Python is semantically obvious and not dependent on
    # Linear's nested-collection filter edge cases.
    needs_wilson_label_id = settings.PE_LINEAR_NEEDS_WILSON_LABEL_ID
    try:
        query = """
        query ListPEReady(
          $teamKey: String!,
          $stateId: ID!,
          $agentFiledLabelId: ID!,
          $limit: Int!
        ) {
          issues(
            first: $limit,
            orderBy: updatedAt,
            filter: {
              team: { key: { eq: $teamKey } },
              state: { id: { eq: $stateId } },
              labels: { id: { eq: $agentFiledLabelId } }
            }
          ) {
            nodes {
              id
              identifier
              title
              description
              url
              priority
              createdAt
              labels(first: 50) {
                nodes { id name }
              }
              attachments(first: 25) {
                nodes { url }
              }
              comments(last: 20) {
                nodes { body createdAt user { name } }
              }
            }
          }
        }
        """
        data = _gql(
            client,
            query,
            {
                "teamKey": settings.AGENT_LINEAR_TEAM_KEY,
                "stateId": settings.PE_LINEAR_READY_STATE_ID,
                "agentFiledLabelId": settings.PE_LINEAR_AGENT_FILED_LABEL_ID,
                "limit": max(
                    1, min(50, limit * 2)
                ),  # over-fetch; we sort+trim client-side
            },
        )
        nodes = ((data.get("issues") or {}).get("nodes")) or []
    except Exception:
        logger.exception("linear_pe_queue: list_ready failed")
        return []

    # Python-side needs-wilson exclusion — see note above.
    def _label_ids(node: dict) -> set[str]:
        return {
            lbl.get("id")
            for lbl in (node.get("labels") or {}).get("nodes") or []
            if lbl.get("id")
        }

    filtered_nodes = [n for n in nodes if needs_wilson_label_id not in _label_ids(n)]
    excluded_count = len(nodes) - len(filtered_nodes)
    if excluded_count:
        logger.info(
            "linear_pe_queue: %d Ready candidate(s) excluded by needs-wilson "
            "label (post-filter).",
            excluded_count,
        )

    issues = [
        ReadyIssue(
            id=n["id"],
            identifier=n["identifier"],
            title=n["title"] or "",
            description=n["description"] or "",
            url=n["url"],
            priority=n.get("priority") or 0,
            labels=[lbl["name"] for lbl in (n.get("labels") or {}).get("nodes") or []],
            created_at=n["createdAt"],
            pr_urls=[
                a["url"]
                for a in (n.get("attachments") or {}).get("nodes") or []
                if a.get("url")
            ],
            comments=_parse_comments(n.get("comments")),
        )
        for n in filtered_nodes
    ]

    # Priority: 0 = No priority, 1 = Urgent, 2 = High, 3 = Medium, 4 = Low.
    # Sort so urgent (1) comes first, then high (2), ...; 0 is treated
    # as the lowest priority (end of list).
    def _sort_key(iss: ReadyIssue) -> tuple[int, str]:
        prio_rank = iss.priority if iss.priority > 0 else 99
        return (prio_rank, iss.created_at)

    issues.sort(key=_sort_key)
    return issues[:limit]


_GITHUB_PR_URL_RE = re.compile(r"https://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")


_DELIVERY_REPO = "widarecu/agentfx"
_DELIVERY_BASES = {"feat/agent-fleet", "main"}


def find_merged_pr(identifier: str, pr_urls: list[str]) -> str | None:
    """The first linked PR that delivered this ticket and has merged, else None.

    A Ready ticket with a merged PR was shipped and put back (e.g. by an
    old PE reclaim); dispatching it would redo finished work (AFX-134).
    Only a PR in the delivery repo, into a delivery branch, whose title or
    branch names the ticket counts: a merged PR attached for context
    doesn't (AFX-135). Raises on a GitHub API failure so the caller skips
    rather than guesses.
    """
    token = _fleet_github_token()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    names_ticket = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(identifier)}(?![0-9])", re.IGNORECASE
    )
    for url in pr_urls:
        m = _GITHUB_PR_URL_RE.match(url or "")
        if not m:
            continue
        owner, repo, number = m.groups()
        if f"{owner}/{repo}".lower() != _DELIVERY_REPO:
            continue
        resp = requests.get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
            headers=headers,
            timeout=10,
        )
        resp.raise_for_status()
        pr = resp.json()
        if not pr.get("merged_at"):
            continue
        if (pr.get("base") or {}).get("ref") not in _DELIVERY_BASES:
            continue
        head_ref = (pr.get("head") or {}).get("ref") or ""
        if names_ticket.search(pr.get("title") or "") or names_ticket.search(head_ref):
            return url
    return None


def _pe_token_for_delivery(force_refresh: bool) -> str:
    """Token source for the delivery client: the one `get_app_token` hands
    out. The client must not mint its own: Linear cancels the PE
    application's earlier tokens when it sees a different scope set
    (AFX-184). The error carries the reason only, never a token."""
    token, reason = linear_agent_api.get_app_token(force_refresh=force_refresh)
    if token is None:
        raise linear_delivery.LinearError(
            f"could not get AgentFX Platform Engineer token ({reason})"
        )
    return token


def _delivery_client() -> linear_delivery.LinearClient:
    return linear_delivery.LinearClient(token_provider=_pe_token_for_delivery)


FLEET_TAKER = "AgentFX fleet PE"


class ClaimOutcome(NamedTuple):
    """Result of a fleet claim. `refused` is True when the claim ran and
    was turned down (another taker has it, not Ready); False with
    `ok=False` means it could not be attempted (Linear off, no GitHub
    credential, an error)."""

    ok: bool
    reason: str = ""
    refused: bool = False


def claim_for_dispatch(issue_id: str, *, link: str = "") -> ClaimOutcome:
    """Claim a Ready issue through the shared `linear_delivery.start`
    (AFX-142), serialized with every other taker by the GitHub claim
    tags, and say why when it doesn't. Never raises."""
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: transition_to_in_progress skipped — %s", reason)
        return ClaimOutcome(False, reason)
    try:
        result = linear_delivery.start(
            _delivery_client(),
            issue_id,
            claims=_claim_store(),
            taker=Taker(FLEET_TAKER, link),
        )
    except Exception as exc:
        logger.exception(
            "linear_pe_queue: transition_to_in_progress failed for %s", issue_id
        )
        return ClaimOutcome(False, f"{type(exc).__name__}: {exc}"[:300])
    if not result.ok:
        logger.info("linear_pe_queue: not claiming %s — %s", issue_id, result.reason)
        return ClaimOutcome(False, result.reason, refused=True)
    return ClaimOutcome(True)


def transition_to_in_progress(issue_id: str, *, link: str = "") -> bool:
    """Claim a Ready issue (see `claim_for_dispatch`). Returns True only
    when the fleet won the claim; the worker it then launches is told not
    to claim again. Any refusal (another taker won, not Ready) returns
    False so no duplicate workspace starts.

    Never raises; on failure returns False and the caller skips
    this issue (next scan tick retries).
    """
    return claim_for_dispatch(issue_id, link=link).ok


def _fleet_github_token() -> str:
    """Token for the fleet's own GitHub calls: the `agentfx-pe` App's when
    it is set up (AFX-180), else `GITHUB_TOKEN`. Raises when the App is
    half set up or its token cannot be minted, so callers fail closed and
    never fall back to the personal token."""
    from agentfx.agents.fleet import github_app

    owner, _, repo = _DELIVERY_REPO.partition("/")
    token, reason = github_app.fleet_token(
        owner=owner,
        repo=repo,
        fallback=(getattr(settings, "GITHUB_TOKEN", "") or "").strip(),
    )
    if token is None:
        raise ClaimStoreError(reason)
    return token


def _claim_store() -> GitHubClaims:
    """The claim store, signed in as the fleet (see `_fleet_github_token`)."""
    return GitHubClaims(_fleet_github_token(), repo=_DELIVERY_REPO)


def rollback_to_ready(issue_id: str, *, reason_summary: str) -> bool:
    """Undo the PE's own In Progress claim after a dispatch that never
    started a workspace (adapter refused, or sessions.create failed),
    so the next scan tick retries.

    Goes through `linear_delivery.release_own_claim`: if the issue is
    no longer In Progress or the claim was made by another actor, the
    issue is left untouched. Posts a comment only when it rolled back.

    Never raises; failure is logged (the DB row carries the full
    error anyway).
    """
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: rollback_to_ready skipped — %s", reason)
        return False
    try:
        client = _delivery_client()
        result = linear_delivery.release_own_claim(
            client, issue_id, workspace_started=False
        )
        if not result.ok:
            logger.warning(
                "linear_pe_queue: not rolling back %s — %s", issue_id, result.reason
            )
            return False
        client.comment(
            issue_id,
            "**PE dispatch failed — rolled back to Ready for retry.**\n\n"
            f"Reason: `{reason_summary[:400]}`",
        )
        return True
    except Exception:
        logger.exception("linear_pe_queue: rollback_to_ready failed for %s", issue_id)
        return False


_FILE_FOR_ATTENTION_MARKER = "<!-- pe:file_for_attention -->"


def file_for_attention(
    issue_id: str,
    *,
    signatures: list[str],
) -> bool:
    """Mark an issue as `needs-wilson` + post the two matching
    failure signatures. Called when the retry gate decides a
    proposal has failed twice with the same signature.

    The issue is LEFT in whatever state it is (usually In Progress,
    since this is called before rollback — see `scan_and_dispatch`).
    Wilson picks it up, decides whether the proposal is salvageable,
    and either removes `needs-wilson` to retry or moves it elsewhere.

    **Comment is idempotent** (2026-11-08 fix): tags every post with a
    hidden HTML-comment marker and skips the post if any existing
    comment on the issue carries that marker. Belt-and-braces guard
    for the case where the needs-wilson label-filter fails to exclude
    an already-flagged ticket (which caused the 2026-11-06–08 comment
    storm on AFX-50/52/73). The label-add path stays unconditional —
    `_add_label` is idempotent on its own and is also the contract
    that Wilson's "remove the label to retry" workflow depends on.
    """
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: file_for_attention skipped — %s", reason)
        return False

    client = _pe_client()
    if client is None:
        return False

    if _has_file_for_attention_marker(client, issue_id=issue_id):
        logger.info(
            "linear_pe_queue: file_for_attention comment already present on "
            "%s — skipping comment, ensuring label.",
            issue_id,
        )
    else:
        body = (
            _FILE_FOR_ATTENTION_MARKER
            + "\n**PE dispatch keeps failing with the same error — "
            "needs your eyes.**\n\n"
            "The last two workspace attempts failed with matching "
            "signatures. The proposal probably has a problem the session "
            "can't resolve on its own (SDK schema, missing config, wrong "
            "permissions). I've stopped auto-retrying. Remove the "
            "`needs-wilson` label to resume, or move the issue to decide "
            "its fate.\n\n"
            + "\n".join(
                f"- Attempt {i + 1}: `{sig[:400]}`" for i, sig in enumerate(signatures)
            )
        )
        _comment(client, issue_id=issue_id, body=body)

    return _add_label(
        client,
        issue_id=issue_id,
        label_id=settings.PE_LINEAR_NEEDS_WILSON_LABEL_ID,
    )


def _has_file_for_attention_marker(client: requests.Session, *, issue_id: str) -> bool:
    """Return True if the issue already carries a file_for_attention
    comment (identified by the marker). On Linear read failure returns
    False so we don't silently suppress the first legit post.

    Fetches up to 50 comments — a single issue hit by a long storm
    may exceed this, but any one marker proves prior filing.
    """
    query = """
    query ReadIssueComments($id: String!) {
      issue(id: $id) {
        id
        comments(first: 50) {
          nodes { id body }
        }
      }
    }
    """
    try:
        data = _gql(client, query, {"id": issue_id})
    except Exception:
        logger.exception("linear_pe_queue: comment-marker read failed for %s", issue_id)
        return False
    issue = data.get("issue") or {}
    nodes = ((issue.get("comments") or {}).get("nodes")) or []
    return any(_FILE_FOR_ATTENTION_MARKER in (n.get("body") or "") for n in nodes)


def flag_needs_design(issue_id_or_identifier: str, *, pr_url: str) -> bool:
    """When a session opens a `[NEEDS DESIGN]` PR instead of a
    normal one, surface the handoff on the Linear issue: comment
    with the PR URL + add `needs-wilson` label.

    Called from the workspace poll loop when it detects the title
    prefix. Accepts either a Linear uuid or the human identifier
    (e.g. "AFX-56") — the latter is what the AgentWorkspaceRun
    row carries, so we resolve to uuid first.
    """
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: flag_needs_design skipped — %s", reason)
        return False

    client = _pe_client()
    if client is None:
        return False
    issue_uuid = _resolve_issue_uuid(client, issue_id_or_identifier)
    if issue_uuid is None:
        logger.warning(
            "linear_pe_queue: flag_needs_design — can't resolve %s to a Linear uuid",
            issue_id_or_identifier,
        )
        return False

    body = (
        "**PE session wants design input before writing code.**\n\n"
        f"See the questions in the PR body: {pr_url}\n\n"
        "The PR has no code change yet — the session opened it to surface the "
        "ambiguity rather than guess. Answer in the PR, then either remove "
        "`needs-wilson` so PE picks it up again, or close the PR and the "
        "issue goes back to Ready."
    )
    _comment(client, issue_id=issue_uuid, body=body)
    return _add_label(
        client,
        issue_id=issue_uuid,
        label_id=settings.PE_LINEAR_NEEDS_WILSON_LABEL_ID,
    )


def _resolve_issue_uuid(client: requests.Session, id_or_identifier: str) -> str | None:
    """Linear's `issueUpdate` and `commentCreate` need the uuid, not
    the identifier. If the caller passed a uuid already (contains
    no "-" segment that looks like a team key + number), return it.
    Otherwise look it up by identifier via `issueVcsBranchSearch`.
    """
    if "-" not in id_or_identifier or not any(
        c.isalpha() for c in id_or_identifier.split("-")[0]
    ):
        # Already looks like a uuid.
        return id_or_identifier
    query = """
    query ResolveIssue($identifier: String!) {
      issueVcsBranchSearch(branchName: $identifier) { id identifier }
    }
    """
    try:
        data = _gql(client, query, {"identifier": id_or_identifier})
        issue = data.get("issueVcsBranchSearch") or {}
        return issue.get("id") or None
    except Exception:
        logger.exception(
            "linear_pe_queue: identifier resolve failed for %s", id_or_identifier
        )
        return None


# ─────────────────────────────────────────────────────────────────────
# Retry gate
# ─────────────────────────────────────────────────────────────────────


def failure_signature(summary: str | None) -> str:
    """Reduce a dispatch failure summary to a stable signature.

    Strips Anthropic/Linear-shaped ids (`req_...`, `sess_...`,
    `run_...`, etc.), any remaining long alphanumeric blobs
    (session ids, SHA hashes), 4+ digit numbers (timestamps, retry
    counts), and lowercases. Compare two signatures for equality to
    decide whether a second attempt is hitting the same wall as
    the first.
    """
    if not summary:
        return ""
    stuck = stuck_session_signature(summary)
    if stuck:
        return stuck
    s = summary[:200].lower()
    # Strip Anthropic/Linear id tokens: req_01abc..., sess_xyz..., etc.
    s = re.sub(
        r"\b(?:req|sess|run|msg|agent|env|vlt|cmp|wflow|evt)_[0-9a-z]+",
        "",
        s,
    )
    # Strip any remaining long alphanumeric blobs (16+ chars) —
    # catches session ids and hashes that don't carry an Anthropic
    # prefix (e.g. GitHub commit SHAs, UUIDs with dashes removed).
    s = re.sub(r"\b[0-9a-z]{16,}\b", "", s)
    # Strip long numbers (timestamps, retry counts).
    s = re.sub(r"\b\d{4,}\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# Tags the PE workspace writes into a row summary when a session is
# reclaimed rather than terminating on its own (AFX-72). Matched
# anywhere in the summary: the tag is appended after whatever the
# row already carried, so a `summary[:200]` prefix would miss it.
_STUCK_SESSION_SIGNATURES = (
    ("[publish-failed]", "stuck-session: publish failed after fallbacks"),
    ("[cost-cap] exceeded", "stuck-session: cost-cap exceeded n tokens"),
    ("[devin-poll] auth refused", "stuck-session: devin poll auth refused"),
    ("exceeded 4h ttl", "stuck-session: exceeded 4h ttl"),
)


def stuck_session_signature(summary: str | None) -> str:
    """Canonical signature for a stuck-session failure (sweeper TTL,
    per-session cost cap, or publish failed after all fallbacks), or
    "" when the summary isn't one. Token counts and event tails are
    dropped so two consecutive stuck sessions compare equal."""
    # A run closed from its session's own events (AFX-182) is not a stuck
    # session, even if its final message quotes one of the tags below.
    if (summary or "").startswith("[session-outcome]"):
        return ""
    lower = (summary or "").lower()
    for tag, signature in _STUCK_SESSION_SIGNATURES:
        if tag in lower:
            return signature
    return ""


def handle_stuck_session_failure(
    issue_identifier: str,
    *,
    comment_body: str,
    escalate: bool,
    post_comment: bool = True,
) -> bool:
    """Linear hygiene for a reclaimed PE session (AFX-72).

    The session had started, so the claim is never rolled back to
    Ready (AFX-118): the issue stays In Progress, gets `needs-wilson`
    and (when `post_comment=True`) `comment_body`. When the caller
    already reported the outcome via the Linear agent session
    (AFX-183), it passes `post_comment=False` so no duplicate comment
    is posted. `escalate` (second consecutive stuck failure) only
    changes the comment the caller renders.

    Accepts the identifier ("AFX-40") the workspace row carries.
    Never raises; returns True when the state/label change succeeded.
    """
    ok, reason = _linear_enabled()
    if not ok:
        logger.info(
            "linear_pe_queue: handle_stuck_session_failure skipped — %s", reason
        )
        return False

    try:
        client = _pe_client()
        if client is None:
            return False
        issue_uuid = _resolve_issue_uuid(client, issue_identifier)
        if issue_uuid is None:
            logger.warning(
                "linear_pe_queue: handle_stuck_session_failure — can't resolve "
                "%s to a Linear uuid",
                issue_identifier,
            )
            return False
        state = _issue_state(client, issue_uuid)
        if state and (
            state.get("type") in ("completed", "canceled")
            or state.get("name") in _DELIVERED_STATES
        ):
            logger.info(
                "linear_pe_queue: %s is %s; reclaim leaves the ticket alone",
                issue_identifier,
                state.get("name"),
            )
            return False
        changed = _add_label(
            client,
            issue_id=issue_uuid,
            label_id=settings.PE_LINEAR_NEEDS_WILSON_LABEL_ID,
        )
        if post_comment and comment_body:
            _comment(client, issue_id=issue_uuid, body=comment_body)
        return changed
    except Exception:
        logger.exception(
            "linear_pe_queue: handle_stuck_session_failure failed for %s",
            issue_identifier,
        )
        return False


def add_needs_wilson_label(
    issue_identifier: str,
    *,
    comment_body: str | None = None,
) -> bool:
    """Add `needs-wilson` (and an optional fallback comment) to an open
    ticket, including one already `In Review` (e.g. PR CI exhausted all
    fix attempts, AFX-183). Skips completed/canceled issues. Never raises."""
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: add_needs_wilson_label skipped — %s", reason)
        return False
    try:
        client = _pe_client()
        if client is None:
            return False
        issue_uuid = _resolve_issue_uuid(client, issue_identifier)
        if issue_uuid is None:
            return False
        state = _issue_state(client, issue_uuid)
        if state and state.get("type") in ("completed", "canceled"):
            return False
        changed = _add_label(
            client,
            issue_id=issue_uuid,
            label_id=settings.PE_LINEAR_NEEDS_WILSON_LABEL_ID,
        )
        if comment_body:
            _comment(client, issue_id=issue_uuid, body=comment_body)
        return changed
    except Exception:
        logger.exception(
            "linear_pe_queue: add_needs_wilson_label failed for %s",
            issue_identifier,
        )
        return False


# The PR exists, so a reclaimed session has delivered (AFX-134).
_DELIVERED_STATES = {"In Review", "Done"}


def _issue_state(client: requests.Session, issue_id: str) -> dict | None:
    """The issue's state {name, type}, or None when the read fails."""
    try:
        data = _gql(
            client,
            "query IssueState($id: String!) { issue(id: $id) { state { name type } } }",
            {"id": issue_id},
        )
        return (data.get("issue") or {}).get("state") or None
    except Exception:
        logger.exception("linear_pe_queue: state read failed for %s", issue_id)
        return None


def should_file_for_attention(prior_failed_summaries: list[str]) -> bool:
    """Given the last-first list of a Linear issue's WORKSPACE_FAILED
    summaries, decide whether the retry gate should stop and file for
    attention instead of dispatching again.

    Rule (from Wilson, 2026-11-01):
      "Try twice; if it fails with the same issue, file for attention."

    < 2 prior failures → retry.
    ≥ 2 prior failures AND the latest two share a signature → attention.
    Otherwise → retry (a NEW failure signature is treated as a new
    problem and gets its own 2 attempts).
    """
    if len(prior_failed_summaries) < 2:
        return False
    sig_a = failure_signature(prior_failed_summaries[0])
    sig_b = failure_signature(prior_failed_summaries[1])
    return bool(sig_a) and sig_a == sig_b


# ─────────────────────────────────────────────────────────────────────
# Internal GraphQL plumbing
# ─────────────────────────────────────────────────────────────────────


def post_ticket_comment(issue_identifier: str, body: str) -> bool:
    """Post feedback as the PE app without changing the issue state or labels."""
    client = _pe_client()
    if client is None:
        return False
    issue_id = _resolve_issue_uuid(client, issue_identifier)
    return bool(issue_id and _comment(client, issue_id=issue_id, body=body))


def block_ticket(issue_identifier: str, question: str) -> bool:
    """Park an active ticket on Wilson (Blocked + needs-wilson + comment once). Never raises."""
    ok, reason = _linear_enabled()
    if not ok:
        logger.info("linear_pe_queue: block_ticket skipped — %s", reason)
        return False
    try:
        result = linear_delivery.block(_delivery_client(), issue_identifier, question)
    except Exception:
        logger.exception(
            "linear_pe_queue: block_ticket failed for %s", issue_identifier
        )
        return False
    if not result.ok:
        logger.warning(
            "linear_pe_queue: block_ticket refused for %s — %s",
            issue_identifier,
            result.reason,
        )
    return result.ok


def get_ticket_summary(issue_identifier: str) -> dict[str, Any] | None:
    """Best-effort read of a ticket's title, state, labels, and truncated description."""
    ok, _ = _linear_enabled()
    if not ok:
        return None
    client = _pe_client()
    if client is None:
        return None
    query = """
    query GetIssueSummary($id: String!) {
      issue(id: $id) {
        identifier
        title
        description
        state { name }
        labels(first: 50) { nodes { name } }
      }
    }
    """
    try:
        data = _gql(client, query, {"id": issue_identifier})
    except Exception:
        logger.warning(
            "linear_pe_queue: get_ticket_summary failed for %s", issue_identifier
        )
        return None
    issue = data.get("issue")
    if not isinstance(issue, dict):
        return None
    return {
        "id": issue.get("identifier") or issue_identifier,
        "title": (issue.get("title") or "").strip()[:300],
        "state": ((issue.get("state") or {}).get("name") or "").strip(),
        "labels": [
            n["name"]
            for n in (issue.get("labels") or {}).get("nodes") or []
            if isinstance(n, dict) and n.get("name")
        ],
        "description": (issue.get("description") or "").strip()[:MAX_COMMENT_CHARS],
    }


def _comment(client: requests.Session, *, issue_id: str, body: str) -> bool:
    mutation = """
    mutation CommentOnIssue($issueId: String!, $body: String!) {
      commentCreate(input: { issueId: $issueId, body: $body }) {
        success
      }
    }
    """
    try:
        data = _gql(client, mutation, {"issueId": issue_id, "body": body})
        return bool((data.get("commentCreate") or {}).get("success"))
    except Exception:
        logger.exception("linear_pe_queue: _comment failed for %s", issue_id)
        return False


def _add_label(client: requests.Session, *, issue_id: str, label_id: str) -> bool:
    """Append a single label to the issue's existing label set.

    Linear's `issueUpdate(labelIds: ...)` REPLACES the set, so we
    read the current labels first and merge. If the read fails,
    log + return False — a missing label is better than silently
    stripping all other labels.
    """
    read_q = """
    query ReadLabels($id: String!) {
      issue(id: $id) {
        id
        labels(first: 50) { nodes { id } }
      }
    }
    """
    try:
        data = _gql(client, read_q, {"id": issue_id})
        issue = data.get("issue") or {}
        existing_ids = [n["id"] for n in (issue.get("labels") or {}).get("nodes") or []]
        if label_id in existing_ids:
            return True  # already applied — idempotent
        new_ids = existing_ids + [label_id]
    except Exception:
        logger.exception("linear_pe_queue: _add_label read failed for %s", issue_id)
        return False

    mutation = """
    mutation AddLabel($id: String!, $labelIds: [String!]!) {
      issueUpdate(id: $id, input: { labelIds: $labelIds }) {
        success
      }
    }
    """
    try:
        data = _gql(client, mutation, {"id": issue_id, "labelIds": new_ids})
        return bool((data.get("issueUpdate") or {}).get("success"))
    except Exception:
        logger.exception("linear_pe_queue: _add_label update failed for %s", issue_id)
        return False


__all__ = [
    "ReadyIssue",
    "failure_signature",
    "file_for_attention",
    "flag_needs_design",
    "handle_stuck_session_failure",
    "list_ready_dispatch_candidates",
    "find_merged_pr",
    "rollback_to_ready",
    "should_file_for_attention",
    "stuck_session_signature",
    "transition_to_in_progress",
]

# Reserved for the dispatch logic: unused import suppressor so
# `requests` keeps a static reference even without a type annotation
# path through it in some code analyzers.
_: Any = requests
