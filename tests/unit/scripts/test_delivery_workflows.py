"""Workflow contracts: the `main` PR gate (AFX-119) and Deploy (AFX-121).

Pins what `.github/workflows/ci.yml` must keep doing: report the required
check on every PR into `main`, skip the suite only for docs-only PRs,
fail the required check when any suite job fails, and run E2E only against the
disposable Docker `test` profile. Also pins that the fleet pipeline
(promote, back-merge, legacy Done writer, fleet fast gate) stays removed
after the cutover (AFX-125).
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
_DOCS_ONLY = (
    "needs.changes.result == 'success' && needs.changes.outputs.docs_only == 'true'"
)


def _load(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS / name).read_text())


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare `on:` key as boolean True.
    return workflow.get("on") or workflow[True]


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


@pytest.fixture(scope="module")
def ci() -> dict:
    return _load("ci.yml")


class TestTriggers:
    def test_runs_on_prs_into_main(self, ci):
        assert "main" in _triggers(ci)["pull_request"]["branches"]

    def test_docs_only_prs_still_report_checks(self, ci):
        pr = _triggers(ci)["pull_request"]
        assert "paths-ignore" not in pr and "paths" not in pr

    def test_only_confirmed_docs_only_prs_skip_the_suite(self, ci):
        assert ci["jobs"]["changes"]["if"] == "github.event_name == 'pull_request'"
        for name in ("backend", "frontend", "e2e"):
            job = ci["jobs"][name]
            assert job["needs"] == "changes"
            assert job["if"] == "${{ !cancelled() && !(" + _DOCS_ONLY + ") }}"


@pytest.fixture
def git_repo(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "CI test",
                "GIT_AUTHOR_EMAIL": "ci@example.com",
                "GIT_COMMITTER_NAME": "CI test",
                "GIT_COMMITTER_EMAIL": "ci@example.com",
            },
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init")
    git("commit", "--allow-empty", "-m", "Base")
    return git


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (
            (
                "ROADMAP.md",
                "docs/nested/guide.md",
                "planning/nested/diagram.svg",
                "LICENSE",
                ".gitignore",
                "portal/web/wireframes/sample.html",
            ),
            "docs_only=true\n",
        ),
        ((".claude/hooks/check.sh", "ROADMAP.md"), "docs_only=false\n"),
        ((".github/workflows/ci.yml", "ROADMAP.md"), "docs_only=false\n"),
        (("notes\nscript.py", "ROADMAP.md"), "docs_only=false\n"),
        (("config/linear/templates/finding.md",), "docs_only=false\n"),
        ((".claude/skills/work-issue/SKILL.md",), "docs_only=false\n"),
        (("planning/runbooks/pe-managed-agents-setup.md",), "docs_only=false\n"),
        (("README.md",), "docs_only=false\n"),
        ((), "docs_only=false\n"),
    ],
)
def test_classifier_checks_the_whole_pr(ci, tmp_path, git_repo, paths, expected):
    base = git_repo("rev-parse", "HEAD")
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n")
        git_repo("add", "--", name)
        git_repo("commit", "-m", "Change file")

    result, output = _run_classifier(ci, tmp_path, base, git_repo("rev-parse", "HEAD"))
    assert result.returncode == 0, result.stderr
    assert output == expected


def test_classifier_does_not_report_docs_only_if_diff_fails(ci, tmp_path, git_repo):
    result, output = _run_classifier(
        ci, tmp_path, "missing-base", git_repo("rev-parse", "HEAD")
    )
    assert result.returncode != 0
    assert output is None


def _run_classifier(ci, tmp_path, base, head):
    job = ci["jobs"]["changes"]
    assert job["outputs"]["docs_only"] == "${{ steps.classify.outputs.docs_only }}"
    step = next(step for step in job["steps"] if step.get("id") == "classify")
    assert step["env"]["PR_BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert step["env"]["PR_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    output = tmp_path / "github-output"
    result = subprocess.run(
        [step["shell"], "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PR_BASE": base,
            "PR_HEAD": head,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text() if output.exists() else None


class TestRequiredSuite:
    @pytest.mark.parametrize(
        ("job", "command"),
        [
            ("backend", "ruff check src/ tests/"),
            ("backend", "pytest tests/unit/"),
            ("backend", "pytest tests/integration/"),
            ("frontend", "npm test"),
            ("frontend", "npx tsc --noEmit"),
            ("frontend", "npm run build"),
            ("e2e", "make e2e"),
        ],
    )
    def test_check_is_present(self, ci, job, command):
        assert command in _runs(ci["jobs"][job])

    def test_ci_and_make_lint_share_ruff_format_scope(self, ci):
        def dry_run(target):
            return subprocess.run(
                ["make", "--dry-run", "--no-print-directory", target, "RUFF=ruff"],
                cwd=_WORKFLOWS.parents[1],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

        backend_steps = ci["jobs"]["backend"]["steps"]
        ci_format_step = next(
            step for step in backend_steps if step["name"] == "Lint — ruff format check"
        )
        assert ci_format_step["run"] == "make lint-format RUFF=ruff"

        format_check = dry_run("lint-format").strip()
        assert format_check in dry_run("lint").splitlines()
        command = shlex.split(format_check)
        assert command[:3] == ["ruff", "format", "--check"]
        paths = set(map(Path, command[3:]))
        assert {Path("src"), Path("tests"), Path("scripts")} <= paths
        assert shlex.split(dry_run("format")) == ["ruff", "format", *command[3:]]

    def test_no_failure_is_tolerated(self, ci):
        for name, job in ci["jobs"].items():
            if name == "settings-ui-test-bar":
                continue
            assert not job.get("continue-on-error"), name
            for step in job.get("steps", []):
                assert not step.get("continue-on-error"), (name, step.get("name"))
                assert "|| true" not in step.get("run", ""), (name, step.get("name"))

    def test_required_check_needs_every_job(self, ci):
        gate = ci["jobs"]["ci-required"]
        assert gate["name"] == "CI required"
        assert set(gate["needs"]) == {"changes", "backend", "frontend", "e2e"}
        assert gate["if"] == "always()"
        env = gate["steps"][0]["env"]
        assert env["DOCS_ONLY"] == "${{ " + _DOCS_ONLY + " }}"
        for job in ("backend", "frontend", "e2e"):
            assert env[job.upper()] == "${{ needs." + job + ".result }}"

    @pytest.mark.parametrize(
        ("docs_only", "results", "returncode"),
        [
            ("true", ("skipped", "skipped", "skipped"), 0),
            ("false", ("success", "success", "success"), 0),
            ("false", ("skipped", "success", "success"), 1),
            ("false", ("success", "failure", "success"), 1),
            ("false", ("success", "success", "cancelled"), 1),
            ("true", ("skipped", "failure", "skipped"), 1),
        ],
    )
    def test_required_check_only_accepts_deliberate_skips(
        self, ci, docs_only, results, returncode
    ):
        env = dict(zip(("BACKEND", "FRONTEND", "E2E"), results, strict=True))
        result = subprocess.run(
            ["bash", "-e", "-c", _runs(ci["jobs"]["ci-required"])],
            env={**os.environ, **env, "DOCS_ONLY": docs_only},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == returncode, result.stdout


class TestE2ESafety:
    def test_uses_test_profile_only(self, ci):
        job = ci["jobs"]["e2e"]
        script = _runs(job)
        assert "make e2e" in script
        env = {}
        for step in job["steps"]:
            env.update(step.get("env") or {})
        assert env.get("E2E_PROFILE") == "test"

    def test_never_touches_dev_or_uat(self, ci):
        text = (_WORKFLOWS / "ci.yml").read_text()
        for forbidden in (
            "PROFILE=dev",
            "PROFILE=uat",
            "--profile dev",
            "--profile uat",
        ):
            assert forbidden not in text
        assert "down -v" not in text

    def test_runner_script_refuses_other_profiles(self):
        script = (_WORKFLOWS.parents[1] / "scripts" / "run-e2e-tests.sh").read_text()
        assert 'TARGET_PROFILE="${E2E_PROFILE:-test}"' in script
        assert 'if [ "$TARGET_PROFILE" != "test" ]' in script


_REMOVED_WORKFLOWS = (
    "agent-fleet-ci.yml",
    "agent-fleet-promote.yml",
    "agent-fleet-state-on-promote.yml",
    "main-to-fleet-backmerge.yml",
)
_REMOVED_SCRIPTS = (
    "fleet_promote_pr.py",
    "fleet_state_on_promote.py",
    "backfill_in_staging.py",
)


class TestCutover:
    """AFX-125: one branch, one Done writer, no promote machinery."""

    @pytest.mark.parametrize("name", _REMOVED_WORKFLOWS)
    def test_fleet_workflow_is_gone(self, name):
        assert not (_WORKFLOWS / name).exists()

    @pytest.mark.parametrize("name", _REMOVED_SCRIPTS)
    def test_fleet_script_is_gone(self, name):
        assert not (_WORKFLOWS.parents[1] / "scripts" / name).exists()

    def test_no_workflow_mentions_the_fleet_pipeline(self):
        for path in _WORKFLOWS.glob("*.yml"):
            text = path.read_text()
            assert "feat/agent-fleet" not in text, path.name
            for gone in (*_REMOVED_WORKFLOWS, *_REMOVED_SCRIPTS):
                assert gone not in text, (path.name, gone)

    def test_no_workflow_polls_for_promotes(self):
        for path in _WORKFLOWS.glob("*.yml"):
            if path.name == "delivery-reconcile.yml":
                continue  # the daily reconcile only reports
            if path.name == "pr-policy.yml":
                continue  # the conflict sweep (AFX-162), pinned below
            assert "schedule" not in _triggers(_load(path.name)), path.name

    def test_deploy_sync_is_the_only_done_writer(self):
        for path in _WORKFLOWS.glob("*.yml"):
            wf = _load(path.name)
            if "workflow_run" in _triggers(wf):
                assert "Deploy" not in _triggers(wf)["workflow_run"]["workflows"], (
                    path.name
                )
        sync = _deploy_jobs()["deploy-sync"]
        assert "afx.py deploy-sync run" in _runs(sync)

    def test_oanda_key_only_reaches_reviewed_code(self, ci):
        """AFX-125: PR runs of unreviewed agent code get no practice key."""
        for name, job in ci["jobs"].items():
            for step in job.get("steps", []):
                for key, value in (step.get("env") or {}).items():
                    assert "secrets.OANDA" not in str(value), (name, key)
        assert _triggers(ci)["push"]["branches"] == ["main"]

    def test_money_path_code_needs_wilson(self):
        owners = (_WORKFLOWS.parent / "CODEOWNERS").read_text()
        for path in (
            "/src/agentfx/adapters/oanda.py",
            "/src/agentfx/services/paper_sizing.py",
            "/src/agentfx/api/core/secrets.py",
            "/src/agentfx/core/policy.py",
        ):
            assert f"{path} " in owners or f"{path}\t" in owners, path
            assert (_WORKFLOWS.parents[1] / path.lstrip("/")).exists(), path

    def test_ci_runs_every_pr_into_main(self, ci):
        assert _triggers(ci)["pull_request"]["branches"][0] == "main"
        assert "feat/agent-fleet" not in _triggers(ci)["pull_request"]["branches"]


class TestPrPolicyWorkflow:
    """`pr-policy.yml` + `pr-review-relay.yml` (AFX-120): trusted code only,
    review re-runs, fleet-bot auto-merge, no polling."""

    @pytest.fixture(scope="class")
    def policy(self) -> dict:
        return _load("pr-policy.yml")

    @pytest.fixture(scope="class")
    def relay(self) -> dict:
        return _load("pr-review-relay.yml")

    def test_runs_on_main_prs_and_review_relay(self, policy):
        on = _triggers(policy)
        assert on["pull_request_target"]["branches"] == ["main"]
        assert on["workflow_run"]["workflows"] == ["PR review relay", "CI"]
        assert "auto_merge_enabled" in on["pull_request_target"]["types"]
        assert "review_request_removed" in on["pull_request_target"]["types"]
        assert "pull_request" not in on

    def test_sweeps_on_main_pushes_and_a_short_schedule(self, policy):
        """AFX-162: no review relay runs on a conflicted PR, so pushes to
        `main` and a schedule re-check the PRs whose status is stale."""
        on = _triggers(policy)
        assert on["push"]["branches"] == ["main"]
        assert on["schedule"] == [{"cron": "*/5 * * * *"}]
        job = policy["jobs"]["policy"]
        assert "github.event_name == 'push'" in job["if"]
        assert "github.event_name == 'schedule'" in job["if"]
        run = _runs(job)
        assert "target=(--sweep)" in run
        assert run.index('-n "$PR_NUMBER"') < run.index('-n "$HEAD_SHA"')
        assert run.index('-n "$HEAD_SHA"') < run.index("--sweep")
        assert policy["concurrency"]["group"].endswith("|| 'sweep' }}")
        # A cancelled sweep could leave a passing status with no auto-merge.
        cancel = policy["concurrency"]["cancel-in-progress"]
        assert "github.event_name != 'push'" in cancel
        assert "github.event_name != 'schedule'" in cancel

    def test_relay_reruns_on_every_review_change(self, relay):
        assert set(_triggers(relay)["pull_request_review"]["types"]) == {
            "submitted",
            "edited",
            "dismissed",
        }

    def test_relay_has_no_permissions_or_code(self, relay):
        assert relay["permissions"] == {}
        steps = relay["jobs"]["relay"]["steps"]
        assert not any("uses" in s for s in steps)
        assert "secrets." not in (_WORKFLOWS / "pr-review-relay.yml").read_text()

    def test_never_checks_out_pr_code(self, policy):
        text = (_WORKFLOWS / "pr-policy.yml").read_text()
        assert "pull_request.head" not in text
        assert "workflow_run.head_branch" not in text
        checkouts = [
            s
            for job in policy["jobs"].values()
            for s in job["steps"]
            if "actions/checkout" in s.get("uses", "")
        ]
        assert checkouts and all(
            s["with"]["ref"] == "${{ github.event.repository.default_branch }}"
            and s["with"]["persist-credentials"] is False
            for s in checkouts
        )

    def test_untrusted_values_reach_shell_only_via_env(self, policy):
        for job in policy["jobs"].values():
            assert "${{" not in _runs(job)

    def test_policy_job_has_least_privilege(self, policy):
        assert policy["permissions"] == {}
        assert policy["jobs"]["policy"]["permissions"] == {
            "contents": "read",
            "pull-requests": "read",
            "statuses": "write",
            "checks": "read",
        }
        assert policy["jobs"]["policy"]["environment"] == "pipeline"

    def test_auto_merge_uses_fleet_bot_token(self, policy):
        job = policy["jobs"]["auto-merge"]
        assert job["needs"] == "policy"
        assert "needs.policy.outputs.eligible == 'true'" in job["if"]
        assert "needs.policy.outputs.disable != ''" in job["if"]
        assert job["environment"] == "fleet-bot"
        assert job["permissions"] == {}
        assert any("create-github-app-token" in s.get("uses", "") for s in job["steps"])
        assert "gh pr merge" in _runs(job) and "--auto" in _runs(job)
        merge = job["steps"][-1]
        assert merge["env"]["GH_TOKEN"] == "${{ steps.app-token.outputs.token }}"
        # Every PR in the list is merged with its own pinned head (AFX-162).
        assert '--match-head-commit "${shas[$i]}"' in merge["run"]
        assert 'for i in "${!prs[@]}"' in merge["run"]
        assert "--disable-auto" in merge["run"]
        assert merge["env"]["HEAD_SHA"] == "${{ needs.policy.outputs.sha }}"

    def test_ci_workflow_name_matches_trigger(self):
        assert _load("ci.yml")["name"] == "CI"
        assert "ci-required" in _load("ci.yml")["jobs"]

    def test_codeowners_keep_trading_code_and_itself_only(self):
        """AFX-188: Wilson approves trading code, not pipeline files."""
        owners = (_WORKFLOWS.parent / "CODEOWNERS").read_text()
        owned = [
            line.split()[0]
            for line in owners.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        assert "/.github/CODEOWNERS" in owned
        for path in (
            "/.github/",
            "/scripts/pr_policy.py",
            "/scripts/afx.py",
            "/scripts/deploy_staging.py",
            "/Dockerfile",
        ):
            assert path not in owned, path
        assert not any(p.startswith("/src/agentfx/integrations/") for p in owned)


# ─────────────────────────────────────────────────────────────────────
# Deploy: verified staging deploys (AFX-121)
#
# Every push to main runs (docs-only included), retries accept a SHA,
# components deploy independently, only a verified deploy moves
# `deployed/staging`, and an always-run summary exposes the outcomes.
# ─────────────────────────────────────────────────────────────────────


def _deploy() -> dict:
    return _load("deploy.yml")


def _deploy_triggers() -> dict:
    return _triggers(_deploy())


def _deploy_jobs() -> dict:
    return _deploy()["jobs"]


def _deploy_runs(job: str) -> str:
    return "\n".join(step.get("run", "") for step in _deploy_jobs()[job]["steps"])


def _deploy_needs(job: str) -> list[str]:
    needs = _deploy_jobs()[job].get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def test_every_push_to_main_runs_including_docs_only():
    push = _deploy_triggers()["push"]
    assert push["branches"] == ["main"]
    assert "paths-ignore" not in push and "paths" not in push


def test_manual_dispatch_accepts_a_sha():
    sha = _deploy_triggers()["workflow_dispatch"]["inputs"]["sha"]
    assert sha["required"] is False
    plan = _deploy_jobs()["plan"]["steps"][-1]
    assert plan["env"]["TARGET_SHA"] == "${{ inputs.sha || github.sha }}"
    assert '"$TARGET_SHA"' in plan["run"]  # never interpolated into the script


def test_deploys_are_serialized_without_cancelling_in_flight():
    concurrency = _deploy()["concurrency"]
    assert "${{" not in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_plan_compares_with_the_tag_using_full_history():
    plan = _deploy_jobs()["plan"]
    assert plan["steps"][0]["with"]["fetch-depth"] == 0
    assert "scripts/deploy_staging.py plan" in _deploy_runs("plan")
    assert {"sha", "backend", "frontend", "kind", "base_sha", "stale"} <= set(
        plan["outputs"]
    )


def test_components_deploy_only_when_needed_and_independently():
    for job, component in (
        ("deploy-backend", "backend"),
        ("deploy-frontend", "frontend"),
    ):
        assert _deploy_needs(job) == ["plan"]
        assert _deploy_jobs()[job]["if"] == (
            f"github.ref == 'refs/heads/main' && needs.plan.outputs.{component} == 'true'"
        )
        assert f'guard --sha "$TARGET_SHA" --component {component}' in _deploy_runs(job)
    assert "railway_deploy.py" in _deploy_runs("deploy-backend")
    assert "vercel deploy --prod" in _deploy_runs("deploy-frontend")
    # AFX-129: the build must be told its commit, and the guard must read the
    # live portal's commit; dropping either goes unnoticed until a deploy fails.
    assert '--build-env VITE_SOURCE_SHA="$TARGET_SHA"' in _deploy_runs(
        "deploy-frontend"
    )
    assert '--frontend-url "$FRONTEND_URL"' in _deploy_runs("deploy-frontend")


def test_guard_runs_before_the_deploy_and_backend_stamps_its_sha():
    for job, deploy_marker in (
        ("deploy-backend", 'railway_deploy.py" --service'),
        ("deploy-frontend", "vercel deploy --prod"),
    ):
        runs = [step.get("run", "") for step in _deploy_jobs()[job]["steps"]]
        guard = next(i for i, r in enumerate(runs) if "deploy_staging.py guard" in r)
        deploy = next(i for i, r in enumerate(runs) if deploy_marker in r)
        assert guard < deploy
    assert 'echo "$TARGET_SHA" > src/agentfx/SOURCE_SHA' in _deploy_runs(
        "deploy-backend"
    )


def test_backend_applies_railway_settings_before_deploying():
    steps = _deploy_jobs()["deploy-backend"]["steps"]
    names = [step.get("name", "") for step in steps]
    apply_at = next(
        i
        for i, name in enumerate(names)
        if name.startswith("Apply Railway service settings")
    )
    assert apply_at < names.index("Deploy to Railway")
    apply = steps[apply_at]
    assert "railway config plan --detailed-exit-code" in apply["run"]
    assert "railway config apply --yes" in apply["run"]
    assert "--confirm-destructive" not in apply["run"]
    assert apply["env"]["RAILWAY_TOKEN"] == "${{ secrets.RAILWAY_TOKEN }}"
    node = next(
        step for step in steps if step.get("uses", "").startswith("actions/setup-node")
    )
    assert int(node["with"]["node-version"]) >= 23


def test_verify_runs_after_successful_or_skipped_deploys_only():
    verify = _deploy_jobs()["verify"]
    assert set(_deploy_needs("verify")) == {"plan", "deploy-backend", "deploy-frontend"}
    cond = verify["if"]
    assert "!cancelled()" in cond
    assert "needs.plan.outputs.stale != 'true'" in cond
    for job in ("deploy-backend", "deploy-frontend"):
        assert (
            f"needs.{job}.result == 'success' || needs.{job}.result == 'skipped'"
            in cond
        )
    assert "scripts/deploy_staging.py verify" in _deploy_runs("verify")


def test_only_the_record_job_can_write_and_only_after_verify():
    assert _deploy()["permissions"] == {"contents": "read"}
    writers = [
        name
        for name, job in _deploy_jobs().items()
        if job.get("permissions", {}).get("contents") == "write"
    ]
    # The AFX-122 ticket-sync jobs write only deploy-sync/baseline/* tags.
    assert sorted(writers) == ["deploy-sync", "deploy-sync-record", "record"]
    assert set(_deploy_needs("record")) == {"plan", "verify", "deploy-sync-record"}
    assert "needs.verify.result == 'success'" in _deploy_jobs()["record"]["if"]
    assert "scripts/deploy_staging.py record" in _deploy_runs("record")
    for name in _deploy_jobs():
        if name != "record":
            assert "deploy_staging.py record" not in _deploy_runs(name)


def test_deploy_has_no_e2e_job():
    """E2E runs at PR time (ci.yml, AFX-119); it never gates a deploy."""
    assert "e2e" not in _deploy_jobs()
    assert "e2e" in _load("ci.yml")["jobs"]


def test_summary_always_runs_and_exposes_outcomes():
    summary = _deploy_jobs()["summary"]
    assert summary["if"] == "always()"
    assert set(_deploy_needs("summary")) == {
        "plan",
        "deploy-backend",
        "deploy-frontend",
        "verify",
        "record",
    }
    assert {
        "outcome",
        "backend",
        "frontend",
        "verify",
        "tag",
        "previous_sha",
        "deployed_sha",
    } <= set(summary["outputs"])
    upload = next(s for s in summary["steps"] if "upload-artifact" in s.get("uses", ""))
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == "deploy-result"
    assert upload["with"]["overwrite"] is True  # re-runs replace the result


class TestDeliveryReconcileWorkflow:
    """`delivery-reconcile.yml` (AFX-123): daily + manual, one digest."""

    @pytest.fixture(scope="class")
    def wf(self) -> dict:
        return _load("delivery-reconcile.yml")

    def test_daily_and_manual_only(self, wf):
        on = _triggers(wf)
        assert set(on) == {"schedule", "workflow_dispatch"}
        assert len(on["schedule"]) == 1

    def test_least_privilege(self, wf):
        assert wf["permissions"] == {}
        assert wf["jobs"]["reconcile"]["permissions"] == {
            "contents": "write",
            "pull-requests": "read",
            "statuses": "read",
            "actions": "read",
        }

    def test_runs_reconcile_inert_until_cutover(self, wf):
        job = wf["jobs"]["reconcile"]
        assert "scripts/afx.py reconcile" in _runs(job)
        step = next(s for s in job["steps"] if "afx.py reconcile" in s.get("run", ""))
        assert "|| 'dry-run'" in step["env"]["AFX_DEPLOY_SYNC_MODE"]

    def test_expressions_reach_shell_only_via_env(self, wf):
        assert "${{" not in _runs(wf["jobs"]["reconcile"])

    def test_digest_marker_is_kept(self, wf):
        upload = next(
            s
            for s in wf["jobs"]["reconcile"]["steps"]
            if "upload-artifact" in s.get("uses", "")
        )
        assert upload["with"]["name"] == "reconcile-digest"
        assert upload["with"]["overwrite"] is True
        assert upload["if"] == "always()"


class TestPipelineLinearIdentity:
    """AFX-169: every step that passes LINEAR_API_KEY also passes the
    AgentFX Pipeline app's client ID and secret."""

    @staticmethod
    def _env_steps():
        for path in sorted(_WORKFLOWS.glob("*.yml")):
            jobs = _load(path.name).get("jobs") or {}
            for job_name, job in jobs.items():
                for step in job.get("steps", []):
                    env = step.get("env") or {}
                    if "LINEAR_API_KEY" in env:
                        yield f"{path.name}:{job_name}", env

    def test_all_four_workflows_pass_linear_credentials(self):
        files = {label.split(":")[0] for label, _ in self._env_steps()}
        assert files == {
            "afx-request.yml",
            "pr-policy.yml",
            "deploy.yml",
            "delivery-reconcile.yml",
        }

    def test_every_api_key_step_also_passes_the_pipeline_pair(self):
        for label, env in self._env_steps():
            assert (
                env.get("LINEAR_PIPELINE_CLIENT_ID")
                == "${{ secrets.LINEAR_PIPELINE_CLIENT_ID }}"
            ), label
            assert (
                env.get("LINEAR_PIPELINE_CLIENT_SECRET")
                == "${{ secrets.LINEAR_PIPELINE_CLIENT_SECRET }}"
            ), label


