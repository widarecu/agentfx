"""Paths that require independent review in the delivery pipeline."""

from collections.abc import Iterable, Sequence
import fnmatch
from typing import Any

PIPELINE_PATHS = (
    ".github/",
    ".railway/",
    "Dockerfile",
    "Makefile",
    "docker-compose.staging.yml",
    "requirements*.txt",
    "pyproject.toml",
    "CLAUDE.md",
    ".claude/rules/ci-and-branch-flow.md",
    "planning/runbooks/delivery-pipeline.md",
    "scripts/pr_policy.py",
    "scripts/afx.py",
    "scripts/deploy_staging.py",
    "scripts/railway_deploy.py",
    "scripts/linear/",
    "src/agentfx/__init__.py",
    "src/agentfx/integrations/",
    "src/agentfx/services/agent_orchestrator.py",
    "src/agentfx/agents/fleet/github_app.py",
    "src/agentfx/agents/fleet/linear_pe_queue.py",
    "src/agentfx/agents/fleet/llm.py",
    "src/agentfx/agents/fleet/pe_workspace.py",
    "src/agentfx/agents/fleet/pr_reviewer.py",
    "src/agentfx/api/models/pr_review_run.py",
)
GITHUB_PR_FILE_LIMIT = 3000


def _matches_rule(path: str, rule: str) -> bool:
    if rule.endswith("/"):
        return path.startswith(rule)
    if "*" in rule:
        return path.count("/") == rule.count("/") and fnmatch.fnmatchcase(path, rule)
    return path == rule


def pipeline_files(paths: Iterable[str]) -> list[str]:
    """Return matching paths in order, treating trailing `/` as prefixes and `*` within a segment."""
    return [
        path
        for path in paths
        if any(_matches_rule(path, rule) for rule in PIPELINE_PATHS)
    ]


def files_may_be_truncated(changed_files: object, listed_count: int) -> bool:
    """An unavailable count or GitHub's 3,000-file cap cannot prove completeness."""
    return (
        type(changed_files) is not int
        or changed_files >= GITHUB_PR_FILE_LIMIT
        or changed_files != listed_count
    )


def touches_pipeline(files: Sequence[dict[str, Any]], changed_files: object) -> bool:
    """Require review for pipeline paths, renames away from them, and incomplete lists."""
    if files_may_be_truncated(changed_files, len(files)):
        return True
    paths: list[str] = []
    for file in files:
        filename = file.get("filename")
        previous = file.get("previous_filename")
        if not isinstance(filename, str) or not filename:
            return True
        if previous is not None or file.get("status") == "renamed":
            if not isinstance(previous, str) or not previous:
                return True
            paths.append(previous)
        paths.append(filename)
    return bool(pipeline_files(paths))
