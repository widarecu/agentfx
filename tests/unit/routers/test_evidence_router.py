import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Event
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from agentfx.api.core import agent_auth
from agentfx.api.core.security import create_access_token
from agentfx.api.main import app
from agentfx.api.models import (
    AgentDecision,
    DecisionLog,
    EvidenceCall,
    EvolutionRun,
    Generation,
    Order,
    PaperEquitySnapshot,
    PlatformLogEvent,
    Run,
    RunEnvironment,
    RunStatus,
    StrategyGenome,
    Trade,
    User,
    UserOandaCredentials,
    ValidationAttempt,
    ValidationFold,
)
from agentfx.api.models.evolution import EvolutionRunStatus, GenomeOrigin
from agentfx.api.models.user_credentials import OandaEnvironment
from agentfx.api.routers import evidence
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED
from agentfx.integrations import deployment_history
from agentfx.integrations.revalidation_output import REVALIDATION_HEARTBEAT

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
            "/logs",
            "/deployments",
            "/searches",
            "/searches/{search_id}/candidates",
            "/search-summary",
        )
    }


@pytest.fixture(params=["legacy_decisions", "batched_decisions"])
def search_evidence(evidence_db, request):
    strategy = MA_CROSSOVER_SEED.model_dump(mode="json")
    strategy["entry"]["hidden"] = "PRIVATE_STRATEGY"
    metrics = {
        "sharpe": 0.9,
        "max_drawdown": -0.08,
        "hit_rate": 0.55,
        "n_trades": 350,
        "cagr": 0.18,
        "secret": "PRIVATE_METRICS",
    }
    thresholds = {
        "sharpe_min": 1,
        "max_drawdown": 0.10,
        "hit_rate_min": 0.48,
        "min_trades": 300,
        "min_cagr": 0.15,
    }
    evidence_db.add_all(
        [
            EvolutionRun(
                id="search",
                status=EvolutionRunStatus.COMPLETED,
                instrument="EUR_USD",
                granularity="H1",
                created_at=NOW,
                started_at=NOW,
                completed_at=NOW,
                stop_reason="max_generations",
                process_pid=4332,
                config_json={
                    "effective_data_window_start": "2022-01-01",
                    "effective_data_window_end": "2026-10-01",
                    "population_size": 20,
                    "leverage": 10,
                    "spread_pips": 1.4,
                    "effective_spread_pips": 1.2,
                    "min_cagr_pct": 0.15,
                    "secret": "PRIVATE_CONFIG",
                },
                stop_conditions_json={"max_generations": 20},
            ),
            EvolutionRun(
                id="empty",
                status=EvolutionRunStatus.QUEUED,
                instrument="GBP_USD",
                granularity="H1",
                created_at=NOW,
                config_json=[],
                stop_conditions_json={},
            ),
            EvolutionRun(
                id="import",
                status=EvolutionRunStatus.COMPLETED,
                instrument="EUR_USD",
                granularity="H1",
                created_at=NOW,
                config_json={},
                stop_conditions_json={},
                imported_from_run_id="search",
                imported_from_email="PRIVATE_EMAIL",
            ),
        ]
    )
    evidence_db.add_all(
        [
            Generation(id="gen", run_id="search", index=0),
            Generation(id="duplicate", run_id="import", index=0),
        ]
    )
    for row_id, overrides in (
        (
            "near",
            {
                "validator_passed": False,
                "validation_walk_forward": {
                    "passed": False,
                    "checks": [
                        {
                            "name": "aggregate_oos_gate_b",
                            "passed": False,
                            "metrics": metrics,
                            "thresholds": thresholds,
                        },
                        {
                            "name": "oos_fold_floor",
                            "passed": True,
                            "fold_index": 2,
                            "thresholds": {
                                "cagr_strictly_above": 0,
                                "max_drawdown": 0.10,
                            },
                        },
                    ],
                },
                "validation_dsr": {
                    "threshold": 0.95,
                    "probability": 0.97,
                    "passed": True,
                },
            },
        ),
        (
            "holdout",
            {
                "validator_passed": False,
                "validation_robustness": {
                    "status": "passed",
                    "min_retention": 0.5,
                    "max_drawdown_cap": 0.1,
                    "baseline": {"sharpe": 1.2, "cagr": 0.2},
                    "parameters": [
                        {
                            "variants": [
                                {
                                    "direction": "down",
                                    "status": "passed",
                                    "metrics": {
                                        "cagr": 0.15,
                                        "sharpe": 0.8,
                                        "worst_fold_drawdown": 0.05,
                                    },
                                },
                            ]
                        }
                    ],
                },
                "validation_holdout": {
                    "status": "failed",
                    "thresholds": thresholds,
                    "metrics": {**metrics, "sharpe": 1.1, "cagr": 0.10},
                    "reason": "PRIVATE_HOLDOUT",
                },
            },
        ),
        ("dropped", {"metrics_json": {**metrics, "sharpe": "NaN", "cagr": "Infinity"}}),
        ("compiler", {"metrics_json": {"compiler_error": "PRIVATE_COMPILER"}}),
        ("crashed", {"dsl_json": {"secret": "PRIVATE_INVALID"}}),
        ("not-backtested", {"fitness": None, "metrics_json": None}),
        ("imported-candidate", {"generation_id": "duplicate"}),
    ):
        values = dict(
            id=row_id,
            generation_id="gen",
            origin=GenomeOrigin.MUTATION,
            parent_ids=["genome_previous"],
            dsl_json=strategy,
            metrics_json=metrics,
            fitness=0.5,
            created_at=NOW,
        )
        evidence_db.add(StrategyGenome(**(values | overrides)))
    evidence_db.add_all(
        [
            ValidationFold(
                id="fold",
                genome_id="near",
                fold_index=2,
                is_oos=True,
                fold_start=NOW,
                fold_end=NOW,
                max_drawdown=-0.07,
                cagr=0.05,
                passed_gate_b=True,
            ),
            ValidationAttempt(
                genome_id="near",
                instrument="EUR_USD",
                granularity="H1",
                oos_start=NOW - timedelta(days=1),
                oos_end=NOW,
            ),
            DecisionLog(
                id="selected",
                run_id="search",
                agent_type="validator",
                action="validation_selection",
                outputs_json={"genome_ids": ["near", "holdout", "crashed"]}
                | (
                    {
                        "attempted_ids": ["near", "holdout", "crashed"],
                        "error_ids": ["crashed"],
                    }
                    if request.param == "batched_decisions"
                    else {}
                ),
            ),
            DecisionLog(
                id="before-backtest",
                run_id="search",
                agent_type="ga",
                action="discard_before_backtest",
                outputs_json={"count": 2},
            ),
        ]
    )
    if request.param == "legacy_decisions":
        evidence_db.add(
            DecisionLog(
                id="crash",
                run_id="search",
                agent_type="validator",
                action="validation_error",
                outputs_json={"genome_id": "crashed"},
            )
        )
    evidence_db.commit()


