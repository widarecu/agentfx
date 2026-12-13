from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from agentfx.api.core import agent_auth
from agentfx.api.core.security import create_access_token
from agentfx.api.main import app
from agentfx.api.models import (
    AgentDecision,
    DecisionLog,
    EvidenceCall,
    Order,
    PaperEquitySnapshot,
    Run,
    RunEnvironment,
    RunStatus,
    Trade,
    User,
    UserOandaCredentials,
)
from agentfx.api.models.user_credentials import OandaEnvironment
from agentfx.api.routers import evidence
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED

PREFIX = "/api/v1/evidence"
HEADER = "X-AFX-Evidence-Key"
PE_KEY = "test-pe-key"
DEVIN_KEY = "test-devin-key"
NOW = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)


@pytest.fixture
def client(monkeypatch, evidence_db):
    monkeypatch.setattr(evidence, "engine", evidence_db.get_bind())
    monkeypatch.setattr(agent_auth, "_limiter", agent_auth.RateLimiter())
    monkeypatch.setattr(agent_auth.settings, "EVIDENCE_KEY_PE", SecretStr(PE_KEY))
    monkeypatch.setattr(agent_auth.settings, "EVIDENCE_KEY_DEVIN", SecretStr(DEVIN_KEY))
    monkeypatch.setattr(
        agent_auth.settings, "EVIDENCE_KEY_CLAUDE_LAPTOP", SecretStr("")
    )
    return TestClient(app)


def test_all_evidence_routes_are_get_only():
    routes = {
        route.path: route.methods
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith(PREFIX)
    }
    assert routes == {
        f"{PREFIX}{path}": {"GET"}
        for path in (
            "/whoami",
            "/revalidation",
            "/runs",
            "/runs/{run_id}",
            "/runs/{run_id}/trades",
            "/trades/{trade_id}",
            "/runs/{run_id}/orders",
            "/runs/{run_id}/equity",
            "/runs/{run_id}/decisions",
        )
    }


@pytest.mark.parametrize(
    "query", ["apply=true", "genome_ids=--apply", "genome_ids=x&apply=false"]
)
def test_revalidation_refuses_apply(client, monkeypatch, query):
    def never_called(*args):
        pytest.fail("invalid input reached the replay")

    monkeypatch.setattr(evidence.evidence.EvidenceQueries, "revalidation", never_called)
    response = client.get(f"{PREFIX}/revalidation?{query}", headers={HEADER: DEVIN_KEY})
    assert response.status_code == 422


def test_revalidation_stream_requires_evidence_key_and_accepts_ids(client, monkeypatch):
    def replay(self, genome_ids):
        assert genome_ids == ["first", "second"]
        yield "Dry run: complete\n"

    monkeypatch.setattr(evidence.evidence.EvidenceQueries, "revalidation", replay)
    route = f"{PREFIX}/revalidation?genome_ids=first&genome_ids=second"
    assert client.get(route).status_code == 401
    response = client.get(route, headers={HEADER: DEVIN_KEY})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.text == "Dry run: complete\n"


