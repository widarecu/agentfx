"""Regression tests for the instrument seeder."""

import importlib.util
import logging
import sys
import time
from pathlib import Path

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentfx.adapters import oanda


def _load_seeder(monkeypatch):
    script = Path(__file__).resolve().parents[3] / "scripts" / "seed_instruments.py"
    spec = importlib.util.spec_from_file_location("seed_instruments", script)
    assert spec is not None and spec.loader is not None
    seeder = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec.loader.exec_module(seeder)
    return seeder


def test_startup_banner_does_not_log_database_credentials(monkeypatch, caplog):
    seeder = _load_seeder(monkeypatch)
    script = Path(seeder.__file__)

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


STORED = (0.01, -0.02, 1.5)


class _Clock:
    """Stands in for `time`, so waiting costs no real time but is measured."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


@pytest.fixture
def seeder(monkeypatch, tmp_path):
    seeder = _load_seeder(monkeypatch)
    engine = create_engine(f"sqlite:///{tmp_path / 'seed.sqlite'}")
    monkeypatch.setattr(seeder, "engine", engine)
    monkeypatch.setattr(seeder, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(seeder.settings, "OANDA_API_KEY", "key")
    monkeypatch.setattr(seeder.settings, "OANDA_ACCOUNT_ID", "account")
    monkeypatch.setattr(oanda, "oanda_api_key", lambda: "key")
    monkeypatch.setattr(oanda, "oanda_account_id", lambda: "account")
    monkeypatch.setattr(sys, "argv", ["seed_instruments.py"])
    seeder.seed_instruments()
    with seeder.SessionLocal() as db:
        for row in db.query(seeder.Instrument):
            row.financing_long_rate, row.financing_short_rate = STORED[:2]
            row.typical_spread_pips = STORED[2]
        db.commit()
    yield seeder
    engine.dispose()


def _stored(seeder):
    with seeder.SessionLocal() as db:
        return {
            row.symbol: (
                row.financing_long_rate,
                row.financing_short_rate,
                row.typical_spread_pips,
            )
            for row in db.query(seeder.Instrument)
        }


def _fake_oanda(monkeypatch, handler):
    calls = []

    def request(session, method, url, params=None, timeout=None, **kwargs):
        assert session.headers["Authorization"] == "Bearer key"
        calls.append(url)
        return handler(len(calls), url, params, timeout)

    monkeypatch.setattr(requests.Session, "request", request)
    return calls


def _response(status, body=b'{"errorMessage": "Insufficient authorization."}'):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


def _success(url):
    if url.endswith("/pricing"):
        return _response(
            200,
            b'{"prices": [{"bids": [{"price": "1.1"}], "asks": [{"price": "1.1"}]}]}',
        )
    return _response(
        200,
        b'{"instruments": [{"financing": {"longRate": "0.03", "shortRate": "0.04"}}]}',
    )


def _run(seeder, clock, caplog):
    started = clock.now
    with caplog.at_level(logging.WARNING):
        assert seeder.main() == 0
    assert clock.now - started < 30
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_key_gives_up_at_once_with_one_warning(
    seeder, clock, caplog, monkeypatch, status
):
    calls = _fake_oanda(monkeypatch, lambda *_: _response(status))
    before = _stored(seeder)

    warnings = _run(seeder, clock, caplog)

    assert len(calls) == 1
    assert len(warnings) == 1
    assert f"OANDA rejected the API key (HTTP {status})" in warnings[0]
    assert _stored(seeder) == before


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError,
        requests.exceptions.ConnectTimeout,
        requests.exceptions.ReadTimeout,
    ],
)
def test_unreachable_oanda_keeps_stored_values(
    seeder, clock, caplog, monkeypatch, error
):
    def handler(number, url, params, timeout):
        clock.sleep(timeout)
        raise error("no route")

    calls = _fake_oanda(monkeypatch, handler)
    before = _stored(seeder)

    warnings = _run(seeder, clock, caplog)

    assert len(calls) == 1
    assert len(warnings) == 1
    assert f"OANDA is unreachable ({error.__name__})" in warnings[0]
    assert _stored(seeder) == before


def test_server_errors_are_bounded_and_keep_stored_values(
    seeder, clock, caplog, monkeypatch
):
    _fake_oanda(monkeypatch, lambda *_: _response(503))
    before = _stored(seeder)

    _run(seeder, clock, caplog)

    assert _stored(seeder) == before


@pytest.mark.parametrize("seconds_per_call", [2.5, 4.9])
def test_slow_oanda_is_cut_off_and_keeps_what_it_fetched(
    seeder, clock, caplog, monkeypatch, seconds_per_call
):
    def handler(number, url, params, timeout):
        clock.sleep(min(seconds_per_call, timeout))
        if timeout < seconds_per_call:
            raise requests.exceptions.ReadTimeout("slow")
        return _success(url)

    _fake_oanda(monkeypatch, handler)

    warnings = _run(seeder, clock, caplog)

    assert len([w for w in warnings if "Stopping the OANDA refresh" in w]) == 1
    rows = _stored(seeder)
    assert rows["EUR_USD"][:2] == (0.03, 0.04)
    assert rows["USD_CAD"][2] == STORED[2]


def test_healthy_oanda_refreshes_every_pair(seeder, clock, caplog, monkeypatch):
    calls = _fake_oanda(monkeypatch, lambda number, url, *_: _success(url))

    assert _run(seeder, clock, caplog) == []

    assert len(calls) == 12
    assert set(_stored(seeder).values()) == {(0.03, 0.04, 0.0)}