def test_searches_page_filters_settings_and_counts(client, search_evidence):
    headers = {HEADER: PE_KEY}
    path = f"{PREFIX}/searches"
    params = {"from": "2026-12-04", "to": "2026-12-05", "limit": 1}
    first = client.get(path, params=params, headers=headers)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    body = first.json()
    [search] = body["items"]
    assert search["id"] == "search"
    assert body["evidence_ids"] == ["search"]
    assert (search["pair"], search["timeframe"]) == ("EUR_USD", "H1")
    assert (search["population_size"], search["max_generations"]) == (20, 20)
    assert (search["spread_pips"], search["leverage"], search["min_cagr_pct"]) == (
        1.2,
        10,
        0.15,
    )
    assert search["data_window_source"] == "effective"
    assert search["data_window_start"] == "2022-01-01T00:00:00Z"
    assert search["data_window_end"] == "2026-10-01T00:00:00Z"
    assert search["created_at"] == search["started_at"] == search["completed_at"]
    assert search["stop_reason"] == "max_generations"
    assert search["counts"] == {
        "candidates_generated": 8,
        "candidates_backtested": 5,
        "candidates_sent_to_validation": 3,
        "validation_completed": 2,
        "candidates_validated": 0,
    }
    second = client.get(
        path, params=params | {"cursor": body["next_cursor"]}, headers=headers
    )
    assert [item["id"] for item in second.json()["items"]] == ["empty"]
    assert second.json()["next_cursor"] is None
    filtered = client.get(
        path, params=params | {"pair": "eurusd", "status": "completed"}, headers=headers
    )
    assert filtered.json()["items"] == [search]
    assert filtered.json()["next_cursor"] is None
    assert "PRIVATE_" not in first.text + second.text + filtered.text
    assert not {"process_pid", "created_by", "imported_from_email"} & search.keys()