_SECRET_ENVIRONMENTS = {
    "FLEET_BOT_PRIVATE_KEY": "fleet-bot",
    "LINEAR_API_KEY": "pipeline",
    "LINEAR_PIPELINE_CLIENT_ID": "pipeline",
    "LINEAR_PIPELINE_CLIENT_SECRET": "pipeline",
    "RAILWAY_BACKEND_URL": "production",
    "RAILWAY_TOKEN": "production",
    "VERCEL_ORG_ID": "production",
    "VERCEL_PROJECT_ID": "production",
    "VERCEL_TOKEN": "production",
}
_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_SECRET_ACCESS = re.compile(
    r"\bsecrets\b(?:\s*\.\s*(\w+)|\s*\[\s*'(\w+)'\s*\])?", re.IGNORECASE
)
_MAIN_ONLY_IF = "github.ref == 'refs/heads/main'"


def _secret_references(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _secret_references(key)
            if key == "if" and isinstance(child, str) and "${{" not in child:
                child = "${{ " + child + " }}"
            yield from _secret_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _secret_references(child)
    elif isinstance(value, str):
        for expression in _EXPRESSION.findall(value):
            for dot, bracket in _SECRET_ACCESS.findall(expression):
                yield (dot or bracket).upper()


def _job_runs_from_main(events, job):
    if not isinstance(events, dict):
        return False
    for event, config in events.items():
        if event in ("push", "pull_request_target"):
            if not isinstance(config, dict) or config.get("branches") != ["main"]:
                return False
        elif event == "workflow_dispatch":
            condition = job.get("if", "")
            if "||" in condition or _MAIN_ONLY_IF not in condition.split(" && "):
                return False
        elif event not in ("workflow_run", "schedule"):
            return False
    return bool(events)


def _unprotected_secret_reads(workflow):
    outside_jobs = {key: val for key, val in workflow.items() if key != "jobs"}
    for secret in _secret_references(outside_jobs):
        yield f"workflow: {secret or 'bulk or dynamic secrets'} outside a job"

    for name, job in workflow.get("jobs", {}).items():
        if job.get("secrets") == "inherit":
            yield f"{name}: inherited secrets"
        environment = job.get("environment")
        if isinstance(environment, dict):
            environment = environment.get("name")
        for secret in sorted(set(_secret_references(job))):
            expected = _SECRET_ENVIRONMENTS.get(secret)
            if not expected:
                yield f"{name}: unmapped {secret or 'bulk or dynamic secrets'}"
            elif environment != expected:
                yield f"{name}: {secret} requires {expected}"
            elif not _job_runs_from_main(_triggers(workflow), job):
                yield f"{name}: {environment} requires a main ref"


class TestSecretsOnlyFromMain:
    @pytest.mark.parametrize(
        "path",
        sorted([*_WORKFLOWS.glob("*.yml"), *_WORKFLOWS.glob("*.yaml")]),
        ids=lambda path: path.name,
    )
    def test_all_secret_reads_are_protected(self, path):
        assert not list(_unprotected_secret_reads(_load(path.name)))

    @pytest.mark.parametrize(
        ("events", "job", "error"),
        [
            (
                {"push": {"branches": ["main"]}},
                {"env": {"KEY": "${{ secrets['RAILWAY_TOKEN'] }}"}},
                "job: RAILWAY_TOKEN requires production",
            ),
            (
                {"pull_request": {"branches": ["main"]}},
                {"environment": "production", "if": "secrets.RAILWAY_TOKEN != ''"},
                "job: production requires a main ref",
            ),
            (
                {"workflow_dispatch": {}},
                {
                    "environment": "production",
                    "env": {"KEY": "${{ secrets.RAILWAY_TOKEN }}"},
                },
                "job: production requires a main ref",
            ),
            (
                {"schedule": []},
                {"env": {"KEY": "${{ secrets.NEW_CREDENTIAL }}"}},
                "job: unmapped NEW_CREDENTIAL",
            ),
            (
                {"schedule": []},
                {"env": {"KEY": "${{ toJSON(secrets) }}"}},
                "job: unmapped bulk or dynamic secrets",
            ),
            (
                {"schedule": []},
                {"env": {"KEY": "${{ secrets[vars.SECRET_NAME] }}"}},
                "job: unmapped bulk or dynamic secrets",
            ),
            ({"schedule": []}, {"secrets": "inherit"}, "job: inherited secrets"),
        ],
    )
    def test_detects_unprotected_access(self, events, job, error):
        assert list(
            _unprotected_secret_reads({"on": events, "jobs": {"job": job}})
        ) == [error]
