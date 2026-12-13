"""Regression tests for the instrument seeder's startup banner."""

import importlib.util
import logging
import sys
from pathlib import Path


def test_startup_banner_does_not_log_database_credentials(monkeypatch, caplog):
    script = Path(__file__).resolve().parents[3] / "scripts" / "seed_instruments.py"
    spec = importlib.util.spec_from_file_location("seed_instruments", script)
    assert spec is not None and spec.loader is not None
    seeder = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec.loader.exec_module(seeder)

    username = "fixture_user"
    password = "fixture-secret-prefix-and-suffix"
    url = f"postgresql://{username}:{password}@db.example.test:5432/fixtures"
    monkeypatch.setattr(seeder.settings, "DATABASE_URL", url)
    monkeypatch.setattr(
        seeder, "seed_instruments", lambda: {"created": 0, "skipped": 6}
    )
    monkeypatch.setattr(
        sys, "argv", [str(script), "--skip-financing", "--skip-spreads"]
    )

    with caplog.at_level(logging.INFO, logger=seeder.logger.name):
        assert seeder.main() == 0

    assert "AgentFX Instrument Seeder" in caplog.messages
    assert not any(password[:8] in line for line in caplog.messages)
    assert not any(password in line or username in line for line in caplog.messages)