def test_candidate_page_preserves_strategy_lineage_and_check_measurements(
    client, search_evidence
):
    headers = {HEADER: PE_KEY}
    path = f"{PREFIX}/searches/search/candidates"
    first = client.get(path, params={"limit": 1}, headers=headers)
    assert first.status_code == 200
    [near] = first.json()["items"]
    assert near["id"] == "near"
    assert near["strategy"] == MA_CROSSOVER_SEED.model_dump(mode="json")
    assert near["origin"] == "mutation" and near["parent_ids"] == ["genome_previous"]
    assert near["backtest"]["n_trades"] == 350
    assert near["sent_to_validation"] and near["validator_passed"] is False
    samples = {(check["name"], check["metric"]): check for check in near["checks"]}
    sharpe = samples["aggregate_oos_gate_b", "sharpe"]
    assert (sharpe["unit"], sharpe["threshold"], sharpe["value"], sharpe["passed"]) == (
        "ratio",
        1,
        0.9,
        False,
    )
    assert sharpe["margin"] == pytest.approx(-0.1)
    fold = samples["oos_fold_floor", "max_drawdown"]
    assert fold["fold_index"] == 2
    assert (fold["value"], fold["threshold"], fold["comparison"]) == (0.07, 0.1, "<=")
    assert fold["margin"] == pytest.approx(0.03)
    dsr = samples["deflated_sharpe", "probability"]
    assert dsr["passed"] is True and dsr["margin"] == pytest.approx(0.02)
    second = client.get(
        path, params={"cursor": first.json()["next_cursor"]}, headers=headers
    )
    rest = {item["id"]: item for item in second.json()["items"]}
    assert set(rest) == {"holdout", "dropped", "crashed", "compiler"}
    assert (
        rest["dropped"]["drop_reason"]
        == "not_selected_among_top_unique_training_strategies"
    )
    assert rest["dropped"]["sent_to_validation"] is False
    assert rest["dropped"]["backtest"]["sharpe"] is None
    assert rest["dropped"]["backtest"]["cagr"] is None
    assert rest["crashed"]["drop_reason"] == "validator_error"
    assert rest["crashed"]["strategy"] is None
    assert rest["compiler"]["drop_reason"] == "compiler_rejected"
    holdout = rest["holdout"]["checks"]
    assert any(
        check["name"] == "sealed_holdout" and check["passed"] is False
        for check in holdout
    )
    assert any(
        check["name"] == "parameter_robustness"
        and check["direction"] == "down"
        and check["metric"] == "sharpe"
        and check["threshold"] == 0.6
        and check["margin"] == pytest.approx(0.2)
        for check in holdout
    )
    assert "PRIVATE_" not in first.text + second.text


def test_search_summary_counts_failures_once_and_ranks_near_misses(
    client, search_evidence
):
    response = client.get(
        f"{PREFIX}/search-summary?from=2026-12-04&to=2026-12-05",
        headers={HEADER: PE_KEY},
    )
    assert response.status_code == 200
    [summary] = response.json()["items"]
    assert summary["searches"] == 2
    assert summary["counts"]["candidates_backtested"] == 5
    assert summary["stage_failures"] == {
        "discarded_before_backtest": 2,
        "backtest_rejected": 1,
        "not_sent_to_validation": 1,
        "validation_incomplete": 1,
        "validation_rejected": 2,
        "validation_dispatch_unknown": 0,
    }
    assert summary["check_failures"] == [
        {"name": name, "failed": 1, "unavailable": 0}
        for name in ("aggregate_oos_gate_b", "sealed_holdout")
    ]
    near, holdout = summary["closest_candidates"]
    assert (near["id"], holdout["id"]) == ("near", "holdout")
    assert near["distance"] == pytest.approx(0.1)
    assert holdout["distance"] == pytest.approx(1 / 3)
    assert near["checks"] and holdout["checks"]
    assert response.json()["evidence_ids"] == ["search", "near", "holdout"]


