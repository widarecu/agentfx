"""The container must reach the web server whatever the instrument seeder does."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[3] / "Dockerfile"
TIME_LIMIT = "timeout -k 5 60 python scripts/seed_instruments.py"


def _start_command() -> str:
    line = next(
        line for line in DOCKERFILE.read_text().splitlines() if line.startswith("CMD ")
    )
    shell, flag, command = json.loads(line.removeprefix("CMD "))
    assert (shell, flag) == ("sh", "-c")
    return command


def _run(tmp_path: Path, command: str, *, alembic: str, seeder: str) -> str:
    for name, body in {
        "alembic": alembic,
        "python": seeder,
        "uvicorn": "echo web-server-started",
    }.items():
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["sh", "-c", command], env=env, capture_output=True, text=True, timeout=30
    ).stdout


def test_seeder_has_a_time_limit_inside_the_health_check_window():
    assert TIME_LIMIT in _start_command()


@pytest.mark.skipif(shutil.which("timeout") is None, reason="needs coreutils timeout")
@pytest.mark.parametrize("seeder", ["exit 0", "exit 1", "exec sleep 20"])
def test_web_server_starts_whatever_the_seeder_does(tmp_path, seeder):
    command = _start_command().replace(TIME_LIMIT, TIME_LIMIT.replace("60", "1"))

    output = _run(tmp_path, command, alembic="exit 0", seeder=seeder)

    assert "web-server-started" in output
    assert ("WARNING" in output) == (seeder != "exit 0")


def test_failed_migration_still_stops_the_start(tmp_path):
    output = _run(tmp_path, _start_command(), alembic="exit 1", seeder="exit 0")

    assert "web-server-started" not in output
