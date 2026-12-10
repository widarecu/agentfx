"""`scripts/pr_policy.py` (AFX-120). No network: GitHub is `FakeGitHub`
below and Linear is the real `LinearClient` wired to `FakeLinear`."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import urllib.error
from pathlib import Path

import pytest

from agentfx.integrations import linear_delivery as ld
from tests.unit.scripts.linear_fake import FakeLinear

_REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "pr_policy", _REPO / "scripts" / "pr_policy.py"
)
assert _spec is not None and _spec.loader is not None
pp = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pp
_spec.loader.exec_module(pp)

REPO = "widarecu/agentfx"
HEAD = "head-sha-2"
OLD = "head-sha-1"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGitHub:
    def __init__(self) -> None:
        self.pulls: dict[int, dict] = {}
        self.reviews: dict[int, list[dict]] = {}
        self.files: dict[int, list[dict]] = {}
        self.statuses: list[tuple[str, dict]] = []
        self.calls: list[tuple[str, str]] = []
        self.fail_on: str | None = None
        self.ci: dict[str, str] = {}
        self.comparisons: dict[str, dict] = {}
        # Timestamps for reviews and statuses; tests move it forward.
        self.now = "2026-11-25T12:37:48Z"
        self.main_at = "2026-11-25T09:00:00Z"  # `main`'s latest commit
        self.main_sha = "a" * 40
        # GETs of a PR that still read `mergeable: null` (GitHub computing).
        self.unsettled: dict[int, int] = {}
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def add_pr(self, number: int = 7, *, reviewed: bool = True, **kw) -> dict:
        """`reviewed`: the independent reviewer approved the head (AFX-243)."""
        pr = {
            "number": number,
            "state": "open",
            "draft": False,
            "title": "Fix the thing",
            "base": {"ref": "main"},
            "auto_merge": None,
            "labels": [{"name": "agent-authored"}],
            "changed_files": 0,
            "user": {"login": "devin-ai-integration[bot]", "type": "Bot"},
            "head": {
                "ref": "agent/AFX-1-fix",
                "sha": HEAD,
                "repo": {"full_name": REPO},
            },
        }
        head = kw.pop("head", {})
        pr.update(kw)
        pr["head"].update(head)
        self.pulls[number] = pr
        self.reviews.setdefault(number, [])
        self.files.setdefault(number, [])
        if reviewed:
            self.review(
                number, pp.DEFAULT_REVIEWER, "APPROVED", pr["head"]["sha"], "Bot"
            )
        return pr

    def set_files(self, number: int, files: list[dict]) -> None:
        self.files[number] = files
        self.pulls[number]["changed_files"] = len(files)

    def review(
        self,
        number: int,
        login: str,
        state: str,
        sha: str = HEAD,
        kind: str = "User",
        body: str = "",
    ) -> None:
        self.reviews[number].append(
            {
                "user": {"login": login, "type": kind},
                "state": state,
                "commit_id": sha,
                "submitted_at": self.now,
                "body": body,
            }
        )

    def opener(self, req, timeout=None):
        path = req.full_url.split(f"/repos/{REPO}", 1)[1]
        method = req.get_method()
        self.calls.append((method, path))
        if self.fail_on and self.fail_on in path:
            raise urllib.error.HTTPError(req.full_url, 502, "bad", {}, io.BytesIO())
        if m := re.fullmatch(
            r"/pulls/(\d+)/(reviews|files)\?per_page=100&page=(\d+)", path
        ):
            items = (self.reviews if m[2] == "reviews" else self.files)[int(m[1])]
            page = int(m[3])
            body = items[(page - 1) * 100 : page * 100]
        elif m := re.fullmatch(
            r"/pulls\?state=open&base=main&per_page=100&page=(\d+)", path
        ):
            body = [
                p
                for p in self.pulls.values()
                if p["state"] == "open" and p["base"]["ref"] == "main"
            ][(int(m[1]) - 1) * 100 : int(m[1]) * 100]
        elif m := re.fullmatch(r"/pulls/(\d+)", path):
            body = self.pulls[int(m[1])]
            if self.unsettled.get(int(m[1])):
                self.unsettled[int(m[1])] -= 1
                body = {**body, "mergeable": None, "mergeable_state": "unknown"}
        elif path == "/branches/main":
            body = {
                "commit": {
                    "sha": self.main_sha,
                    "commit": {"committer": {"date": self.main_at}},
                }
            }
        elif m := re.fullmatch(r"/compare/main\.\.\.([^/]+)\?per_page=1", path):
            body = self.comparisons.get(
                m[1],
                {
                    "status": "ahead",
                    "behind_by": 0,
                    "base_commit": {"sha": self.main_sha},
                },
            )
        elif m := re.fullmatch(r"/commits/([^/]+)/status\?per_page=100", path):
            latest = [b for sha, b in reversed(self.statuses) if sha == m[1]][:1]
            body = {"statuses": latest}
        elif m := re.fullmatch(
            r"/commits/([^/]+)/check-runs\?check_name=CI%20required&filter=latest",
            path,
        ):
            conclusion = self.ci.get(m[1], "success")
            runs = [] if conclusion == "missing" else [{"conclusion": conclusion}]
            body = {"check_runs": runs}
        elif m := re.fullmatch(r"/commits/([^/]+)/pulls", path):
            body = [
                p
                for p in self.pulls.values()
                if m[1] == p["head"]["sha"] or m[1] in p.get("commits", ())
            ]
        elif m := re.fullmatch(r"/statuses/([^/]+)", path):
            status = json.loads(req.data)
            self.statuses.append(
                (m[1], {**status, "created_at": self.now, "updated_at": self.now})
            )
            body = {}
        else:
            raise AssertionError(f"unexpected call {method} {path}")
        return _Resp(json.dumps(body).encode())

    @property
    def last(self) -> dict:
        return _posted(self.statuses[-1][1])


def _posted(status: dict) -> dict:
    """A recorded status as the script sent it, without fake timestamps."""
    return {k: v for k, v in status.items() if k not in ("created_at", "updated_at")}


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def lin() -> FakeLinear:
    return FakeLinear(labels=["needs-wilson", "agent-filed", "Money-path"])


def _run(gh: FakeGitHub, lin: FakeLinear, *argv: str, output: Path | None = None):
    args = ["--repo", REPO, *argv]
    if output is not None:
        args += ["--output", str(output)]
    return pp.main(
        args,
        github=pp.GitHub("t", REPO, opener=gh.opener, sleep=gh.sleep),
        linear=ld.LinearClient("k", opener=lin.opener),
    )


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


class TestTicketIds:
    @pytest.mark.parametrize(
        ("title", "branch", "expected"),
        [
            ("Fix it", "agent/AFX-12-fix", ["AFX-12"]),
            ("AFX-12: fix it", "agent/AFX-12-fix", ["AFX-12"]),
            ("afx-012 fix", "wilson/AFX-12", ["AFX-12"]),
            ("AFX-12 and AFX-12 again", "", ["AFX-12"]),
            ("AFX-12", "agent/AFX-13-x", ["AFX-12", "AFX-13"]),
            ("No ticket", "feature/thing", []),
            ("XAFX-12 fix", "fix", []),
            ("AFX-123", "agent/AFX-123-x", ["AFX-123"]),
        ],
    )
    def test_distinct_ids(self, title, branch, expected):
        assert pp.ticket_ids(title, branch) == expected


class TestApproval:
    def test_latest_verdict_must_approve_head(self):
        reviews = [
            {
                "user": {"login": "widarecu", "type": "User"},
                "state": "APPROVED",
                "commit_id": HEAD,
            }
        ]
        assert pp.approved_by(reviews, "widarecu", HEAD)

    def test_login_match_is_case_insensitive(self):
        reviews = [
            {
                "user": {"login": "Widarecu", "type": "User"},
                "state": "APPROVED",
                "commit_id": HEAD,
            }
        ]
        assert pp.approved_by(reviews, "widarecu", HEAD)

    def test_comment_after_approval_keeps_it(self):
        reviews = [
            {
                "user": {"login": "widarecu", "type": "User"},
                "state": "APPROVED",
                "commit_id": HEAD,
            },
            {
                "user": {"login": "widarecu", "type": "User"},
                "state": "COMMENTED",
                "commit_id": HEAD,
            },
        ]
        assert pp.approved_by(reviews, "widarecu", HEAD)

    @pytest.mark.parametrize(
        "reviews",
        [
            [],
            [
                {
                    "user": {"login": "someone", "type": "User"},
                    "state": "APPROVED",
                    "commit_id": HEAD,
                }
            ],
            [
                {
                    "user": {"login": "widarecu", "type": "User"},
                    "state": "APPROVED",
                    "commit_id": OLD,
                }
            ],
            [
                {
                    "user": {"login": "widarecu", "type": "User"},
                    "state": "DISMISSED",
                    "commit_id": HEAD,
                }
            ],
            [
                {
                    "user": {"login": "widarecu", "type": "User"},
                    "state": "APPROVED",
                    "commit_id": HEAD,
                },
                {
                    "user": {"login": "widarecu", "type": "User"},
                    "state": "CHANGES_REQUESTED",
                    "commit_id": HEAD,
                },
            ],
            [{"user": None, "state": "APPROVED", "commit_id": HEAD}],
        ],
        ids=[
            "none",
            "other-reviewer",
            "stale",
            "dismissed",
            "changes-requested",
            "ghost",
        ],
    )
    def test_not_approved(self, reviews):
        assert not pp.approved_by(reviews, "widarecu", HEAD)

    def test_bot_account_never_counts(self):
        reviews = [
            {
                "user": {"login": "widarecu", "type": "Bot"},
                "state": "APPROVED",
                "commit_id": HEAD,
            }
        ]
        assert not pp.approved_by(reviews, "widarecu", HEAD)

    def test_review_without_a_type_does_not_count(self):
        reviews = [
            {"user": {"login": "widarecu"}, "state": "APPROVED", "commit_id": HEAD}
        ]
        assert not pp.approved_by(reviews, "widarecu", HEAD)


class TestApproverResolution:
    @staticmethod
    def _owners(tmp_path, text):
        path = tmp_path / "CODEOWNERS"
        path.write_text(text)
        return path

    def test_repo_codeowners_names_the_default(self):
        assert pp.codeowners_approver() == pp.DEFAULT_APPROVER

    def test_owner_from_codeowners(self, tmp_path):
        path = self._owners(tmp_path, "/.github/CODEOWNERS   @someone  # note\n")
        assert pp.resolve_approver(None, path) == "someone"

    def test_override_wins(self, tmp_path):
        path = self._owners(tmp_path, "/.github/CODEOWNERS @someone\n")
        assert pp.resolve_approver("other", path) == "other"

    @pytest.mark.parametrize(
        "text",
        [
            None,
            "",
            "/src/x.py @someone\n",
            "/.github/CODEOWNERS\n",
            "/.github/CODEOWNERS @a @b\n",
            "/.github/CODEOWNERS @org/team\n",
            "/.github/CODEOWNERS someone\n",
            "\x00\xff not text",
        ],
        ids=[
            "missing",
            "empty",
            "no-entry",
            "no-owner",
            "two-owners",
            "team",
            "no-at-sign",
            "garbage",
        ],
    )
    def test_falls_back_to_default(self, tmp_path, text):
        path = tmp_path / "CODEOWNERS"
        if text is not None:
            path.write_bytes(text.encode("latin-1"))
        assert pp.resolve_approver(None, path) == pp.DEFAULT_APPROVER


class TestPolicy:
    @pytest.mark.parametrize("state", ["In Progress", "In Review"])
    def test_active_ticket_passes(self, gh, lin, state, tmp_path):
        lin.add("AFX-1", state)
        gh.add_pr()
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert [(sha, _posted(st)) for sha, st in gh.statuses] == [
            (
                HEAD,
                {
                    "state": "success",
                    "context": "pr-policy",
                    "description": f"AFX-1 is {state}; "
                    f"independent review approved {HEAD[:7]}",
                },
            )
        ]
        assert _outputs(out) == {
            "eligible": "true",
            "pr": "7",
            "sha": HEAD,
            "disable": "",
        }

    @pytest.mark.parametrize(
        "state",
        ["Triage", "Backlog", "Ready", "Blocked", "Done", "Canceled", "In Staging"],
    )
    def test_inactive_ticket_fails(self, gh, lin, state, tmp_path):
        lin.add("AFX-1", state)
        gh.add_pr()
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert state in gh.last["description"]
        assert _outputs(out) == {
            "eligible": "false",
            "pr": "",
            "sha": "",
            "disable": "",
        }

    def test_missing_id_fails(self, gh, lin):
        gh.add_pr(title="Tidy", head={"ref": "agent/tidy"})
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "no AFX ticket ID" in gh.last["description"]
        assert lin.calls == []

    def test_mismatched_ids_fail(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        lin.add("AFX-2", "In Progress")
        gh.add_pr(title="AFX-2: fix")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == "more than one ticket ID: AFX-1, AFX-2"

    def test_same_id_in_title_and_branch_is_one(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr(title="AFX-1: fix (afx-1)")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    def test_unknown_ticket_fails(self, gh, lin):
        gh.add_pr()
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == "AFX-1 not found in Linear"

    def test_no_linear_writes(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr()
        _run(gh, lin, "--pr", "7")
        assert lin.mutations == []
        assert not any(q.startswith("mutation") for q in lin.calls)


class TestMoneyPath:
    @pytest.fixture(autouse=True)
    def _money(self, gh, lin):
        lin.add("AFX-1", "In Review", labels=["Money-path"])
        gh.add_pr()

    def test_red_without_approval(self, gh, lin, tmp_path):
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert "Money-path" in gh.last["description"]
        assert "@widarecu" in gh.last["description"]
        assert _outputs(out)["eligible"] == "false"

    def test_green_with_current_approval(self, gh, lin, tmp_path):
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert gh.last["state"] == "success"
        assert _outputs(out) == {
            "eligible": "true",
            "pr": "7",
            "sha": HEAD,
            "disable": "",
        }

    @pytest.mark.parametrize(
        ("login", "state", "sha"),
        [
            ("devin-ai-integration[bot]", "APPROVED", HEAD),
            ("widarecu", "APPROVED", OLD),
            ("widarecu", "DISMISSED", HEAD),
        ],
        ids=["other-reviewer", "stale", "dismissed"],
    )
    def test_red_with_invalid_approval(self, gh, lin, login, state, sha):
        gh.review(7, login, state, sha)
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED

    def test_bot_approval_does_not_count(self, gh, lin):
        gh.review(7, "widarecu", "APPROVED", kind="Bot")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED

    def test_agent_authored_pr_approved_by_the_approver_passes(self, gh, lin, tmp_path):
        gh.pulls[7]["user"] = {"login": "devin-ai-integration[bot]", "type": "Bot"}
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "true"

    @pytest.mark.parametrize("author", ["widarecu", "Widarecu"])
    def test_author_is_approver_must_merge_by_hand(self, gh, lin, tmp_path, author):
        gh.pulls[7]["user"] = {"login": author, "type": "User"}
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert "by hand" in gh.last["description"]
        assert "authored" in gh.last["description"]
        assert len(gh.last["description"]) <= 140
        assert _outputs(out)["eligible"] == "false"

    def test_failing_decision_is_never_auto_merge_eligible(self, gh):
        pr = gh.add_pr(user={"login": "widarecu", "type": "User"})
        decision = pp.Decision(False, "by hand", "AFX-1", money_path=True)
        assert not pp.auto_merge_eligible(pr, decision, REPO)
        action = pp.merge_action(pr, decision, REPO, ci_passed=True)
        assert not action.enable

    def test_approver_is_configurable(self, gh, lin):
        gh.review(7, "someone", "APPROVED")
        assert _run(gh, lin, "--pr", "7", "--approver", "someone") == pp.EXIT_OK

    def test_review_rerun_by_head_sha(self, gh, lin, tmp_path):
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_OK
        assert [s["state"] for _, s in gh.statuses] == ["failure", "success"]
        assert _outputs(out) == {
            "eligible": "true",
            "pr": "7",
            "sha": HEAD,
            "disable": "",
        }

    def test_reviews_are_paginated(self, gh, lin):
        for _ in range(100):
            gh.review(7, "someone", "COMMENTED")
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert ("GET", "/pulls/7/reviews?per_page=100&page=2") in gh.calls

    def test_non_money_path_ignores_reviews(self, gh, lin):
        lin.issues["AFX-1"].labels = []
        gh.review(7, "widarecu", "CHANGES_REQUESTED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK


class TestIndependentReview:
    """AFX-243: every PR waits for the reviewer App's approval of its head
    commit, or Wilson's; Money-path still also needs Wilson."""

    NORMAL = [{"filename": "src/agentfx/core/metrics.py"}]
    PIPELINE = [{"filename": ".github/workflows/ci.yml"}]
    MONEY = [{"filename": "src/agentfx/services/paper_sizing.py"}]

    @pytest.fixture(autouse=True)
    def _pr(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr(reviewed=False)
        gh.set_files(7, self.NORMAL)

    @pytest.mark.parametrize(
        "files",
        [NORMAL, PIPELINE, [{"filename": "scripts/check_secrets.py"}]],
        ids=["normal", "pipeline", "credential-scan"],
    )
    def test_every_pr_waits_for_review_then_merges_on_bot_approval(
        self, gh, lin, tmp_path, files
    ):
        gh.set_files(7, files)
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert gh.last["description"] == f"independent review pending on {HEAD[:7]}"
        assert _outputs(out)["disable"] == "7"
        assert not any("/check-runs" in path for _, path in gh.calls)

        gh.pulls[7]["auto_merge"] = None  # the workflow turned it off
        gh.review(7, pp.DEFAULT_REVIEWER.upper(), "APPROVED", kind="Bot")
        gh.review(7, pp.DEFAULT_REVIEWER, "COMMENTED", kind="Bot")
        out2 = tmp_path / "out2"
        assert _run(gh, lin, "--head-sha", HEAD, output=out2) == pp.EXIT_OK
        assert _outputs(out2) == {
            "eligible": "true",
            "pr": "7",
            "sha": HEAD,
            "disable": "",
        }

    def test_money_path_needs_wilson_even_with_bot_approval(self, gh, lin):
        lin.add("AFX-1", "In Progress", labels=["Money-path"])
        gh.set_files(7, self.MONEY)
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            "AFX-1 is Money-path: needs @widarecu's approval of the latest commit; "
            f"independent review pending on {HEAD[:7]}"
        )
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            "AFX-1 is Money-path: needs @widarecu's approval of the latest commit; "
            f"independent review approved {HEAD[:7]}"
        )
        assert not any("/files?" in path for _, path in gh.calls)
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    def test_money_path_wilson_approval_alone_merges_as_today(self, gh, lin):
        lin.add("AFX-1", "In Progress", labels=["Money-path"])
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    @pytest.mark.parametrize(
        ("body", "why"),
        [
            (pp.pipeline_review.DIFF_NOTICE, "too large"),
            (pp.pipeline_review.LEGACY_DIFF_NOTICE, "too large"),
            (pp.pipeline_review.PROMPT_NOTICE, "prompt too large"),
            (pp.pipeline_review.UNREADABLE_DIFF_NOTICE, "unreadable diff"),
            (pp.pipeline_review.COST_NOTICE, "over the daily budget"),
            (pp.pipeline_review.COVERAGE_NOTICE, "coverage not confirmed"),
            (
                "Independent review gave up on PR #7 at head-sh (invalid model review). "
                "Wilson can approve this commit instead.",
                "out of attempts",
            ),
            (
                "Pipeline review gave up on PR #7. Wilson can approve this commit instead.",
                "out of attempts",
            ),
        ],
    )
    def test_reviewer_gave_up_waits_for_wilson(self, gh, lin, body, why):
        gh.review(7, pp.DEFAULT_REVIEWER, "COMMENTED", kind="Bot", body=body)
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            f"independent reviewer gave up on {HEAD[:7]} ({why}): "
            "@widarecu can approve this commit"
        )
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    @pytest.mark.parametrize(
        "prefix",
        ["Automated review is paused: ", "Automated pipeline review is paused: "],
    )
    def test_budget_pause_waits_for_wilson(self, gh, lin, prefix):
        gh.review(
            7,
            pp.DEFAULT_REVIEWER,
            "COMMENTED",
            kind="Bot",
            body=prefix
            + "daily cap until 2026-11-30 00:00 UTC; Wilson can approve instead.",
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            f"independent review paused on {HEAD[:7]}: @widarecu can approve this commit"
        )

    def test_superseded_pause_notice_no_longer_counts(self, gh, lin):
        gh.review(
            7,
            pp.DEFAULT_REVIEWER,
            "COMMENTED",
            kind="Bot",
            body="Superseded by the independent review below.",
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == f"independent review pending on {HEAD[:7]}"

    @pytest.mark.parametrize(
        "prefix",
        ["Independent review stopped after ", "Pipeline review stopped after "],
    )
    def test_three_rejections_on_earlier_commit_wait_for_wilson(self, gh, lin, prefix):
        gh.review(7, pp.DEFAULT_REVIEWER, "CHANGES_REQUESTED", OLD, "Bot")
        gh.review(
            7,
            pp.DEFAULT_REVIEWER,
            "COMMENTED",
            OLD,
            "Bot",
            body=f"{prefix}3 rejections on PR #7. No further automated reviews will run.",
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            f"independent reviewer gave up on {HEAD[:7]} (stopped after repeated "
            "rejections): @widarecu can approve this commit"
        )
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    def test_wilson_authored_pr_the_reviewer_gave_up_on_merges_by_hand(self, gh, lin):
        gh.pulls[7]["user"]["login"] = "widarecu"
        gh.review(
            7,
            pp.DEFAULT_REVIEWER,
            "COMMENTED",
            kind="Bot",
            body=pp.pipeline_review.DIFF_NOTICE,
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"].endswith("(too large): merge it by hand")
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK

    @pytest.mark.parametrize(
        ("login", "kind", "sha"),
        [
            (pp.DEFAULT_REVIEWER, "Bot", OLD),
            ("someone", "Bot", HEAD),
            (pp.DEFAULT_REVIEWER, "User", HEAD),
        ],
    )
    def test_ignores_give_up_notice_from_wrong_head_or_author(
        self, gh, lin, login, kind, sha
    ):
        gh.review(
            7,
            login,
            "COMMENTED",
            sha=sha,
            kind=kind,
            body="Pipeline review gave up on PR #7. Wilson can approve this commit instead.",
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"].startswith(pp.REVIEW_PENDING_PHRASE)

    def test_self_review_does_not_count_even_with_different_case(self, gh, lin):
        gh.pulls[7]["user"]["login"] = pp.DEFAULT_REVIEWER.upper()
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert (
            gh.last["description"] == "reviewer is the PR author: review does not count"
        )

    @pytest.mark.parametrize(
        ("login", "kind", "sha"),
        [
            (pp.DEFAULT_REVIEWER, "Bot", OLD),
            (pp.DEFAULT_REVIEWER, "User", HEAD),
            ("different-app[bot]", "Bot", HEAD),
        ],
        ids=["older-commit", "not-an-app", "wrong-app"],
    )
    def test_invalid_approval_leaves_review_pending(self, gh, lin, login, kind, sha):
        gh.review(7, login, "APPROVED", sha, kind)
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "independent review pending" in gh.last["description"]

    @pytest.mark.parametrize(
        ("state", "reason"),
        [
            ("CHANGES_REQUESTED", "independent review requested changes"),
            ("DISMISSED", "independent review pending"),
        ],
    )
    def test_latest_verdict_replaces_approval(self, gh, lin, state, reason):
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        gh.review(7, pp.DEFAULT_REVIEWER, state, kind="Bot")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert reason in gh.last["description"]

    def test_human_fallback_requires_current_non_author_approval(self, gh, lin):
        gh.review(7, "widarecu", "APPROVED", OLD)
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        gh.review(7, "widarecu", "APPROVED")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        gh.pulls[7]["user"]["login"] = "Widarecu"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED

    @pytest.mark.parametrize("configured_by_flag", [False, True])
    def test_reviewer_login_is_configurable(
        self, gh, lin, monkeypatch, configured_by_flag
    ):
        gh.review(7, "custom[bot]", "APPROVED", kind="Bot")
        args = []
        if configured_by_flag:
            monkeypatch.setenv("PR_POLICY_REVIEWER", "wrong[bot]")
            args = ["--reviewer", "custom[bot]"]
        else:
            monkeypatch.setenv("PR_POLICY_REVIEWER", "custom[bot]")
        assert _run(gh, lin, "--pr", "7", *args) == pp.EXIT_OK

    def test_status_fits_github_limit(self, gh, lin):
        lin.add("AFX-1", "In Progress", labels=["Money-path"])
        gh.review(
            7,
            pp.DEFAULT_REVIEWER,
            "COMMENTED",
            kind="Bot",
            body=pp.pipeline_review.COVERAGE_NOTICE,
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            "AFX-1 is Money-path: needs @widarecu's approval of the latest commit; "
            f"independent reviewer gave up on {HEAD[:7]} (coverage not confirmed)"
        )
        assert len("AFX-9999" + gh.last["description"][5:]) <= 140
        assert gh.last["description"].startswith("AFX-1 is Money-path: needs")

    def test_all_pipeline_path_rules_exist_in_repo(self):
        root = Path(__file__).resolve().parents[3]
        for rule in pp.pipeline_paths.PIPELINE_PATHS:
            if "*" in rule:
                assert list(root.glob(rule)), f"glob rule matched nothing: {rule}"
            else:
                assert (root / rule).exists(), f"missing pipeline path rule: {rule}"

    def test_credential_scanner_is_a_pipeline_path(self):
        assert pp.pipeline_paths.touches_pipeline(
            [{"filename": "scripts/check_secrets.py"}], 1
        )

    def test_unreadable_files_fail_closed(self, gh, lin):
        gh.fail_on = "/files?"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_ERROR
        assert gh.last["state"] == "error"

    def test_evaluate_review_leaves_failed_decisions_alone(self, gh):
        failed = pp.Decision(False, "AFX-1 is Backlog")
        assert (
            pp.evaluate_review(failed, gh.pulls[7], [], "widarecu", pp.DEFAULT_REVIEWER)
            is failed
        )
        result = pp.evaluate_review(
            pp.Decision(True, "active ticket"),
            gh.pulls[7],
            [],
            "widarecu",
            pp.DEFAULT_REVIEWER,
        )
        assert not result.ok and result.reason.startswith(pp.REVIEW_PENDING_PHRASE)


class TestEligibilityAndScope:
    def test_draft_passes_but_is_not_auto_merged(self, gh, lin, tmp_path):
        lin.add("AFX-1", "In Progress")
        gh.add_pr(draft=True)
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"

    @pytest.mark.parametrize("labels", [[], [{"name": "needs-wilson"}]])
    def test_handoff_or_human_pr_is_not_auto_merged(self, gh, lin, labels, tmp_path):
        """AFX-125: a `[NEEDS DESIGN]` PR names an active ticket and passes
        the check, but must not merge and let deploy sync close the ticket."""
        lin.add("AFX-1", "In Progress")
        gh.add_pr(title="[NEEDS DESIGN] AFX-1: which way?", labels=labels)
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"

    def test_fork_is_not_auto_merged(self, gh, lin, tmp_path):
        lin.add("AFX-1", "In Progress")
        gh.add_pr(head={"repo": {"full_name": "someone/agentfx"}})
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"

    @pytest.mark.parametrize(
        "pr",
        [
            {"base": {"ref": "feat/agent-fleet"}},
            {"state": "closed"},
        ],
        ids=["fleet-pr", "closed"],
    )
    def test_out_of_scope_prs_are_left_alone(self, gh, lin, pr, tmp_path):
        gh.add_pr(**pr)
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert gh.statuses == []
        assert lin.calls == []
        assert _outputs(out)["eligible"] == "false"

    @pytest.mark.parametrize("head", ["feat/agent-fleet", "promote/2026-11-23"])
    def test_former_promote_heads_are_checked(self, gh, lin, head):
        """AFX-125: the promote exemption is gone with the fleet branch."""
        gh.add_pr(head={"ref": head})
        _run(gh, lin, "--pr", "7")
        assert gh.statuses

    def test_unknown_sha_is_a_no_op(self, gh, lin):
        assert _run(gh, lin, "--head-sha", "nope") == pp.EXIT_OK
        assert gh.statuses == []

    def test_repeated_event_is_idempotent(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr()
        assert _run(gh, lin, "--pr", "7") == _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert gh.statuses[0] == gh.statuses[1]


class TestMergeTiming:
    """AFX-130: auto-merge follows a fresh pass on a green, pinned head."""

    @pytest.fixture(autouse=True)
    def _ticket(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr()

    @pytest.mark.parametrize("ci", ["failure", "missing", "in_progress"])
    def test_no_auto_merge_before_ci_passes(self, gh, lin, ci, tmp_path):
        gh.ci[HEAD] = ci
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert gh.last["state"] == "success"
        assert _outputs(out)["eligible"] == "false"

    def test_ci_completion_rerun_enables_pinned_to_head(self, gh, lin, tmp_path):
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_OK
        assert _outputs(out)["pr"] == "7" and _outputs(out)["sha"] == HEAD

    def test_failed_check_disables_auto_merge(self, gh, lin, tmp_path):
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        gh.pulls[7]["title"] = "AFX-1 and AFX-2"
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert _outputs(out)["disable"] == "7"
        assert _outputs(out)["eligible"] == "false"

    @pytest.mark.parametrize("state", ["Blocked", "Ready", "Backlog"])
    def test_ticket_moved_after_a_pass_stops_the_merge(self, gh, lin, state, tmp_path):
        gh.ci[HEAD] = "in_progress"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        lin.issues["AFX-1"].state = state
        gh.ci[HEAD] = "success"
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert _outputs(out)["eligible"] == "false"

    def test_auto_merge_enabled_early_by_someone_else_is_turned_off(
        self, gh, lin, tmp_path
    ):
        gh.ci[HEAD] = "in_progress"
        gh.pulls[7]["auto_merge"] = {"merge_method": "merge"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["disable"] == "7"

    def test_already_enabled_after_green_is_left_alone(self, gh, lin, tmp_path):
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"
        assert _outputs(out)["disable"] == ""

    def test_no_auto_merge_while_a_review_is_requested(self, gh, lin, tmp_path):
        gh.pulls[7]["requested_reviewers"] = [{"login": "widarecu"}]
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"
        gh.pulls[7]["requested_reviewers"] = []
        lin.issues["AFX-1"].state = "Blocked"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert _outputs(out)["eligible"] == "false"
        lin.issues["AFX-1"].state = "In Review"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["pr"] == "7"

    def test_ci_not_queried_when_policy_fails(self, gh, lin):
        lin.issues["AFX-1"].state = "Blocked"
        _run(gh, lin, "--pr", "7")
        assert not any("check-runs" in path for _, path in gh.calls)


class TestMigrationBranches:
    @pytest.fixture(autouse=True)
    def _ticket(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr(mergeable=True, mergeable_state="clean")

    def test_main_moves_after_ci_and_second_migration_cannot_merge(
        self, gh, lin, tmp_path
    ):
        first = "first-migration-head"
        lin.add("AFX-2", "In Progress")
        gh.add_pr(8, head={"sha": first, "ref": "agent/AFX-2-first"})
        for number in (7, 8):
            gh.set_files(number, [{"filename": f"migrations/versions/{number}.py"}])
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", first, output=out) == pp.EXIT_OK
        assert _outputs(out)["migration_prs"] == "8"

        gh.pulls[8]["state"] = "closed"
        gh.comparisons[HEAD] = {"status": "diverged", "behind_by": 1}
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert "behind main: merge main" in gh.last["description"]
        assert _outputs(out)["eligible"] == "false"
        assert _outputs(out)["disable"] == "7"

        updated = "second-with-main"
        gh.pulls[7]["head"]["sha"] = updated
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", updated, "Bot")
        gh.ci[updated] = "failure"  # CI sees both migrations on the same parent.
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "false"

    @pytest.mark.parametrize(
        "file",
        [
            {"status": "removed", "filename": "migrations/versions/old.py"},
            {
                "status": "renamed",
                "filename": "notes/old.py",
                "previous_filename": "migrations/versions/old.py",
            },
        ],
    )
    def test_removing_or_renaming_a_migration_needs_current_main(self, gh, lin, file):
        gh.set_files(7, [file])
        gh.comparisons[HEAD] = {"status": "behind", "behind_by": 1}
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "behind main" in gh.last["description"]

    def test_unrelated_branch_can_auto_merge_without_comparing_ancestry(
        self, gh, lin, tmp_path
    ):
        gh.set_files(7, [{"filename": "tests/migrations/example.py"}])
        gh.comparisons[HEAD] = {"status": "diverged", "behind_by": 1}
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_OK
        assert _outputs(out)["eligible"] == "true"
        assert not any("/compare/" in path for _, path in gh.calls)

    def test_incomplete_file_list_cannot_prove_an_exemption(self, gh, lin):
        gh.pulls[7]["changed_files"] = 1
        gh.comparisons[HEAD] = {"status": "behind", "behind_by": 1}
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "behind main" in gh.last["description"]

    @pytest.mark.parametrize("api_failure", [False, True])
    def test_unknown_migration_ancestry_disables_auto_merge(
        self, gh, lin, tmp_path, api_failure
    ):
        gh.set_files(7, [{"filename": "migrations/env.py"}])
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        gh.comparisons[HEAD] = {"status": "ahead"}
        if api_failure:
            gh.fail_on = "/compare/"
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_ERROR
        assert gh.last["state"] == "error"
        assert _outputs(out)["eligible"] == "false"
        assert _outputs(out)["disable"] == "7"

    def test_sweep_and_last_minute_guard_recheck_when_main_moves(self, gh, lin):
        gh.set_files(7, [{"filename": "migrations/versions/new.py"}])
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert _run(gh, lin, "--migration-head", HEAD) == pp.EXIT_OK
        gh.main_sha = "b" * 40
        gh.main_at = "2026-11-25T12:38:00Z"
        gh.now = "2026-11-25T12:39:00Z"
        gh.comparisons[HEAD] = {"status": "diverged", "behind_by": 1}
        assert _run(gh, lin, "--migration-head", HEAD) == pp.EXIT_FAILED
        assert _run(gh, lin, "--sweep") == pp.EXIT_FAILED
        assert "merge main" in gh.last["description"]

    def test_sweep_finds_stale_success_written_after_main_advanced(self, gh, lin):
        gh.set_files(7, [{"filename": "migrations/versions/new.py"}])
        gh.comparisons[HEAD] = {
            "status": "ahead",
            "behind_by": 0,
            "base_commit": {"sha": gh.main_sha},
        }
        gh.main_sha = "b" * 40
        gh.main_at = (
            "2026-11-25T12:37:00Z"  # Older than the status about to be written.
        )
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert gh.last["state"] == "success"

        gh.comparisons[HEAD] = {"status": "diverged", "behind_by": 1}
        assert _run(gh, lin, "--sweep") == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert "merge main" in gh.last["description"]
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK  # The failing status is current.


class TestSharedHead:
    def test_shared_head_fails_every_pr(self, gh, lin, tmp_path):
        lin.add("AFX-1", "In Progress")
        lin.add("AFX-2", "In Progress")
        gh.add_pr(7)
        gh.add_pr(8, head={"ref": "agent/AFX-2-other"})
        gh.pulls[8]["auto_merge"] = {"merge_method": "squash"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_FAILED
        assert [s["state"] for _, s in gh.statuses] == ["failure", "failure"]
        assert "also the head of #8" in gh.statuses[0][1]["description"]
        assert _outputs(out)["eligible"] == "false"
        assert _outputs(out)["disable"] == "8"

    def test_pr_stacked_on_this_head_is_not_a_shared_head(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        lin.add("AFX-2", "In Progress")
        gh.add_pr(7)
        gh.add_pr(8, head={"ref": "agent/AFX-2-next", "sha": "f" * 40})
        gh.pulls[8]["commits"] = [HEAD]
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert gh.last["state"] == "success"
        assert _run(gh, lin, "--head-sha", HEAD) == pp.EXIT_OK
        assert [sha for sha, _ in gh.statuses] == [HEAD, HEAD]


class TestFailsClosed:
    def test_linear_down_sets_error_status(self, gh, lin, tmp_path):
        lin.fail_with = urllib.error.URLError("down")
        gh.add_pr()
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_ERROR
        assert gh.last["state"] == "error"
        assert _outputs(out) == {
            "eligible": "false",
            "pr": "",
            "sha": "",
            "disable": "",
        }

    def test_github_down_exits_error(self, gh, lin):
        gh.add_pr()
        gh.fail_on = "/pulls/7"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_ERROR

    def test_error_disables_armed_auto_merge(self, gh, lin, tmp_path):
        lin.fail_with = urllib.error.URLError("down")
        gh.add_pr()
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_ERROR
        assert gh.last["state"] == "error"
        assert _outputs(out)["disable"] == "7"
        assert _outputs(out)["eligible"] == "false"

    def test_ci_unreadable_sets_error_status(self, gh, lin):
        lin.add("AFX-1", "In Progress")
        gh.add_pr()
        gh.fail_on = "/check-runs"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_ERROR
        assert gh.last["state"] == "error"

    def test_reviews_unreadable_sets_error_status(self, gh, lin):
        lin.add("AFX-1", "In Progress", labels=["Money-path"])
        gh.add_pr()
        gh.fail_on = "/reviews"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_ERROR
        assert gh.last["state"] == "error"

    def test_missing_tokens_exit_error(self, monkeypatch):
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
        assert pp.main(["--repo", REPO, "--pr", "7"]) == pp.EXIT_ERROR

    def test_missing_repo_exits_error(self, monkeypatch):
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
        assert pp.main(["--pr", "7"]) == pp.EXIT_ERROR

    def test_status_description_is_truncated(self, gh):
        client = pp.GitHub("t", REPO, opener=gh.opener)
        client.set_status(HEAD, "failure", "x" * 500)
        assert len(gh.last["description"]) == 140


NEW = "head-sha-3"
CONFLICT = "has merge conflicts with main"


class TestMergeConflicts:
    """AFX-162: a PR that conflicts with `main` says so, instead of asking
    for an approval that can't take effect."""

    @pytest.fixture(autouse=True)
    def _ticket(self, gh, lin):
        lin.add("AFX-1", "In Review", labels=["Money-path"])
        gh.add_pr(mergeable=False, mergeable_state="dirty")

    def test_money_path_conflict_names_author_and_new_approval(self, gh, lin, tmp_path):
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--pr", "7", output=out) == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert gh.last["description"] == (
            "AFX-1 has merge conflicts with main: the PR's author merges main in "
            "and fixes them, then @widarecu approves the new commit"
        )
        assert len(gh.last["description"]) <= 140
        assert _outputs(out)["eligible"] == "false"

    def test_normal_risk_conflict_asks_for_no_approval(self, gh, lin):
        lin.issues["AFX-1"].labels = []
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"] == (
            "AFX-1 has merge conflicts with main: the PR's author merges main in "
            "and fixes them"
        )

    def test_conflict_wins_over_the_author_is_approver_message(self, gh, lin):
        gh.pulls[7]["user"] = {"login": "widarecu", "type": "User"}
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert CONFLICT in gh.last["description"]
        assert "by hand" not in gh.last["description"]

    def test_conflict_turns_off_armed_auto_merge(self, gh, lin, tmp_path):
        gh.review(7, "widarecu", "APPROVED")
        gh.pulls[7]["auto_merge"] = {"merge_method": "squash"}
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", HEAD, output=out) == pp.EXIT_FAILED
        assert _outputs(out)["disable"] == "7"

    def test_fixed_by_a_push_then_approved_passes_and_merges(self, gh, lin, tmp_path):
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        gh.pulls[7].update(mergeable=True, mergeable_state="clean")
        gh.pulls[7]["head"]["sha"] = NEW
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert (
            "needs @widarecu's approval of the latest commit"
            in (gh.last["description"])
        )
        gh.review(7, "widarecu", "APPROVED", sha=NEW)
        out = tmp_path / "out"
        assert _run(gh, lin, "--head-sha", NEW, output=out) == pp.EXIT_OK
        assert gh.statuses[-1][0] == NEW and gh.last["state"] == "success"
        assert _outputs(out) == {
            "eligible": "true",
            "pr": "7",
            "sha": NEW,
            "disable": "",
        }

    def test_waits_for_github_to_work_out_mergeability(self, gh, lin):
        gh.unsettled[7] = 2
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert CONFLICT in gh.last["description"]
        assert gh.slept == [2, 4]

    def test_still_unknown_after_retries_is_checked_as_before(self, gh, lin):
        gh.unsettled[7] = 10
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.slept == list(pp.MERGEABLE_RETRY_SECONDS)
        assert "needs @widarecu's approval" in gh.last["description"]

    def test_closed_pr_is_not_waited_on(self, gh, lin):
        gh.pulls[7].update(state="closed", mergeable=None, mergeable_state="unknown")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert gh.slept == [] and gh.statuses == []


class TestSweep:
    """AFX-162: GitHub starts no review relay on a conflicted PR, so the
    push and schedule sweeps re-check PRs whose status is out of date."""

    @pytest.fixture(autouse=True)
    def _ticket(self, gh, lin):
        lin.add("AFX-1", "In Review", labels=["Money-path"])
        gh.add_pr(mergeable=True, mergeable_state="blocked")

    def _conflict(self, gh, number=7):
        gh.pulls[number].update(mergeable=False, mergeable_state="dirty")

    def test_incident_approval_on_conflicted_pr_is_seen(self, gh, lin, tmp_path):
        """PR #197: approval asked for, `main` moves and conflicts it, then
        Wilson approves; the relay never runs but the sweep refreshes."""
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "needs @widarecu's approval" in gh.last["description"]
        self._conflict(gh)
        gh.main_at = "2026-11-26T09:42:21Z"
        gh.now = "2026-11-26T09:43:22Z"
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        gh.now = "2026-11-26T09:45:00Z"
        assert _run(gh, lin, "--sweep", output=out) == pp.EXIT_FAILED
        assert CONFLICT in gh.last["description"]
        assert gh.statuses[-1][1]["updated_at"] == "2026-11-26T09:45:00Z"
        assert _outputs(out)["eligible"] == "false"

    def test_approval_after_the_conflict_status_refreshes_it(self, gh, lin):
        self._conflict(gh)
        _run(gh, lin, "--pr", "7")
        gh.now = "2026-11-26T09:43:58Z"
        gh.review(7, "widarecu", "APPROVED")
        gh.now = "2026-11-26T09:50:00Z"
        _run(gh, lin, "--sweep")
        assert len(gh.statuses) == 2
        assert gh.statuses[-1][1]["updated_at"] == "2026-11-26T09:50:00Z"
        assert CONFLICT in gh.last["description"]

    def test_main_moving_into_conflict_is_reported_before_any_review(self, gh, lin):
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        self._conflict(gh)
        gh.main_at = "2026-11-26T09:42:21Z"
        gh.now = "2026-11-26T09:42:50Z"
        _run(gh, lin, "--sweep")
        assert CONFLICT in gh.last["description"]

    def test_conflicted_pr_failing_for_another_reason_is_not_rechecked_again(
        self, gh, lin
    ):
        """No loop: a Blocked ticket's message never names the conflict."""
        lin.issues["AFX-1"].state = "Blocked"
        _run(gh, lin, "--pr", "7")
        self._conflict(gh)
        gh.main_at = "2026-11-26T09:42:21Z"
        gh.now = "2026-11-26T09:45:00Z"
        _run(gh, lin, "--sweep")
        assert len(gh.statuses) == 2 and "Blocked" in gh.last["description"]
        gh.now = "2026-11-26T09:50:00Z"
        _run(gh, lin, "--sweep")
        _run(gh, lin, "--sweep")
        assert len(gh.statuses) == 2

    def test_conflict_already_reported_and_no_new_review_is_left(self, gh, lin):
        gh.review(7, "widarecu", "APPROVED")
        self._conflict(gh)
        gh.now = "2026-11-26T09:43:00Z"
        _run(gh, lin, "--pr", "7")
        lin.calls.clear()
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 1
        assert lin.calls == []

    def test_clean_pr_with_current_status_is_left(self, gh, lin):
        lin.add("AFX-1", "In Review")
        _run(gh, lin, "--pr", "7")
        before = len(gh.calls)
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 1
        assert not any("/reviews" in path for _, path in gh.calls[before:])

    def test_pass_written_before_every_pr_needed_review_is_rechecked(self, gh, lin):
        lin.add("AFX-1", "In Review")
        gh.reviews[7].clear()
        gh.statuses.append(
            (
                HEAD,
                {
                    "context": pp.CONTEXT,
                    "state": "success",
                    "description": "AFX-1 is In Review",
                    "created_at": gh.now,
                    "updated_at": gh.now,
                },
            )
        )
        assert _run(gh, lin, "--sweep") == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert gh.last["description"] == f"independent review pending on {HEAD[:7]}"

    def test_pass_names_the_approval_and_is_left_by_the_sweep(self, gh, lin):
        lin.add("AFX-1", "In Review")
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_OK
        assert gh.last["description"] == (
            f"AFX-1 is In Review; independent review approved {HEAD[:7]}"
        )
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 1

    def test_money_path_waiting_pr_with_newer_review_is_rechecked(self, gh, lin):
        gh.now = "2026-11-26T09:40:00Z"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert pp.MONEY_PATH_WAIT_PHRASE in gh.last["description"]
        gh.now = "2026-11-26T09:42:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 1
        gh.now = "2026-11-26T09:43:00Z"
        gh.review(7, "widarecu", "APPROVED")
        gh.now = "2026-11-26T09:45:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 2
        assert gh.last["state"] == "success"

    def test_conflict_status_cleared_without_a_push_is_rechecked(self, gh, lin):
        self._conflict(gh)
        _run(gh, lin, "--pr", "7")
        gh.pulls[7].update(mergeable=True, mergeable_state="blocked")
        _run(gh, lin, "--sweep")
        assert len(gh.statuses) == 2
        assert "needs @widarecu's approval" in gh.last["description"]

    def test_pr_never_checked_is_checked(self, gh, lin):
        _run(gh, lin, "--sweep")
        assert len(gh.statuses) == 1

    def test_unknown_mergeability_is_left_for_the_next_sweep(self, gh, lin):
        gh.unsettled[7] = 10
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert gh.statuses == []

    def test_only_open_prs_into_main_are_swept(self, gh, lin):
        gh.add_pr(8, base={"ref": "other"}, head={"sha": "s8"})
        gh.add_pr(9, state="closed", head={"sha": "s9"})
        _run(gh, lin, "--sweep")
        assert [sha for sha, _ in gh.statuses] == [HEAD]

    def test_sweep_can_enable_auto_merge(self, gh, lin, tmp_path):
        """A missed relay on a clean PR: the sweep's pass sets auto-merge."""
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--sweep", output=out) == pp.EXIT_OK
        assert _outputs(out)["pr"] == "7" and _outputs(out)["sha"] == HEAD

    def test_status_unreadable_exits_error(self, gh, lin):
        gh.fail_on = "/status?"
        assert _run(gh, lin, "--sweep") == pp.EXIT_ERROR

    def test_two_prs_cleared_together_both_get_auto_merge(self, gh, lin, tmp_path):
        """One push clears conflicts on PRs 7 and 8: both are enabled, each
        pinned to its own head."""
        lin.add("AFX-2", "In Review")
        gh.add_pr(
            8,
            mergeable=True,
            mergeable_state="blocked",
            title="Fix the other thing",
            head={"ref": "agent/AFX-2-other", "sha": "sha8"},
        )
        gh.review(7, "widarecu", "APPROVED")
        out = tmp_path / "out"
        assert _run(gh, lin, "--sweep", output=out) == pp.EXIT_OK
        assert _outputs(out) == {
            "eligible": "true",
            "pr": "7 8",
            "sha": f"{HEAD} sha8",
            "disable": "",
        }

    def test_one_unreadable_pr_does_not_stop_the_sweep(self, gh, lin, tmp_path, capsys):
        gh.add_pr(8, mergeable=True, mergeable_state="blocked", head={"sha": "sha8"})
        gh.review(7, "widarecu", "APPROVED")
        gh.fail_on = f"/commits/{HEAD}/status"
        out = tmp_path / "out"
        assert _run(gh, lin, "--sweep", output=out) == pp.EXIT_ERROR
        err = capsys.readouterr().err
        assert "#7:" in err
        assert [sha for sha, _ in gh.statuses] == ["sha8"]

    def test_one_pr_failing_its_check_does_not_stop_the_sweep(self, gh, lin, capsys):
        lin.add("AFX-2", "In Review")
        gh.add_pr(
            8,
            mergeable=True,
            mergeable_state="blocked",
            head={"ref": "agent/AFX-2-other", "sha": "sha8"},
        )
        gh.fail_on = "/pulls/7/reviews"
        assert _run(gh, lin, "--sweep") == pp.EXIT_ERROR
        assert "sha8" in [sha for sha, _ in gh.statuses]

    def test_sweep_does_not_wait_for_unknown_mergeability(self, gh, lin):
        gh.unsettled[7] = 10
        _run(gh, lin, "--sweep")
        assert gh.slept == []

    def test_clean_pr_with_review_pending_and_newer_review_is_rechecked(
        self, gh, lin, tmp_path
    ):
        """AFX-194: a missed review relay on a clean pipeline PR is caught by sweep."""
        lin.add("AFX-1", "In Review")
        gh.reviews[7].clear()
        gh.set_files(7, [{"filename": ".github/workflows/ci.yml"}])
        gh.now = "2026-11-26T09:40:00Z"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "independent review pending" in gh.last["description"]

        # Without a newer review, the sweep leaves it alone.
        gh.now = "2026-11-26T09:42:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 1

        # Once a review arrives after the status was written, the sweep re-checks.
        gh.now = "2026-11-26T09:43:00Z"
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        gh.now = "2026-11-26T09:45:00Z"
        out = tmp_path / "out"
        assert _run(gh, lin, "--sweep", output=out) == pp.EXIT_OK
        assert len(gh.statuses) == 2
        assert gh.last["state"] == "success"
        assert _outputs(out)["eligible"] == "true"
        assert _outputs(out)["pr"] == "7"

        # A subsequent sweep does not re-check the passing PR.
        gh.now = "2026-11-26T09:50:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 2

    def test_sweep_reports_reviewer_give_up_then_accepts_human_approval(self, gh, lin):
        lin.add("AFX-1", "In Review")
        gh.reviews[7].clear()
        gh.set_files(7, [{"filename": ".github/workflows/ci.yml"}])
        gh.now = "2026-11-26T09:40:00Z"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert gh.last["description"].startswith(pp.REVIEW_PENDING_PHRASE)

        gh.now = "2026-11-26T09:41:00Z"
        gh.review(
            7,
            pp.DEFAULT_REVIEWER.upper(),
            "COMMENTED",
            kind="Bot",
            body="Pipeline review gave up on PR #7. Wilson can approve this commit instead.",
        )
        gh.now = "2026-11-26T09:45:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_FAILED
        assert gh.last["state"] == "failure"
        assert gh.last["description"] == (
            f"independent reviewer gave up on {HEAD[:7]} (out of attempts): "
            "@widarecu can approve this commit"
        )

        gh.now = "2026-11-26T09:46:00Z"
        gh.review(7, "widarecu", "APPROVED")
        gh.now = "2026-11-26T09:50:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert gh.last["state"] == "success"

    def test_clean_pr_with_changes_requested_and_newer_human_approval_is_rechecked(
        self, gh, lin
    ):
        lin.add("AFX-1", "In Review")
        gh.reviews[7].clear()
        gh.set_files(7, [{"filename": ".github/workflows/ci.yml"}])
        gh.now = "2026-11-26T09:40:00Z"
        gh.review(7, pp.DEFAULT_REVIEWER, "CHANGES_REQUESTED", kind="Bot")
        gh.now = "2026-11-26T09:41:00Z"
        assert _run(gh, lin, "--pr", "7") == pp.EXIT_FAILED
        assert "independent review requested changes" in gh.last["description"]

        gh.now = "2026-11-26T09:44:00Z"
        gh.review(7, "widarecu", "APPROVED", kind="User")
        gh.now = "2026-11-26T09:45:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 2
        assert gh.last["state"] == "success"

    def test_long_truncated_multi_reason_status_keeps_review_prefix_for_sweep(
        self, gh, lin
    ):
        """Prefix stays intact under GitHub's 140-char status cap so sweep still matches."""
        lin.add("AFX-1", "In Review")
        gh.reviews[7].clear()
        gh.set_files(7, [{"filename": ".github/workflows/ci.yml"}])
        gh.now = "2026-11-26T09:40:00Z"
        long_desc = (
            f"{pp.REVIEW_PENDING_PHRASE} on {HEAD[:7]} (pipeline paths changed); "
            + "additional detail " * 10
        )
        assert len(long_desc) > 140
        pp.GitHub("tok", REPO, opener=gh.opener).set_status(HEAD, "failure", long_desc)
        assert len(gh.last["description"]) == 140
        assert gh.last["description"].startswith(pp.REVIEW_PENDING_PHRASE)

        gh.now = "2026-11-26T09:43:00Z"
        gh.review(7, pp.DEFAULT_REVIEWER, "APPROVED", kind="Bot")
        gh.now = "2026-11-26T09:45:00Z"
        assert _run(gh, lin, "--sweep") == pp.EXIT_OK
        assert len(gh.statuses) == 2
        assert gh.last["state"] == "success"


@pytest.mark.parametrize(
    "text",
    ["AFX-12_x AFX-13", "fooAFX-12 AFX-7", "afx-012", "AFX-12a", "x/AFX-3-y AFX-5_"],
)
def test_reviewer_and_deploy_sync_find_the_same_tickets(text):
    from agentfx.integrations import deploy_sync

    found = deploy_sync._afx_ids(text)
    assert sorted(found, key=lambda i: int(i[4:])) == pp.ticket_ids(text)