def test_search_endpoints_empty_refused_and_missing(
    client, evidence_db, search_evidence
):
    headers = {HEADER: PE_KEY}
    for path in ("/searches", "/searches/search/candidates", "/search-summary"):
        assert client.get(PREFIX + path).status_code == 401
    for path in (
        "/searches?pair=not-a-pair",
        "/searches/search/candidates?cursor=bad",
        "/search-summary?from=2026-01-01&to=2026-06-01",
    ):
        response = client.get(PREFIX + path, headers=headers)
        assert response.status_code == 422
        assert response.headers["cache-control"] == "no-store"
    for search_id in ("missing", "import"):
        response = client.get(
            f"{PREFIX}/searches/{search_id}/candidates", headers=headers
        )
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
    empty = client.get(f"{PREFIX}/searches/empty/candidates", headers=headers)
    assert empty.json()["items"] == []
    summary = client.get(
        f"{PREFIX}/search-summary?from=2020-01-01&to=2020-01-01", headers=headers
    )
    [item] = summary.json()["items"]
    assert item["searches"] == 0 and item["closest_candidates"] == []
    assert all(count == 0 for count in item["counts"].values())
    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    endpoints = ["searches", "candidates", "search_summary"]
    assert [(call.question["endpoint"], call.result) for call in calls] == [
        *((endpoint, "refused") for endpoint in endpoints * 2),
        ("candidates", "not_found"),
        ("candidates", "not_found"),
        ("candidates", "ok"),
        ("search_summary", "ok"),
    ]


def test_search_legacy_verdicts_and_recorded_preselection_stop(client, evidence_db):
    for search_id in ("legacy", "stopped"):
        evidence_db.add(
            EvolutionRun(
                id=search_id,
                status=EvolutionRunStatus.STOPPED,
                instrument="EUR_USD",
                granularity="H1",
                created_at=NOW,
                config_json={},
                stop_conditions_json={},
            )
        )
        evidence_db.add(Generation(id=f"gen-{search_id}", run_id=search_id, index=0))
        for genome_id, verdict in (
            ("unjudged", None),
            ("passed", True),
            ("failed", False),
        ):
            evidence_db.add(
                StrategyGenome(
                    id=f"{search_id}-{genome_id}",
                    generation_id=f"gen-{search_id}",
                    origin=GenomeOrigin.SEED,
                    dsl_json=MA_CROSSOVER_SEED.model_dump(),
                    fitness=float("inf"),
                    validator_passed=verdict,
                    created_at=NOW,
                )
            )
    evidence_db.add(
        DecisionLog(
            id="started",
            run_id="stopped",
            agent_type="orchestrator",
            action="run_started",
            outputs_json={"search_evidence_version": 1},
        )
    )
    evidence_db.commit()
    headers = {HEADER: PE_KEY}
    for search_id, sent, reason in (
        ("legacy", None, "validation_dispatch_not_recorded"),
        ("stopped", False, "search_ended_before_validation_selection"),
    ):
        response = client.get(
            f"{PREFIX}/searches/{search_id}/candidates", headers=headers
        )
        assert response.status_code == 200
        candidates = {row["id"]: row for row in response.json()["items"]}
        unjudged = candidates[f"{search_id}-unjudged"]
        assert unjudged["sent_to_validation"] is sent
        assert unjudged["drop_reason"] == reason
        assert unjudged["backtest"]["fitness"] is None
        assert candidates[f"{search_id}-passed"]["validator_passed"] is True
        assert candidates[f"{search_id}-failed"]["checks"] == []
    response = client.get(
        f"{PREFIX}/search-summary?from=2026-12-04&to=2026-12-05", headers=headers
    )
    [summary] = response.json()["items"]
    assert summary["counts"]["candidates_validated"] == 2
    assert summary["stage_failures"]["not_sent_to_validation"] == 1
    assert summary["stage_failures"]["validation_dispatch_unknown"] == 1
    assert summary["check_failures"] == [
        {"name": "not_recorded", "failed": 2, "unavailable": 0}
    ]
    assert summary["closest_candidates"] == []


