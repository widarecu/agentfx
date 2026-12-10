#!/usr/bin/env python3
"""`pr-policy` check for PRs into `main` (AFX-120).

A PR passes when:
  1. its title and head branch name exactly one distinct AFX ticket,
  2. that Linear ticket is In Progress or In Review,
  3. it has no merge conflict with `main` (AFX-162),
  4. if the ticket carries the Money-path label, Wilson's latest review
     is an approval of the PR's current head commit, and
  5. if it touches migrations, its branch includes the current main, and
  6. the independent reviewer App or Wilson has approved the current head
     commit (every PR, AFX-243). The reviewer's approval does not replace
     Wilson's on a Money-path PR; when the reviewer can't review a commit
     (too large, out of attempts, paused on its budget, or stopped after
     repeated rejections) the status says why and waits for Wilson.

Anything missing, ambiguous, unknown or unreachable fails closed, and so
does a head commit shared by more than one open PR (one commit status
can't hold two decisions). The result is written as the `pr-policy`
commit status on the PR head, so a re-run from a review event (which
runs in `main`'s context, not the PR's) updates the same check.

Auto-merge (AFX-130) is only turned on from a fresh pass once `CI
required` has passed on that exact head, pinned to it, so GitHub merges
within seconds of the check, not on a pass from before a Linear move or
a later push. Any other auto-merge request on the PR is turned off. Only trusted code from `main` runs this script;
PR titles and branch names are read through the API, never executed.

GitHub starts no review workflow on a PR that conflicts with `main`, so
an approval there never reaches the review relay. `--sweep` (on every
push to `main` and every few minutes) re-checks each open PR into `main`
whose status no longer matches its conflict state, or that got a review
after its last conflict status (AFX-162).

    python scripts/pr_policy.py --repo widarecu/agentfx --pr 123
    python scripts/pr_policy.py --repo widarecu/agentfx --head-sha <sha>
    python scripts/pr_policy.py --repo widarecu/agentfx --sweep

Exit codes: 0 pass (or nothing to check), 1 policy failed, 2 API error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentfx.integrations import delivery_reconcile as dr  # noqa: E402
from agentfx.integrations import linear_delivery as ld  # noqa: E402
from agentfx.integrations import pipeline_paths  # noqa: E402
from agentfx.integrations import pipeline_review  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ERROR = 2

CONTEXT = dr.PR_POLICY_CONTEXT
CI_CHECK = "CI required"
TARGET_BRANCH = "main"
ALLOWED_STATES = (ld.IN_PROGRESS, ld.IN_REVIEW)
MONEY_PATH_LABEL = "Money-path"
# Only agent PRs that finished their work auto-merge; old `[NEEDS DESIGN]` /
# `[NEEDS WILSON]` handoff PRs and human PRs merge by hand.
AUTO_MERGE_LABEL = "agent-authored"
DEFAULT_REVIEWER = "agentfx-reviewer[bot]"
DEFAULT_APPROVER = "widarecu"
REVIEW_PENDING_PHRASE = "independent review pending"
REVIEW_CHANGES_PHRASE = "independent review requested changes"
REVIEW_GAVE_UP_PHRASE = "independent reviewer gave up"
REVIEW_PAUSED_PHRASE = "independent review paused"
REVIEW_PHRASES = (
    REVIEW_PENDING_PHRASE,
    REVIEW_CHANGES_PHRASE,
    REVIEW_GAVE_UP_PHRASE,
    REVIEW_PAUSED_PHRASE,
)
MONEY_PATH_WAIT_PHRASE = "is Money-path: needs"
MIGRATIONS_CURRENT_PHRASE = "migration branch includes main"
GITHUB_API = "https://api.github.com"
CODEOWNERS_PATH = Path(__file__).resolve().parents[1] / ".github" / "CODEOWNERS"
CODEOWNERS_ENTRY = "/.github/CODEOWNERS"
# GitHub works out `mergeable` in the background after a push to the PR
# or to `main`; until then it reads null with mergeable_state "unknown".
MERGEABLE_RETRY_SECONDS = (2, 4, 8)

_TICKET = re.compile(r"(?<![A-Za-z0-9])AFX-(\d+)(?![0-9])", re.IGNORECASE)
_REVIEW_VERDICTS = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")

Opener = Callable[..., Any]


class GitHubError(RuntimeError):
    pass


@dataclass
class Decision:
    ok: bool
    reason: str
    ticket: str | None = None
    money_path: bool = False


def ticket_ids(*texts: str | None) -> list[str]:
    """Distinct AFX IDs across the texts, normalised (afx-07 -> AFX-7)."""
    found = {f"AFX-{int(n)}" for text in texts for n in _TICKET.findall(text or "")}
    return sorted(found, key=lambda ident: int(ident.split("-")[1]))


def codeowners_approver(path: Path = CODEOWNERS_PATH) -> str | None:
    """The single owner CODEOWNERS lists for itself, without the `@`.

    None when the file is missing or unreadable, or the entry is absent or
    names no owner, a team, or more than one owner."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    owners: list[str] = []
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if parts and parts[0] == CODEOWNERS_ENTRY:
            owners = parts[1:]  # the last matching line wins, as on GitHub
    if len(owners) != 1:
        return None
    owner = owners[0].removeprefix("@")
    if not owner or "/" in owner or "@" in owner or owners[0] == owner:
        return None
    return owner


