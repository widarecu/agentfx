"""Read the staging deploy workflow's deliberately shaped result artifact."""

import io
import json
import re
import zipfile
from datetime import UTC, datetime, timedelta
from time import monotonic
from urllib.parse import urlsplit

import requests

_ROOT = "https://api.github.com/repos/widarecu/agentfx"
_LIMIT = 64 * 1024
DEPLOY_RETENTION_DAYS = 30
PAGE_SIZE = 5
# GitHub allows reruns for 30 days after the initial run and up to 35 days
# of workflow time (including waiting). Include both in the creation lookback.
_MAX_RUN_START_LAG = timedelta(days=30 + 35)


class DeploymentHistoryUnavailable(RuntimeError):
    """The upstream source could not return a trustworthy answer."""


def run_start_time(run: dict) -> datetime:
    started = datetime.fromisoformat(run.get("run_started_at") or run["created_at"])
    return started.astimezone(UTC) if started.tzinfo else started.replace(tzinfo=UTC)


def _timeout(deadline: float) -> tuple[float, float]:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise DeploymentHistoryUnavailable
    return min(2, remaining / 2), min(3, remaining / 2)


def _read(
    url: str, *, headers: dict, deadline: float, params: dict | None = None
) -> bytes:
    with requests.get(
        url,
        headers=headers,
        params=params,
        stream=True,
        allow_redirects=False,
        timeout=_timeout(deadline),
    ) as response:
        if response.status_code != 200:
            raise DeploymentHistoryUnavailable
        body = bytearray()
        for chunk in response.iter_content(chunk_size=4096):
            body.extend(chunk)
            if len(body) > _LIMIT or monotonic() >= deadline:
                raise DeploymentHistoryUnavailable
        return bytes(body)


def _result(artifact_id: int, headers: dict, deadline: float) -> dict:
    with requests.get(
        f"{_ROOT}/actions/artifacts/{artifact_id}/zip",
        headers=headers,
        stream=True,
        allow_redirects=False,
        timeout=_timeout(deadline),
    ) as response:
        if response.status_code != 302:
            raise DeploymentHistoryUnavailable
        location = response.headers["Location"]
    target = urlsplit(location)
    if (
        target.scheme != "https"
        or target.username is not None
        or target.port not in (None, 443)
        or not target.hostname
        or not target.hostname.endswith(".blob.core.windows.net")
    ):
        raise DeploymentHistoryUnavailable
    # The archive URL is already signed; never forward the repository token.
    archive = _read(location, headers={}, deadline=deadline)
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        info = zipped.getinfo("deploy-result.json")
        if len(zipped.infolist()) != 1 or info.file_size > _LIMIT:
            raise DeploymentHistoryUnavailable
        return json.loads(zipped.read(info))


def read_page(
    token: str, *, start: datetime, end: datetime, page: int, offset: int, limit: int
) -> tuple[list[tuple[dict, dict]], tuple[int, int] | None, bool]:
    """Scan at most one source page per request; missing artifacts mark a gap."""
    if not token:
        raise DeploymentHistoryUnavailable
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    results = []
    incomplete = False
    deadline = monotonic() + 10
    try:
        earliest_created = start - _MAX_RUN_START_LAG
        runs = json.loads(
            _read(
                f"{_ROOT}/actions/workflows/deploy.yml/runs",
                headers=headers,
                deadline=deadline,
                params={
                    "branch": "main",
                    "created": (
                        f"{earliest_created:%Y-%m-%dT%H:%M:%SZ}..{end:%Y-%m-%dT%H:%M:%SZ}"
                    ),
                    "per_page": PAGE_SIZE,
                    "page": page,
                    "exclude_pull_requests": "true",
                },
            )
        )["workflow_runs"]
        if not isinstance(runs, list) or len(runs) > PAGE_SIZE:
            raise DeploymentHistoryUnavailable
        for run in runs[offset:]:
            offset += 1
            if run["status"] != "completed" or run["event"] not in (
                "push",
                "workflow_dispatch",
            ):
                continue
            if not start <= run_start_time(run) <= end:
                continue
            run_id = run["id"]
            if type(run_id) is not int or run_id < 1:
                raise DeploymentHistoryUnavailable
            artifacts = json.loads(
                _read(
                    f"{_ROOT}/actions/runs/{run_id}/artifacts",
                    headers=headers,
                    deadline=deadline,
                    params={"name": "deploy-result", "per_page": 1},
                )
            )["artifacts"]
            if not artifacts or artifacts[0]["expired"]:
                incomplete = True
                continue
            artifact_id = artifacts[0]["id"]
            if type(artifact_id) is not int or artifact_id < 1:
                raise DeploymentHistoryUnavailable
            result = _result(artifact_id, headers, deadline)
            if not re.fullmatch(r"[a-f0-9]{40}", result["sha"]):
                incomplete = True
                continue
            if result["outcome"] == "stale" or (
                result["outcome"] == "success"
                and result["backend"] == "unchanged"
                and result["frontend"] == "unchanged"
            ):
                continue
            if result["outcome"] not in ("success", "failure"):
                incomplete = True
                continue
            results.append((run, result))
            if len(results) == limit:
                break
    except (
        requests.RequestException,
        ValueError,
        OverflowError,
        TypeError,
        KeyError,
        RuntimeError,
        zipfile.BadZipFile,
    ):
        raise DeploymentHistoryUnavailable from None
    next_position = None
    if offset < len(runs):
        next_position = (page, offset)
    elif len(runs) == PAGE_SIZE and page < 1000 // PAGE_SIZE:
        next_position = (page + 1, 0)
    elif len(runs) == PAGE_SIZE:
        incomplete = True
    return results, next_position, incomplete