@pytest.mark.parametrize("unparsed", [False, True])
def test_search_evidence_recovers_legacy_failures(
    client, evidence_db, search_evidence, unparsed
):
    genome = evidence_db.get(StrategyGenome, "near")
    genome.validation_walk_forward = None
    genome.validation_failures = [
        "Sharpe 1.19 < 1.2",
        "OOS fold 2/4: CAGR -0.5% is not profitable",
        "OOS fold 3/4: Max DD 10.1% > cap 10%",
    ]
    if unparsed:
        genome.validation_failures += ["Unknown historical rejection PRIVATE_LEGACY"]
    evidence_db.commit()
    headers = {HEADER: PE_KEY}
    response = client.get(f"{PREFIX}/searches/search/candidates", headers=headers)
    assert response.status_code == 200
    [candidate] = [item for item in response.json()["items"] if item["id"] == "near"]
    failures = [c for c in candidate["checks"] if c["check_status"] == "failed"]
    assert [c["name"] for c in failures[:3]] == [
        "aggregate_oos_gate_b",
        "oos_fold_floor",
        "oos_fold_floor",
    ]
    for check, metric, unit, comparison, threshold, value, margin, fold in zip(
        failures,
        ("sharpe", "cagr", "max_drawdown"),
        ("ratio", "fraction", "fraction"),
        (">=", ">", "<="),
        (1.2, 0, 0.10),
        (1.19, -0.005, 0.101),
        (-0.01, -0.005, -0.001),
        (None, 2, 3),
    ):
        assert (check["metric"], check["unit"], check["comparison"]) == (
            metric,
            unit,
            comparison,
        )
        assert (check["threshold"], check["value"], check["margin"]) == pytest.approx(
            (threshold, value, margin)
        )
        assert check["passed"] is False
        assert check["fold_number"] == fold
    assert "PRIVATE_LEGACY" not in response.text
    summary_response = client.get(
        f"{PREFIX}/search-summary?from=2026-12-04&to=2026-12-05", headers=headers
    )
    [summary] = summary_response.json()["items"]
    counts = {item["name"]: item["failed"] for item in summary["check_failures"]}
    assert counts["aggregate_oos_gate_b"] == counts["oos_fold_floor"] == 1
    assert "not_recorded" not in counts
    ranked_ids = {item["id"] for item in summary["closest_candidates"]}
    if unparsed:
        assert failures[-1]["name"] == "legacy_validation_failure"
        assert failures[-1]["value"] is None
        assert counts["legacy_validation_failure"] == 1
        assert "near" not in ranked_ids
    else:
        assert len(failures) == 3
        assert "near" in ranked_ids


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


def test_revalidation_caps_batches_and_lists_without_replay(
    client, evidence_db, monkeypatch
):
    def never_called(*args):
        pytest.fail("listing or invalid input started replay")

    monkeypatch.setattr(evidence.evidence.EvidenceQueries, "revalidation", never_called)
    monkeypatch.setattr(
        evidence.evidence, "eligible_genome_ids", lambda db: ["first", "second"]
    )
    route = f"{PREFIX}/revalidation"
    headers = {HEADER: DEVIN_KEY}
    assert client.get(route, headers=headers).json() == {
        "genome_ids": ["first", "second"]
    }
    assert (
        client.get(
            route, params=[("genome_ids", f"id{i}") for i in range(6)], headers=headers
        ).status_code
        == 422
    )
    listing, refusal = evidence_db.scalars(
        select(EvidenceCall).order_by(EvidenceCall.id)
    ).all()
    assert (listing.result, listing.item_count) == ("ok", 2)
    assert refusal.result == "refused"


@pytest.mark.parametrize(
    ("replay", "commands"),
    [
        (False, ("REPEATABLE READ, READ ONLY", "3s")),
        (True, ("READ COMMITTED, READ ONLY", "60s")),
    ],
)
def test_postgres_evidence_session_policy(monkeypatch, replay, commands):
    engine, session = MagicMock(), MagicMock()
    engine.dialect.name = "postgresql"
    context = MagicMock()
    context.__enter__.return_value = session
    monkeypatch.setattr(evidence.evidence, "Session", lambda _: context)
    with evidence.evidence._read_session(engine, replay=replay) as db:
        assert db is session
    assert [str(call.args[0]) for call in session.execute.call_args_list] == [
        f"SET TRANSACTION ISOLATION LEVEL {commands[0]}",
        f"SET LOCAL statement_timeout = '{commands[1]}'",
    ]