def resolve_approver(override: str | None, path: Path = CODEOWNERS_PATH) -> str:
    """Flag or env override, else the CODEOWNERS owner, else the default."""
    return (override or "").strip() or codeowners_approver(path) or DEFAULT_APPROVER


def _latest_verdict(reviews: Iterable[dict], login: str, kind: str) -> dict | None:
    latest: dict | None = None
    for review in reviews:
        user = review.get("user") or {}
        if (
            user.get("type") == kind
            and (user.get("login") or "").lower() == login.lower()
            and review.get("state") in _REVIEW_VERDICTS
        ):
            latest = review
    return latest


def approved_by(reviews: Iterable[dict], approver: str, head_sha: str) -> bool:
    """True when the person's latest verdict approves this exact head commit."""
    latest = _latest_verdict(reviews, approver, "User")
    return bool(
        latest
        and latest.get("state") == "APPROVED"
        and latest.get("commit_id") == head_sha
    )


def review_state(
    pr: dict, reviews: list[dict], approver: str, reviewer: str
) -> tuple[bool, str]:
    """Whether the head commit has its independent review (reviewer App or
    Wilson), and a status phrase saying where the review stands."""
    head = pr["head"]["sha"]
    short = head[:7]
    author = ((pr.get("user") or {}).get("login") or "").lower()
    if author and author != approver.lower() and approved_by(reviews, approver, head):
        return True, f"@{approver} approved {short}"
    if author and author == reviewer.lower():
        return False, "reviewer is the PR author: review does not count"
    fallback = (
        "merge it by hand"
        if author == approver.lower()
        else f"@{approver} can approve this commit"
    )
    latest = _latest_verdict(reviews, reviewer, "Bot")
    at_head = bool(author and latest and latest.get("commit_id") == head)
    if at_head and latest["state"] == "APPROVED":  # type: ignore[index]
        return True, f"independent review approved {short}"
    notices = [
        review.get("body") or ""
        for review in reviews
        if review.get("state") == "COMMENTED"
        and (user := review.get("user") or {}).get("type") == "Bot"
        and (user.get("login") or "").lower() == reviewer.lower()
    ]
    if any(pipeline_review.is_escalation_notice(body) for body in notices):
        return False, (
            f"{REVIEW_GAVE_UP_PHRASE} on {short} (stopped after repeated "
            f"rejections): {fallback}"
        )
    if at_head and latest["state"] == "CHANGES_REQUESTED":  # type: ignore[index]
        return False, f"{REVIEW_CHANGES_PHRASE} on {short}"
    head_notices = [
        review.get("body") or ""
        for review in reviews
        if review.get("state") == "COMMENTED"
        and review.get("commit_id") == head
        and (user := review.get("user") or {}).get("type") == "Bot"
        and (user.get("login") or "").lower() == reviewer.lower()
    ]
    for body in reversed(head_notices):
        if why := pipeline_review.cannot_review_reason(body):
            return False, f"{REVIEW_GAVE_UP_PHRASE} on {short} ({why}): {fallback}"
        if pipeline_review.is_pause_notice(body):
            return False, f"{REVIEW_PAUSED_PHRASE} on {short}: {fallback}"
    return False, f"{REVIEW_PENDING_PHRASE} on {short}"


