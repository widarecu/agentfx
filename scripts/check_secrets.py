#!/usr/bin/env python3
"""Scan tracked working-tree files for credential formats without printing values."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN_RULES = {
    "OANDA token": re.compile(
        rb"(?<![A-Za-z0-9-])[0-9a-fA-F]{32}-[0-9a-fA-F]{32}(?![A-Za-z0-9-])"
    ),
    "GitHub token": re.compile(
        rb"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{40,255})(?![A-Za-z0-9_])"
    ),
    "Linear API key": re.compile(
        rb"(?<![A-Za-z0-9_])lin_api_[A-Za-z0-9]{30,}(?![A-Za-z0-9_])"
    ),
    "Anthropic or OpenAI API key": re.compile(
        rb"(?<![A-Za-z0-9_-])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
    ),
    "SendGrid API key": re.compile(
        rb"(?<![A-Za-z0-9_-])SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    ),
}
PRIVATE_KEY = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[ \t]*(?:\r?\n|(?:\\r)?\\n)[A-Za-z0-9+/]{32,}"
)

# Exact hashes of synthetic GitHub fixtures used by the token-handling tests.
# Even in these files, any other matching value still fails.
GITHUB_FIXTURE_HASHES = {
    "tests/unit/agents/fleet/test_github_app.py": frozenset(
        {
            "a1ac252e3356bd3393b4506a6b1eb7c348a7606430e07e0b9359dd9f4cec9d26",
            "ba7433814fc724a83dde0ef8219bf8772ad4b803e5e5352afb0be8df4a9d9319",
        }
    ),
    "tests/unit/agents/fleet/test_pe_workspace.py": frozenset(
        {
            "03aafb028d538b06c4341bf8cf2a692a3c6d1f36e34e0e0b376f407c6117a246",
            "06c09148d41f5c57bf06686fbfb81661f74ac2e8e0f9a1adb9428090982625de",
            "35ce9e5b9a037f15a324bde535c4c5bebf5e0cf2c0180d4a83dfa68b5a881bce",
            "5669d8f4a829bb9e90453607657a55ce8c1ea26388575777b321667cd6c66214",
        }
    ),
}


def scan(path: str, data: bytes) -> list[tuple[int, str]]:
    findings = []
    for line_number, line in enumerate(data.split(b"\n"), 1):
        for name, pattern in TOKEN_RULES.items():
            allowed = (
                GITHUB_FIXTURE_HASHES.get(path, ()) if name == "GitHub token" else ()
            )
            if any(
                hashlib.sha256(m[0]).hexdigest() not in allowed
                for m in pattern.finditer(line)
            ):
                findings.append((line_number, name))
    findings.extend(
        (data.count(b"\n", 0, match.start()) + 1, "PEM private key")
        for match in PRIVATE_KEY.finditer(data)
    )
    return sorted(findings)


def main(root: Path = REPO_ROOT) -> int:
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "-z"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if tracked.returncode:
        print("Credential scan could not list tracked files.", file=sys.stderr)
        return 1

    failed = False
    for entry in dict.fromkeys(tracked.stdout.split(b"\0")):
        if not entry:
            continue
        name = os.fsdecode(entry)
        path = root / name
        safe_entry = entry
        for pattern in TOKEN_RULES.values():
            safe_entry = pattern.sub(b"[redacted]", safe_entry)
        safe_name = ascii(os.fsdecode(safe_entry))
        try:
            data = (
                os.fsencode(os.readlink(path))
                if path.is_symlink()
                else path.read_bytes()
            )
        except FileNotFoundError:
            continue  # A tracked file may be deleted before the deletion is staged.
        except OSError:
            print(f"{safe_name}: could not scan tracked file.", file=sys.stderr)
            failed = True
            continue
        for line, rule in scan(name, data):
            print(
                f"{safe_name}:{line}: possible {rule}; use an environment variable instead.",
                file=sys.stderr,
            )
            failed = True

    if not failed:
        print("Credential scan passed.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