def test_key_identity_is_separate_from_portal_login(client, evidence_db, monkeypatch):
    portal_token = create_access_token({"sub": "portal@example.test"})
    refused = [
        {},
        {HEADER: ""},
        {HEADER: "unknown-test-key"},
        {"Authorization": f"Bearer {portal_token}"},
        {HEADER: portal_token},
        {HEADER: "disabled-laptop-key"},
    ]
    for headers in refused:
        response = client.get(f"{PREFIX}/whoami", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid evidence key."}

    monkeypatch.setattr(
        agent_auth.settings, "EVIDENCE_KEY_CLAUDE_LAPTOP", SecretStr("test-laptop-key")
    )
    for key, name in (
        (PE_KEY, "pe"),
        (DEVIN_KEY, "devin"),
        ("test-laptop-key", "claude-laptop"),
    ):
        response = client.get(
            f"{PREFIX}/whoami?agent=qa", headers={HEADER: key, "X-Agent": "qa"}
        )
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["agent"] == name
        assert response.json()["items"] == [{"agent": name}]

    for headers in ({HEADER: PE_KEY}, {"Authorization": f"Bearer {PE_KEY}"}):
        assert client.get("/api/v1/me", headers=headers).status_code == 401

    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert [(call.agent, call.result) for call in calls] == [
        *(("unknown", "refused") for _ in refused),
        ("pe", "ok"),
        ("devin", "ok"),
        ("claude-laptop", "ok"),
    ]
    assert all(call.question["endpoint"] == "whoami" for call in calls)
    assert all(call.question["filters"] == {} and call.created_at for call in calls)


def test_per_key_rate_limit_is_shared_by_routes_and_audits_refusals(
    client, evidence_db
):
    for _ in range(60):
        assert (
            client.get(f"{PREFIX}/whoami", headers={HEADER: PE_KEY}).status_code == 200
        )

    limited = client.get(f"{PREFIX}/runs", headers={HEADER: PE_KEY})
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert PE_KEY not in limited.text
    assert client.get(f"{PREFIX}/runs", headers={HEADER: DEVIN_KEY}).status_code == 200

    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert len(calls) == 62
    assert (calls[60].agent, calls[60].result) == ("unknown", "refused")
    assert calls[60].question == {"endpoint": "runs", "filters": {}}
    assert (calls[61].agent, calls[61].result) == ("devin", "ok")


def test_validation_and_missing_targets_are_audited_once(client, evidence_db):
    for path in (
        "/runs?limit=201",
        "/runs/r1/trades?from=invalid-date",
        "/runs/r1/equity?from=2026-01-01&to=2026-04-02",
        "/runs?cursor=invalid",
        "/runs/r1/decisions?source=invalid",
    ):
        response = client.get(f"{PREFIX}{path}", headers={HEADER: PE_KEY})
        assert response.status_code == 422
        assert PE_KEY not in response.text

    assert client.get(f"{PREFIX}/runs?limit=201").status_code == 401
    missing = client.get(f"{PREFIX}/runs/missing", headers={HEADER: PE_KEY})
    assert missing.status_code == 200
    assert missing.json()["items"] == []
    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert [(call.agent, call.result) for call in calls] == [
        *([("pe", "refused")] * 5),
        ("unknown", "refused"),
        ("pe", "not_found"),
    ]
    assert all(call.question["filters"] == {} for call in calls)
    assert calls[-1].run_id == "missing"


@pytest.mark.parametrize("authenticated", [False, True])
def test_refusal_flood_stops_writing_without_blocking_other_agents(
    client, evidence_db, authenticated
):
    if authenticated:
        for _ in range(60):
            assert (
                client.get(f"{PREFIX}/whoami", headers={HEADER: PE_KEY}).status_code
                == 200
            )

    for attempt in range(65):
        headers = {
            "X-Forwarded-For": f"192.0.2.{attempt + 1}",
            HEADER: PE_KEY if authenticated else f"invalid-key-{attempt}",
        }
        if not authenticated and attempt % 2 == 0:
            del headers[HEADER]
        response = client.get(f"{PREFIX}/runs", headers=headers)
        assert response.status_code == (429 if authenticated or attempt >= 60 else 401)

    assert (
        client.get(f"{PREFIX}/whoami", headers={HEADER: DEVIN_KEY}).status_code == 200
    )
    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert len(calls) == (121 if authenticated else 61)
    assert [(call.agent, call.result) for call in calls[-61:]] == [
        *([("unknown", "refused")] * 60),
        ("devin", "ok"),
    ]


def test_every_evidence_response_omits_seeded_secrets(client, evidence_db):
    email = "private-email@example.test"
    password_hash = "PRIVATE_PASSWORD_HASH"
    account_id = "PRIVATE_ACCOUNT_ID"
    credential = b"PRIVATE_OANDA_TOKEN"
    encrypted = Fernet(Fernet.generate_key()).encrypt(credential)
    strategy = MA_CROSSOVER_SEED.model_dump()
    strategy["secret"] = "PRIVATE_STRATEGY_TOKEN"
    evidence_db.add_all(
        [
            User(id=99, email=email, hashed_password=password_hash),
            UserOandaCredentials(
                user_id=99,
                oanda_api_key_encrypted=encrypted,
                oanda_environment=OandaEnvironment.PRACTICE,
            ),
            Run(
                id="r1",
                pair="AUD_USD",
                environment=RunEnvironment.PAPER,
                status=RunStatus.RUNNING,
                user_id=99,
                approved_by_user_id=99,
                oanda_account_id=account_id,
                parameters={
                    "dsl_json": strategy,
                    "secret": email,
                    "granularity": "M30",
                },
            ),
            Trade(
                id="tr_test",
                run_id="r1",
                side="buy",
                quantity=100,
                entry_price=0.66,
                entry_timestamp=NOW,
            ),
            Order(
                id="o1",
                run_id="r1",
                side="buy",
                quantity=100,
                order_type="market",
                status="filled",
                metadata_={"token": "PRIVATE_ORDER_TOKEN"},
            ),
            PaperEquitySnapshot(id="eq1", run_id="r1", timestamp=NOW, balance=5000),
            DecisionLog(
                id="log1",
                agent_type="PAPER_RUNNER",
                action="USER_ORDER_PLACED",
                outputs_json={"paper_run_id": "r1", "secret": "PRIVATE_RUNNER_TOKEN"},
            ),
            AgentDecision(
                id="qa1",
                agent_role="QA",
                action="divergence_report",
                decision_key="r1",
                inputs_json={"run_id": "r1", "secret": "PRIVATE_AGENT_TOKEN"},
                outputs_json={"secret": DEVIN_KEY},
            ),
        ]
    )
    evidence_db.commit()

    paths = {
        "/whoami": [],
        "/runs?pair=audusd&status=RUNNING": ["r1"],
        "/runs/r1": ["r1"],
        "/runs/r1/trades?from=2026-12-04&to=2026-12-05": ["tr_test"],
        "/trades/tr_test": ["tr_test"],
        "/runs/r1/orders": ["o1"],
        "/runs/r1/equity?to=2026-12-05": ["eq1"],
        "/runs/r1/decisions?source=runner": ["log1"],
        "/runs/r1/decisions?source=agents": ["qa1"],
    }
    for path, ids in paths.items():
        response = client.get(f"{PREFIX}{path}", headers={HEADER: PE_KEY})
        assert response.status_code == 200, (path, response.text)
        answer = response.json()
        assert set(answer) == {
            "environment",
            "agent",
            "as_of",
            "items",
            "next_cursor",
            "evidence_ids",
        }
        assert answer["environment"] == "staging"
        assert answer["agent"] == "pe"
        assert len(answer["items"]) == 1
        assert answer["evidence_ids"] == ids
        assert "PRIVATE_" not in response.text
        assert all(
            secret not in response.text
            for secret in (email, encrypted.decode(), PE_KEY, DEVIN_KEY)
        )
        assert all(
            field not in response.text
            for field in ("user_id", "oanda_account_id", "process_pid", "metadata")
        )

    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert len(calls) == len(paths)
    assert all(
        call.agent == "pe" and call.item_count == 1 and call.result == "ok"
        for call in calls
    )
    assert [call.evidence_ids for call in calls] == list(paths.values())
    assert calls[4].run_id == "r1"