def evaluate(
    pr: dict,
    reviews: list[dict],
    linear: ld.LinearClient,
    approver: str,
    reviewer: str = DEFAULT_REVIEWER,
) -> Decision:
    """Policy decision for one PR. Linear API failures propagate."""
    ids = ticket_ids(pr.get("title"), (pr.get("head") or {}).get("ref"))
    if not ids:
        return Decision(False, "no AFX ticket ID in the PR title or branch")
    if len(ids) > 1:
        return Decision(False, f"more than one ticket ID: {', '.join(ids)}")
    ident = ids[0]
    try:
        issue = linear.issue(ident)
    except ld.NotFoundError:
        return Decision(False, f"{ident} not found in Linear", ident)
    if issue.state not in ALLOWED_STATES:
        return Decision(
            False,
            f"{ident} is {issue.state or 'in no state'}, "
            f"needs {' or '.join(ALLOWED_STATES)}",
            ident,
        )
    money = MONEY_PATH_LABEL in issue.labels
    if pr.get("mergeable") is False:
        then = f", then @{approver} approves the new commit" if money else ""
        return Decision(
            False,
            f"{ident} {dr.PR_CONFLICT_PHRASE}: the PR's author merges main in "
            f"and fixes them{then}",
            ident,
            money_path=money,
        )
    author = ((pr.get("user") or {}).get("login") or "").lower()
    if money and author == approver.lower():
        return Decision(
            False,
            f"{ident} is Money-path and @{approver} authored it: GitHub won't let "
            "an author approve their own PR, so merge it by hand",
            ident,
            money_path=True,
        )
    if money and not approved_by(reviews, approver, pr["head"]["sha"]):
        _, review = review_state(pr, reviews, approver, reviewer)
        # The Money-path sentence already says Wilson must approve; drop the
        # review's own fallback so the status fits GitHub's 140 characters.
        review = review.removesuffix(f": @{approver} can approve this commit")
        return Decision(
            False,
            f"{ident} {MONEY_PATH_WAIT_PHRASE} @{approver}'s approval of the latest "
            f"commit; {review}",
            ident,
            money_path=True,
        )
    return Decision(True, f"{ident} is {issue.state}", ident, money_path=money)


def evaluate_review(
    decision: Decision,
    pr: dict,
    reviews: list[dict],
    approver: str,
    reviewer: str,
) -> Decision:
    """Hold a PR that passed every other rule until its head commit has an
    independent review: the reviewer App's approval or Wilson's (AFX-243)."""
    if not decision.ok:
        return decision
    ok, reason = review_state(pr, reviews, approver, reviewer)
    # A pass names the approval, so the sweep can tell it from a pass
    # written before every PR needed one.
    return replace(
        decision, ok=ok, reason=f"{decision.reason}; {reason}" if ok else reason
    )


