"""Guardrails for pinned runtime dependency bounds in requirements files."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[3]

_LOWER_OPS = {">=", ">", "==", "===", "~="}
_UPPER_OPS = {"<", "<=", "==", "===", "~="}


def _iter_anthropic_requirements() -> list[tuple[Path, Requirement]]:
    matches: list[tuple[Path, Requirement]] = []
    for path in sorted(REPO_ROOT.glob("requirements*.txt")) + sorted(
        REPO_ROOT.glob("requirements*.in")
    ):
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            req = Requirement(line)
            if req.name.lower() == "anthropic":
                matches.append((path, req))
    return matches


@pytest.mark.unit
def test_anthropic_has_lower_and_upper_bounds_in_all_requirements_files() -> None:
    """Every requirements file listing anthropic must pin both lower and upper bounds."""
    entries = _iter_anthropic_requirements()
    assert entries, "Expected anthropic to be listed in at least one requirements file"

    for path, req in entries:
        ops = {spec.operator for spec in req.specifier}
        assert ops & _LOWER_OPS, f"{path.name}: {req} is missing a lower version bound"
        assert ops & _UPPER_OPS, f"{path.name}: {req} is missing an upper version bound"


@pytest.mark.unit
def test_installed_anthropic_matches_requirements_bounds() -> None:
    """The installed anthropic version must satisfy every requirements specifier."""
    installed = Version(importlib.metadata.version("anthropic"))
    entries = _iter_anthropic_requirements()
    assert entries

    for path, req in entries:
        assert installed in req.specifier, (
            f"Installed anthropic {installed} does not satisfy {req} in {path.name}"
        )