def test_revalidation_heartbeat_busy_refusal_and_outcome(
    client, evidence_db, event_loop, monkeypatch
):
    finish = Event()

    def replay(db, genome_ids, *, counts):
        assert genome_ids in (["first"], ["third"])
        assert db.execute(text("PRAGMA query_only")).scalar_one() == 1
        with pytest.raises(OperationalError, match="readonly"):
            db.execute(text("DELETE FROM evidence_calls"))
        if genome_ids == ["first"]:
            assert finish.wait(5), "test did not release replay"
            counts["error"] = 1
        counts["processed"] = 1
        yield "Dry run: complete"

    monkeypatch.setattr(evidence.evidence, "fidelity_lines", replay)
    monkeypatch.setattr(evidence.evidence, "_REVALIDATION_HEARTBEAT_SECONDS", 0.01)
    route = f"{PREFIX}/revalidation"
    headers = {HEADER: DEVIN_KEY}

    async def exercise():
        queries = evidence.evidence.EvidenceQueries(
            evidence_db.get_bind(), agent="devin"
        )
        stream = queries.revalidation(["first"])
        try:
            assert (await anext(stream)).startswith("Read-only")
            assert await anext(stream) == REVALIDATION_HEARTBEAT + "\n"
            busy = client.get(route, params={"genome_ids": "second"}, headers=headers)
            assert "another fidelity run is in progress" in busy.text
            assert "Dry run:" not in busy.text
            refusal = evidence_db.scalars(select(EvidenceCall)).one()
            assert (refusal.result, refusal.item_count) == ("refused", 0)
            assert refusal.question["outcome"] == {"result": "busy", "errors": 0}
            evidence_db.rollback()
        finally:
            finish.set()
        assert [line async for line in stream][-1] == "Dry run: complete\n"

    event_loop.run_until_complete(exercise())
    next_batch = client.get(route, params={"genome_ids": "third"}, headers=headers)
    assert next_batch.headers["x-accel-buffering"] == "no"
    assert next_batch.text.endswith("Dry run: complete\n")
    _, error, success = evidence_db.scalars(
        select(EvidenceCall).order_by(EvidenceCall.id)
    ).all()
    assert (error.result, error.item_count) == ("refused", 1)
    assert error.question["outcome"] == {"result": "error", "errors": 1}
    assert (success.result, success.item_count) == ("ok", 1)
    assert success.question["outcome"] == {"result": "ok", "errors": 0}


def test_logs_filter_and_page_by_time_and_id(client, evidence_db):
    now = datetime.now(UTC) - timedelta(minutes=1)
    start = now - timedelta(minutes=1)
    evidence_db.add_all(
        PlatformLogEvent(
            created_at=at, incomplete=False, level=level, component=name, message=text
        )
        for at, level, name, text in (
            (start - timedelta(seconds=1), logging.ERROR, "api", "literal % crash"),
            (now, logging.WARNING, "api", "LITERAL % match one"),
            (now, logging.ERROR, "api", "literal % match two"),
            (now, logging.ERROR, "api", "literal X not a wildcard match"),
            (now, logging.ERROR, "other", "literal % wrong logger"),
            (now, logging.INFO, "api", "literal % below threshold"),
        )
    )
    evidence_db.commit()
    filters = {
        "from": start.isoformat(),
        "to": now.isoformat(),
        "level": "WARNING",
        "component": "api",
        "text": "literal %",
        "limit": 1,
    }
    url = f"{PREFIX}/logs"
    response = client.get(url, headers={HEADER: PE_KEY}, params=filters)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    first = response.json()
    assert [row["level"] for row in first["items"]] == ["ERROR"]
    assert first["coverage"]["retention_days"] == 2
    assert first["coverage"]["requested_from"] == first["coverage"]["queried_from"]
    assert first["coverage"]["requested_to"] == first["coverage"]["queried_to"]
    assert not first["coverage"]["incomplete"]
    assert first["next_cursor"]
    second = client.get(
        url, headers={HEADER: PE_KEY}, params=filters | {"cursor": first["next_cursor"]}
    ).json()
    assert [row["level"] for row in second["items"]] == ["WARNING"]
    assert first["evidence_ids"] != second["evidence_ids"]
    assert second["next_cursor"] is None
    bad = client.get(
        url,
        headers={HEADER: PE_KEY},
        params=filters | {"cursor": first["next_cursor"], "text": "different filter"},
    )
    assert bad.status_code == 422
    calls = evidence_db.scalars(select(EvidenceCall).order_by(EvidenceCall.id)).all()
    assert [(call.agent, call.result) for call in calls] == [
        ("pe", "ok"),
        ("pe", "ok"),
        ("pe", "refused"),
    ]
    expected_filters = filters.copy()
    expected_filters["text_sha256"] = sha256(
        expected_filters.pop("text").encode()
    ).hexdigest()
    assert calls[0].question == {
        "endpoint": "logs",
        "filters": expected_filters | {"cursor": None},
    }
    assert calls[0].evidence_ids == first["evidence_ids"]


