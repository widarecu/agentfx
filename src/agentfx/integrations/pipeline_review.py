"""Shared protocol for reviewer notices read by the independent merge gate.

Every PR into `main` gets an independent review (AFX-243). When the
reviewer cannot settle a commit it says so in a PR comment on that commit,
and `pr-policy` shows the reason and waits for Wilson. The legacy texts
are the pipeline-only reviewer's notices, still on PRs opened before it.
"""

GIVE_UP_NOTICE_PREFIX = "Independent review gave up on "
LEGACY_GIVE_UP_NOTICE_PREFIX = "Pipeline review gave up on "
ESCALATION_PREFIX = "Independent review stopped after "
LEGACY_ESCALATION_PREFIX = "Pipeline review stopped after "
PAUSE_PREFIX = "Automated review is paused: "
LEGACY_PAUSE_PREFIX = "Automated pipeline review is paused: "

DIFF_NOTICE = (
    "Too large for automated review. Split the PR or ask Wilson to approve this commit."
)
LEGACY_DIFF_NOTICE = "Too large for automated pipeline review. Split the PR or ask Wilson to approve this commit."
PROMPT_NOTICE = (
    "The full prompt (diff, instructions and review history) exceeds the automated review size limit. "
    "Shorten the PR description if possible, split the PR, or ask Wilson to approve this commit."
)
UNREADABLE_DIFF_NOTICE = (
    "PR includes a changed file without a readable diff (binary, mode change, or symlink). "
    "Split the PR or ask Wilson to approve this commit."
)
COST_NOTICE = "Estimated review cost exceeds the daily budget. Split the PR or ask Wilson to approve this commit."
TICKET_NOTICE = (
    PAUSE_PREFIX
    + "it cannot read this PR's Linear ticket (Linear is unavailable or the "
    "reviewer's Linear access is not configured), so it cannot check the ticket's "
    "Done-when list yet. It retries on every sweep; Wilson can approve this commit meanwhile."
)
COVERAGE_NOTICE = (
    "Automated review did not confirm coverage of every changed file. "
    "Ask Wilson to review this commit."
)

_CANNOT_REVIEW = {
    DIFF_NOTICE: "too large",
    LEGACY_DIFF_NOTICE: "too large",
    PROMPT_NOTICE: "prompt too large",
    UNREADABLE_DIFF_NOTICE: "unreadable diff",
    COST_NOTICE: "over the daily budget",
    COVERAGE_NOTICE: "coverage not confirmed",
}


def cannot_review_reason(body: str) -> str | None:
    """Short reason a reviewer notice on a commit says it can't review it."""
    body = body or ""
    if body in _CANNOT_REVIEW:
        return _CANNOT_REVIEW[body]
    if body.startswith((GIVE_UP_NOTICE_PREFIX, LEGACY_GIVE_UP_NOTICE_PREFIX)):
        return "out of attempts"
    return None


def is_pause_notice(body: str) -> bool:
    return (body or "").startswith((PAUSE_PREFIX, LEGACY_PAUSE_PREFIX))


def is_escalation_notice(body: str) -> bool:
    """The reviewer stopped reviewing the PR after repeated rejections."""
    return (body or "").startswith((ESCALATION_PREFIX, LEGACY_ESCALATION_PREFIX))
