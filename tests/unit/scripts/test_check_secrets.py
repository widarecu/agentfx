"""The credential scan catches synthetic secrets without echoing them."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_secrets.py"
_spec = importlib.util.spec_from_file_location("check_secrets", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_secrets = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_secrets)

_FAKE_OANDA = b"A" * 32 + b"-" + b"0" * 32
_FAKE_GITHUB = b"ghp_" + b"FAKE00" * 6


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        (_FAKE_OANDA, "OANDA token"),
        (_FAKE_GITHUB, "GitHub token"),
        (b"lin_api_" + b"FAKE00" * 5, "Linear API key"),
        (b"sk-ant-" + b"FAKE00" * 5, "Anthropic or OpenAI API key"),
        (b"SG." + b"X" * 22 + b"." + b"Y" * 43, "SendGrid API key"),
        (b"-----BEGIN RSA PRIVATE KEY-----\n" + b"FAKE" * 8, "PEM private key"),
        (rb"-----BEGIN RSA PRIVATE KEY-----\n" + b"FAKE" * 8, "PEM private key"),
        (rb"-----BEGIN RSA PRIVATE KEY-----\r\n" + b"FAKE" * 8, "PEM private key"),
    ],
)
def test_detects_credential_formats(value, rule):
    assert check_secrets.scan("docs/example.md", b"# Example\n" + value) == [(2, rule)]


def test_ignores_env_references_placeholders_and_other_identifiers():
    data = (
        b'OANDA_API_KEY = os.environ["OANDA_API_KEY"]\n'
        b"OANDA_API_KEY=your-practice-key\n"
        b"FINGERPRINT=" + b"b" * 64 + b"\n"
        b"UUID=00000000-0000-0000-0000-000000000000\n"
    )
    assert check_secrets.scan(".env.example", data) == []


@pytest.mark.parametrize("path", check_secrets.GITHUB_FIXTURE_HASHES)
def test_github_fixture_exceptions_do_not_exempt_new_credentials(path):
    data = (_SCRIPT.parents[1] / path).read_bytes()
    assert check_secrets.scan(path, data) == []
    assert check_secrets.scan(path, data + b"\n" + _FAKE_GITHUB)[0][1] == "GitHub token"


def test_scan_reads_tracked_working_tree_and_reports_only_location(tmp_path, capsys):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    tracked = tmp_path / ".tracked notes.md"
    tracked.write_bytes(b"# notes\n")
    git("add", tracked.name)
    (tmp_path / ".env.local").write_bytes(_FAKE_OANDA)

    assert check_secrets.main(tmp_path) == 0
    assert capsys.readouterr().err == ""

    tracked.write_bytes(b"# notes\n" + _FAKE_OANDA)
    assert check_secrets.main(tmp_path) == 1
    output = capsys.readouterr()
    assert "'.tracked notes.md':2: possible OANDA token" in output.err
    assert _FAKE_OANDA.decode() not in output.out + output.err