def touches_migrations(files: list[dict], changed_files: object) -> bool:
    """An incomplete file list cannot prove that the PR leaves migrations alone."""
    if pipeline_paths.files_may_be_truncated(changed_files, len(files)):
        return True
    for file in files:
        filename = file.get("filename")
        previous = file.get("previous_filename")
        if not isinstance(filename, str) or not filename:
            return True
        if previous is not None or file.get("status") == "renamed":
            if not isinstance(previous, str) or not previous:
                return True
            if previous.startswith("migrations/"):
                return True
        if filename.startswith("migrations/"):
            return True
    return False


@dataclass
class MergeAction:
    """What the workflow does with auto-merge after a check."""

    enable: bool = False
    disable: bool = False
    sha: str = ""
    migrations: bool = False


def merge_action(
    pr: dict,
    decision: Decision,
    repo: str,
    ci_passed: bool,
    *,
    migrations: bool = False,
) -> MergeAction:
    """Enable only on a fresh pass with CI already green and no review
    still requested, so the merge follows this check (an approval re-runs
    it via the review relay); turn off any auto-merge this check didn't
    grant."""
    awaiting_review = bool(pr.get("requested_reviewers") or pr.get("requested_teams"))
    armed = bool(pr.get("auto_merge"))
    if auto_merge_eligible(pr, decision, repo) and ci_passed and not awaiting_review:
        return MergeAction(
            enable=migrations or not armed,
            disable=migrations and armed,
            sha=pr["head"]["sha"],
            migrations=migrations,
        )
    return MergeAction(disable=armed)


def auto_merge_eligible(pr: dict, decision: Decision, repo: str) -> bool:
    """Normal auto-merge: passed, labelled `agent-authored`, not a draft,
    and not from a fork."""
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    labelled = AUTO_MERGE_LABEL in {lb.get("name") for lb in pr.get("labels") or []}
    return decision.ok and labelled and not pr.get("draft") and head_repo == repo


