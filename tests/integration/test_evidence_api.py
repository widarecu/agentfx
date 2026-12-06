from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from agentfx.api.core import agent_auth
from agentfx.api.main import app
from agentfx.api.models import (
    Candle,
    DecisionLog,
    EvidenceCall,
    Run,
    RunEnvironment,
    Trade,
)
from agentfx.api.routers import evidence
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED


def test_stop_evidence_is_returned_over_http_from_postgres(test_engine, monkeypatch):
    key = "test-stop-evidence-key"
    monkeypatch.setattr(agent_auth.settings, "EVIDENCE_KEY_PE", SecretStr(key))
    monkeypatch.setattr(agent_auth, "_limiter", agent_auth.RateLimiter())
    monkeypatch.setattr(evidence, "engine", test_engine)

    run_id = f"run_evidence_{uuid4().hex}"
    trade_id = f"tr_{run_id}"
    log_id = uuid4().hex
    entry = datetime(2040, 1, 10, tzinfo=UTC)
    exit_at = entry + timedelta(hours=5)
    spec = MA_CROSSOVER_SEED.model_dump()
    spec["exit"].update(
        stop_pips=9, min_hold_bars=10, max_hold_bars=20, eval_mode="wick"
    )

    with Session(test_engine) as db:
        db.add(
            Run(
                id=run_id,
                pair="AUD_USD",
                environment=RunEnvironment.PAPER,
                parameters={"granularity": "M30", "dsl_json": spec},
            )
        )
        db.flush()
        db.add_all(
            [
                Trade(
                    id=trade_id,
                    run_id=run_id,
                    side="buy",
                    quantity=100,
                    entry_timestamp=entry,
                    exit_timestamp=exit_at,
                    entry_price=0.66174,
                    exit_price=0.65754,
                    exit_reason="stop",
                ),
                DecisionLog(
                    id=log_id,
                    agent_type="PAPER_RUNNER",
                    action="USER_POSITION_CLOSED",
                    created_at=exit_at + timedelta(seconds=1),
                    outputs_json={
                        "paper_run_id": run_id,
                        "closed_trade_count": 1,
                        "close_reason": (
                            "min_hold ended with price 0.65754 already past stop level 0.66084"
                        ),
                    },
                ),
                *(
                    Candle(
                        run_id=run_id,
                        instrument="AUD_USD",
                        timeframe="M30",
                        timestamp=entry + timedelta(minutes=30 * bar),
                        open=0.66,
                        high=0.66,
                        low=0.66,
                        close=0.66,
                    )
                    for bar in range(1, 11)
                ),
            ]
        )
        db.commit()

    try:
        client = TestClient(app)
        response = client.get(
            f"/api/v1/evidence/runs/{run_id}/trades",
            params={
                "exit_reason": "stop",
                "from": entry.isoformat(),
                "to": exit_at.isoformat(),
            },
            headers={"X-AFX-Evidence-Key": key},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        [trade] = body["items"]
        assert trade["trade_id"] == trade_id
        assert trade["configured_stop_pips"] == 9
        assert trade["min_hold_bars"] == 10
        assert trade["bars_held"] == 10
        assert trade["stop_applied"] == "strategy_at_hold_end"
        assert trade["exit_distance_pips"] == pytest.approx(42.0)
        assert body["evidence_ids"] == [trade_id, log_id]
        with Session(test_engine) as db:
            [call] = db.scalars(
                select(EvidenceCall).where(EvidenceCall.run_id == run_id)
            )
            assert (call.agent, call.result, call.item_count) == ("pe", "ok", 1)
            assert call.question == {
                "endpoint": "trades",
                "filters": {
                    "exit_reason": "stop",
                    "from": entry.isoformat(),
                    "to": exit_at.isoformat(),
                    "limit": 50,
                    "cursor": None,
                },
            }
            assert call.evidence_ids == body["evidence_ids"]
    finally:
        with Session(test_engine) as db, db.begin():
            db.execute(delete(EvidenceCall).where(EvidenceCall.run_id == run_id))
            db.execute(delete(DecisionLog).where(DecisionLog.id == log_id))
            db.execute(delete(Candle).where(Candle.run_id == run_id))
            db.execute(delete(Trade).where(Trade.id == trade_id))
            db.execute(delete(Run).where(Run.id == run_id))