@pytest.mark.parametrize("endpoint", ["logs", "deployments"])
def test_unknown_key_refused_for_staging_diagnostics(client, evidence_db, endpoint):
    denied = client.get(f"{PREFIX}/{endpoint}", headers={HEADER: "made-up-key"})
    assert denied.status_code == 401
    call = evidence_db.scalars(select(EvidenceCall)).one()
    assert (call.agent, call.result, call.question) == (
        "unknown",
        "refused",
        {"endpoint": endpoint, "filters": {}},
    )
    assert "made-up-key" not in denied.text


def test_logs_report_gaps_and_sanitize_rows_at_the_read_boundary(client, evidence_db):
    now = datetime.now(UTC)
    evidence_db.add_all(
        [
            PlatformLogEvent(created_at=now - timedelta(minutes=3), incomplete=True),
            PlatformLogEvent(
                created_at=now - timedelta(minutes=5),
                incomplete=False,
                level=logging.ERROR,
                component="api",
                message="account 001-003-12345678-001 for person@example.test token=abc",
            ),
        ]
    )
    evidence_db.commit()
    response = client.get(
        f"{PREFIX}/logs",
        headers={HEADER: PE_KEY},
        params={"from": (now - timedelta(days=3)).isoformat()},
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 1
    assert body["coverage"]["incomplete"]
    assert body["coverage"]["requested_from"] < body["coverage"]["queried_from"]
    assert body["coverage"]["oldest_available"] == body["items"][0]["timestamp"]
    assert "[redacted]" in body["items"][0]["message"]
    assert all(
        secret not in response.text
        for secret in ("001-003-12345678-001", "person@example.test", "token=abc")
    )


def test_deployments_shape_history_page_and_audit(client, evidence_db, monkeypatch):
    monkeypatch.setattr(
        agent_auth.settings,
        "EVIDENCE_GITHUB_ACTIONS_TOKEN",
        SecretStr("test-actions-token"),
    )
    at = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()

    def read_page(token, *, start, end, page, offset, limit):
        assert token == "test-actions-token"
        failed = offset == 0
        return (
            [
                (
                    {
                        "id": 400 + offset,
                        "run_started_at": at if failed else None,
                        "created_at": at,
                        "run_attempt": 2,
                    },
                    {
                        "sha": "f" * 40,
                        "outcome": "failure" if failed else "success",
                        "backend": "failed" if failed else "deployed",
                        "frontend": "unchanged",
                        "verify": "not-run" if failed else "passed",
                        "backend_detail": "Migration head check failed before deploy: token=hidden",
                        "unknown": "do not pass through",
                    },
                )
            ],
            (1, 1) if failed else None,
            False,
        )

    monkeypatch.setattr(deployment_history, "read_page", read_page)
    url = f"{PREFIX}/deployments"
    headers = {HEADER: DEVIN_KEY}
    response = client.get(url, headers=headers, params={"limit": 1})
    assert response.status_code == 200
    first = response.json()
    assert first["items"] == [
        {
            "id": "deploy_400_2",
            "started_at": at.replace("+00:00", "Z"),
            "commit": "f" * 40,
            "status": "failure",
            "reason": "Migration head check failed before deploy.",
        }
    ]
    assert first["coverage"]["retention_days"] == 30
    assert "token" not in response.text
    second = client.get(
        url, headers=headers, params={"limit": 1, "cursor": first["next_cursor"]}
    ).json()
    assert second["items"][0]["status"] == "success"
    assert second["items"][0]["started_at"] == at.replace("+00:00", "Z")
    assert second["items"][0]["reason"] is None
    assert second["coverage"] == first["coverage"]
    assert second["next_cursor"] is None
    calls = evidence_db.scalars(select(EvidenceCall)).all()
    assert [(call.agent, call.result, call.evidence_ids) for call in calls] == [
        ("devin", "ok", ["deploy_400_2"]),
        ("devin", "ok", ["deploy_401_2"]),
    ]


def test_deployments_without_source_returns_audited_503(
    client, evidence_db, monkeypatch
):
    monkeypatch.setattr(
        agent_auth.settings, "EVIDENCE_GITHUB_ACTIONS_TOKEN", SecretStr("")
    )
    response = client.get(f"{PREFIX}/deployments", headers={HEADER: PE_KEY})
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert evidence_db.scalars(select(EvidenceCall)).one().result == "refused"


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