class GitHub:
    """The few REST calls the check needs, standard library only."""

    def __init__(
        self,
        token: str,
        repo: str,
        *,
        url: str = GITHUB_API,
        timeout: float = 15.0,
        opener: Opener | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token:
            raise GitHubError("GH_TOKEN is empty")
        self._token = token
        self._base = f"{url}/repos/{repo}"
        self._timeout = timeout
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        req = urllib.request.Request(
            self._base + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as err:
            raise GitHubError(f"github http {err.code} on {method} {path}") from err
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise GitHubError(f"github unreachable: {err}") from err
        try:
            return json.loads(raw) if raw else None
        except ValueError as err:
            raise GitHubError(f"github non-json response on {path}") from err

    def pull(self, number: int) -> dict:
        return self._call("GET", f"/pulls/{number}")

    def settled_pull(self, number: int, pr: dict | None = None) -> dict:
        """The PR (`pr` if already read) once GitHub has worked out whether
        it conflicts with its base; still `mergeable: null` if that takes
        longer than the retries."""
        pr = pr if pr is not None else self.pull(number)
        for delay in MERGEABLE_RETRY_SECONDS:
            if (
                pr.get("mergeable") is not None
                or pr.get("mergeable_state") != "unknown"
            ):
                break
            self._sleep(delay)
            pr = self.pull(number)
        return pr

    def open_pulls(self) -> list[int]:
        out: list[int] = []
        page = 1
        while True:
            batch = self._call(
                "GET",
                f"/pulls?state=open&base={TARGET_BRANCH}&per_page=100&page={page}",
            )
            out.extend(p["number"] for p in batch or [])
            if not batch or len(batch) < 100:
                return out
            page += 1

    def main_tip(self) -> tuple[str | None, str | None]:
        """The SHA and committer date of the same main commit."""
        body = self._call("GET", f"/branches/{TARGET_BRANCH}")
        tip = (body or {}).get("commit") or {}
        commit = tip.get("commit") or {}
        return tip.get("sha"), (commit.get("committer") or {}).get("date")

    def policy_status(self, sha: str) -> dict | None:
        """The latest `pr-policy` status on `sha`, if any."""
        body = self._call("GET", f"/commits/{sha}/status?per_page=100")
        for status in (body or {}).get("statuses") or []:
            if status.get("context") == CONTEXT:
                return status
        return None

    def reviews(self, number: int) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            batch = self._call(
                "GET", f"/pulls/{number}/reviews?per_page=100&page={page}"
            )
            out.extend(batch or [])
            if not batch or len(batch) < 100:
                return out
            page += 1

    def files(self, number: int) -> list[dict]:
        """List PR files up to GitHub's documented cap."""
        out: list[dict] = []
        page_size = 100
        for page in range(1, pipeline_paths.GITHUB_PR_FILE_LIMIT // page_size + 1):
            batch = self._call(
                "GET", f"/pulls/{number}/files?per_page={page_size}&page={page}"
            )
            if not isinstance(batch, list) or any(
                not isinstance(file, dict) for file in batch
            ):
                raise GitHubError(f"github invalid file list for PR #{number}")
            out.extend(batch)
            if len(batch) < page_size:
                break
        return out

    def pulls_for_sha(self, sha: str) -> list[int]:
        pulls = self._call("GET", f"/commits/{sha}/pulls") or []
        # The endpoint also lists PRs that merely contain the commit.
        return [
            p["number"]
            for p in pulls
            if p.get("state") == "open" and (p.get("head") or {}).get("sha") == sha
        ]

    def migration_base_if_current(self, sha: str) -> str | None:
        """Return the exact main SHA compared, or None if the PR is behind it."""
        ref = urllib.parse.quote(sha, safe="")
        body = self._call("GET", f"/compare/{TARGET_BRANCH}...{ref}?per_page=1")
        if isinstance(body, dict):
            status = body.get("status")
            behind = body.get("behind_by")
            if type(behind) is int:
                if status in ("ahead", "identical") and behind == 0:
                    base_commit = body.get("base_commit")
                    base = (
                        base_commit.get("sha")
                        if isinstance(base_commit, dict)
                        else None
                    )
                    if isinstance(base, str) and re.fullmatch(r"[0-9a-f]{40}", base):
                        return base
                if status in ("behind", "diverged") and behind > 0:
                    return None
        raise GitHubError(f"could not verify migration branch against {TARGET_BRANCH}")

    def ci_passed(self, sha: str) -> bool:
        """The latest `CI required` run on `sha` concluded success."""
        body = self._call(
            "GET",
            f"/commits/{sha}/check-runs"
            f"?check_name={urllib.parse.quote(CI_CHECK)}&filter=latest",
        )
        runs = (body or {}).get("check_runs") or []
        return any(r.get("conclusion") == "success" for r in runs)

    def set_status(self, sha: str, state: str, description: str) -> None:
        self._call(
            "POST",
            f"/statuses/{sha}",
            {"state": state, "context": CONTEXT, "description": description[:140]},
        )


def _in_scope(pr: dict) -> bool:
    return (
        pr.get("state") == "open" and (pr.get("base") or {}).get("ref") == TARGET_BRANCH
    )


def _when(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def _after(ts: str | None, written: datetime | None) -> bool:
    when = _when(ts)
    return when is not None and (written is None or when > written)


def _has_review_after(github: GitHub, number: int, written: datetime | None) -> bool:
    return any(_after(r.get("submitted_at"), written) for r in github.reviews(number))


def needs_recheck(
    github: GitHub, pr: dict, main_sha: str | None, main_moved_at: str | None
) -> bool:
    """Sweep: True when the PR's `pr-policy` status may be out of date with
    its migration base, conflict or review state: never checked;
    says conflicted but no longer is; passed without naming an independent
    approval (written before AFX-243); clean with an unresolved review or
    Money-path status and a review submitted since (missed relay); conflicted, the
    status doesn't say so and `main` moved since it was written; or
    conflicted and reviewed since (the relay never ran). Each re-check
    writes a newer status, so none of these repeats by itself."""
    mergeable = pr.get("mergeable")
    status = github.policy_status(pr["head"]["sha"])
    description = (status or {}).get("description") or ""
    if MIGRATIONS_CURRENT_PHRASE in description and (
        not main_sha
        or not description.endswith(f"{MIGRATIONS_CURRENT_PHRASE} {main_sha}")
    ):
        return True
    if mergeable is None:
        return False  # GitHub hasn't decided yet; the next sweep looks again
    if status is None:
        return True
    says_conflict = dr.PR_CONFLICT_PHRASE in description
    written = _when(status.get("updated_at") or status.get("created_at"))
    if mergeable is True:
        if says_conflict:
            return True
        if status.get("state") == "success" and (
            f"approved {pr['head']['sha'][:7]}" not in description
        ):
            return True  # passed before every PR needed an independent review
        if (
            description.startswith(REVIEW_PHRASES)
            or MONEY_PATH_WAIT_PHRASE in description
        ):
            return _has_review_after(github, pr["number"], written)
        return False
    if not says_conflict and _after(main_moved_at, written):
        return True
    return _has_review_after(github, pr["number"], written)


def sweep(github: GitHub) -> tuple[list[int], int]:
    """Open PRs into `main` whose `pr-policy` status needs a re-check, and
    how many PRs could not be read. A PR GitHub hasn't yet worked out the
    conflict state of is skipped, not waited for (the next sweep looks
    again), so a sweep right after a push to `main` stays short; one
    unreadable PR is logged and the rest are still swept."""
    numbers = github.open_pulls()
    main_sha, main_moved_at = github.main_tip() if numbers else (None, None)
    due: list[int] = []
    failed = 0
    for number in numbers:
        try:
            pr = github.pull(number)
            if _in_scope(pr) and needs_recheck(github, pr, main_sha, main_moved_at):
                due.append(number)
        except GitHubError as err:
            failed += 1
            print(f"#{number}: sweep could not read the PR: {err}", file=sys.stderr)
    return due, failed


def check(
    number: int,
    github: GitHub,
    linear: ld.LinearClient,
    approver: str,
    repo: str,
    reviewer: str = DEFAULT_REVIEWER,
) -> tuple[int, MergeAction]:
    """Check one PR and record the status. Returns (exit code, merge action)."""
    pr = github.pull(number)
    if not _in_scope(pr):
        print(f"#{number}: not an open PR into {TARGET_BRANCH}, nothing to check")
        return EXIT_OK, MergeAction()
    pr = github.settled_pull(number, pr)
    sha = pr["head"]["sha"]
    migrations = False
    try:
        sharing = sorted(set(github.pulls_for_sha(sha)) - {number})
        if sharing:
            others = ", ".join(f"#{n}" for n in sharing)
            decision = Decision(False, f"head commit is also the head of {others}")
        else:
            reviews = github.reviews(number)
            decision = evaluate(pr, reviews, linear, approver, reviewer)
            if decision.ok:
                files = github.files(number)
                migrations = touches_migrations(files, pr.get("changed_files"))
                main_sha = github.migration_base_if_current(sha) if migrations else None
                if migrations and main_sha is None:
                    decision = replace(
                        decision,
                        ok=False,
                        reason="Migration PR is behind main: merge main into your "
                        "branch, resolve any migration heads, and push to rerun CI.",
                    )
                else:
                    decision = evaluate_review(
                        decision, pr, reviews, approver, reviewer
                    )
                    if migrations and decision.ok:
                        decision = replace(
                            decision,
                            reason=f"{decision.reason}; {MIGRATIONS_CURRENT_PHRASE} {main_sha}",
                        )
        ci_passed = decision.ok and github.ci_passed(sha)
    except (ld.LinearError, GitHubError) as err:
        github.set_status(sha, "error", f"could not check, re-run: {err}")
        print(f"#{number}: pr-policy error: {err}", file=sys.stderr)
        return EXIT_ERROR, MergeAction(disable=bool(pr.get("auto_merge")))
    github.set_status(sha, "success" if decision.ok else "failure", decision.reason)
    print(f"#{number}: {'pass' if decision.ok else 'FAIL'}: {decision.reason}")
    action = merge_action(pr, decision, repo, ci_passed, migrations=migrations)
    return (EXIT_OK if decision.ok else EXIT_FAILED), action


def _write_outputs(path: str | None, **values: str) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def main(
    argv: list[str] | None = None,
    *,
    github: GitHub | None = None,
    linear: ld.LinearClient | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="pr-policy check (AFX-120)")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr", type=int)
    target.add_argument("--head-sha")
    target.add_argument(
        "--migration-head", help="verify this pinned migration PR head includes main"
    )
    target.add_argument(
        "--sweep",
        action="store_true",
        help="re-check open PRs whose status is out of date with their conflict state",
    )
    parser.add_argument(
        "--approver",
        default=os.environ.get("PR_POLICY_APPROVER"),
        help="overrides the owner of /.github/CODEOWNERS in CODEOWNERS",
    )
    parser.add_argument(
        "--reviewer",
        default=os.environ.get("PR_POLICY_REVIEWER") or DEFAULT_REVIEWER,
        help="login of the independent reviewer GitHub App",
    )
    parser.add_argument("--output", default=os.environ.get("GITHUB_OUTPUT"))
    args = parser.parse_args(argv)
    args.approver = resolve_approver(args.approver)

    try:
        if not args.repo:
            raise GitHubError("--repo or GITHUB_REPOSITORY is required")
        github = github or GitHub(os.environ.get("GH_TOKEN", "").strip(), args.repo)
        if args.migration_head:
            if github.migration_base_if_current(args.migration_head) is None:
                print("Migration PR is behind main: merge main into your branch.")
                return EXIT_FAILED
            return EXIT_OK
        linear = linear or ld.LinearClient.from_env()
        failed = 0
        if args.sweep:
            numbers, failed = sweep(github)
            print(f"sweep: re-checking {', '.join(map(str, numbers)) or 'none'}")
        elif args.pr:
            numbers = [args.pr]
        else:
            numbers = github.pulls_for_sha(args.head_sha)
        code = EXIT_ERROR if failed else EXIT_OK
        enable: list[str] = []
        shas: list[str] = []
        disable: list[str] = []
        migration_prs: list[str] = []
        for number in numbers:
            try:
                result, action = check(
                    number, github, linear, args.approver, args.repo, args.reviewer
                )
            except (ld.LinearError, GitHubError) as err:
                if not args.sweep:
                    raise
                print(f"#{number}: pr-policy error: {err}", file=sys.stderr)
                code = EXIT_ERROR
                continue
            code = max(code, result)
            if action.enable:
                enable.append(str(number))
                shas.append(action.sha)
                if action.migrations:
                    migration_prs.append(str(number))
            if action.disable:
                disable.append(str(number))
    except (ld.LinearError, GitHubError) as err:
        print(f"pr-policy error: {err}", file=sys.stderr)
        _write_outputs(args.output, eligible="false", pr="", sha="", disable="")
        return EXIT_ERROR
    if not numbers and not args.sweep:
        print(f"no open PR has head {args.head_sha}, nothing to check")
    _write_outputs(
        args.output,
        eligible="true" if enable else "false",
        # Space-separated and aligned: one PR and its pinned head per
        # auto-merge to set (a sweep can clear several PRs at once).
        pr=" ".join(enable),
        sha=" ".join(shas),
        disable=" ".join(disable),
    )
    if migration_prs:
        _write_outputs(args.output, migration_prs=" ".join(migration_prs))
    return code


if __name__ == "__main__":
    sys.exit(main())
