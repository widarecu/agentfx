import io
import json
from datetime import UTC, datetime
from time import monotonic
from zipfile import ZipFile

import pytest

from agentfx.integrations import deployment_history as history

_START = datetime(2026, 12, 1, tzinfo=UTC)
_END = datetime(2026, 12, 4, tzinfo=UTC)
_SIGNED = "https://artifacts-test.blob.core.windows.net/upload?sig=synthetic"


class Response:
    def __init__(self, body=b"", *, status=200, location=None):
        self.body = body
        self.status_code = status
        self.headers = {"Location": location}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, *, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start : start + chunk_size]


def result_archive(**fields):
    archive = io.BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("deploy-result.json", json.dumps(fields))
    return archive.getvalue()


def get_page(**options):
    return history.read_page(
        "synthetic",
        **(
            {"start": _START, "end": _END, "page": 1, "offset": 0, "limit": 1} | options
        ),
    )


def test_only_completed_staging_run_artifacts_are_read_and_token_stays_on_api(
    monkeypatch,
):
    runs = [
        {
            "id": 1,
            "status": "completed",
            "event": "workflow_dispatch",
            "created_at": "2026-10-14T12:00:00Z",
            "run_started_at": "2026-12-02T12:00:00Z",
        },
        {
            "id": 2,
            "status": "completed",
            "event": "push",
            "created_at": "2026-12-02T12:00:00Z",
        },
        {"id": 3, "status": "in_progress", "event": "push"},
        {
            "id": 4,
            "status": "completed",
            "event": "push",
            "created_at": "2026-12-03T12:00:00Z",
            "run_started_at": "2026-12-05T12:00:00Z",
        },
    ]

    def get(url, *, headers, params=None, stream, allow_redirects, timeout):
        assert stream and not allow_redirects and timeout
        if url == _SIGNED:
            assert "Authorization" not in headers
            return Response(result_archive(sha="a" * 40, outcome="failure"))
        assert headers["Authorization"] == "Bearer synthetic"
        if url.endswith("/workflows/deploy.yml/runs"):
            assert params == {
                "branch": "main",
                "exclude_pull_requests": "true",
                "created": "2026-09-27T00:00:00Z..2026-12-04T00:00:00Z",
                "per_page": 5,
                "page": 1,
            }
            return Response(json.dumps({"workflow_runs": runs}).encode())
        if url.endswith("/runs/1/artifacts"):
            assert params == {"name": "deploy-result", "per_page": 1}
            return Response(b'{"artifacts":[{"id":7,"expired":false}]}')
        if url.endswith("/runs/2/artifacts"):
            return Response(b'{"artifacts":[]}')
        assert url.endswith("/artifacts/7/zip")
        return Response(status=302, location=_SIGNED)

    monkeypatch.setattr(history.requests, "get", get)
    rows, position, incomplete = get_page()
    assert rows == [(runs[0], {"sha": "a" * 40, "outcome": "failure"})]
    assert position == (1, 1)
    assert not incomplete
    assert get_page(offset=1) == ([], None, True)


def test_deployment_cursor_ignores_runs_older_than_the_creation_lookback(monkeypatch):
    start = datetime(2026, 12, 3, 12, tzinfo=UTC)
    end = datetime(2026, 12, 3, 13, tzinfo=UTC)
    old_runs = [
        {"status": "completed", "event": "push", "created_at": "2026-09-29T11:59:59Z"}
        for _ in range(history.PAGE_SIZE)
    ]

    def read(url, *, params, **_):
        assert url.endswith("/workflows/deploy.yml/runs")
        if params["created"].startswith("<="):
            lower, upper = "", params["created"][2:]
        else:
            lower, upper = params["created"].split("..")
        return json.dumps(
            {
                "workflow_runs": [
                    run for run in old_runs if lower <= run["created_at"] <= upper
                ]
            }
        ).encode()

    monkeypatch.setattr(history, "_read", read)
    assert get_page(start=start, end=end) == ([], None, False)


@pytest.mark.parametrize(
    "target",
    [
        "https://not-github.example/secret",
        "https://artifacts-test.blob.core.windows.net@localhost/secret",
        "http://artifacts-test.blob.core.windows.net/secret",
    ],
)
def test_artifact_download_refuses_untrusted_targets(monkeypatch, target):
    def get(url, **_):
        assert url.startswith("https://api.github.com/")
        return Response(status=302, location=target)

    monkeypatch.setattr(history.requests, "get", get)
    with pytest.raises(history.DeploymentHistoryUnavailable):
        history._result(7, {"Authorization": "Bearer synthetic"}, monotonic() + 1)


def test_body_and_uncompressed_artifact_are_bounded(monkeypatch):
    monkeypatch.setattr(history, "_LIMIT", 1024)
    archive = io.BytesIO()
    with ZipFile(archive, "w", compression=history.zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("deploy-result.json", b" " * 2048)
    monkeypatch.setattr(
        history.requests,
        "get",
        lambda *_args, **_kwargs: Response(status=302, location=_SIGNED),
    )
    monkeypatch.setattr(history, "_read", lambda *_args, **_kwargs: archive.getvalue())
    with pytest.raises(history.DeploymentHistoryUnavailable):
        history._result(7, {}, monotonic() + 1)
