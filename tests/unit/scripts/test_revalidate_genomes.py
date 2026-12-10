import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from agentfx.api import models
from agentfx.api.core.database import Base
from agentfx.api.services.evolution import (
    generate_validation_fold_id,
    holdout_spec_key,
)
from agentfx.api.services.paper import list_approval_queue_for_user
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "revalidate_genomes.py"
_spec = importlib.util.spec_from_file_location("revalidate_genomes", _SCRIPT)
assert _spec is not None and _spec.loader is not None
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)

OLD = datetime(2024, 1, 1, tzinfo=UTC)
START = datetime(2022, 1, 1, tzinfo=UTC)
TRAIN_END = START + timedelta(days=200)
OOS_END = TRAIN_END + timedelta(days=183)
HOLDOUT_END = OOS_END + timedelta(days=183)
GENOMES = ("pass", "queued-fail", "trading-fail", "inactive", "already-failed")
METRICS = {
    "sharpe": 2.0,
    "max_drawdown": -0.04,
    "hit_rate": 0.56,
    "n_trades": 310,
    "cagr": 0.4,
}


@pytest.fixture
def setup(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    writes = []
    calls = []
    spec = MA_CROSSOVER_SEED.model_dump(mode="json")

    def backtest(**kwargs):
        calls.append(kwargs)
        assert kwargs["leverage"] == 30
        assert kwargs["spread_pips"] == 1.25
        assert kwargs["account_balance"] == 9_000
        assert kwargs["require_complete_coverage"] is True
        start, end = kwargs["start"], kwargs["end"]
        if end == OOS_END - timedelta(microseconds=1):
            balance = 9_000
            trades = []
            for day in range((end - start).days + 1):
                pnl = balance * (0.005 + (-1) ** day * 0.01)
                trades.append(
                    {
                        "exit_timestamp": start + timedelta(days=day),
                        "net_pnl_dollars": pnl,
                    }
                )
                balance += pnl
            return {"sizing": {"starting_balance": 9_000}, "trades": trades}
        metrics = dict(METRICS)
        if (
            start == TRAIN_END
            and kwargs["strategy_params"]["spec"]["exit"]["stop_pips"] == 55
        ):
            metrics["cagr"] = -0.01
        return {"metrics": metrics}

    monkeypatch.setattr(job, "run_backtest_from_db", backtest)
    try:
        with Session(engine) as db:
            db.add(
                models.EvolutionRun(
                    id="evolution",
                    instrument="EUR_USD",
                    granularity="H1",
                    created_by=1,
                    config_json={
                        "effective_spread_pips_per_pair": {"EUR_USD": 1.25},
                        "account_balance": 9_000,
                        "leverage": 50,
                        "holdout_window_start": OOS_END.isoformat(),
                        "holdout_window_end": HOLDOUT_END.isoformat(),
                    },
                    stop_conditions_json={},
                )
            )
            db.add(models.Generation(id="gen", run_id="evolution", index=0))
            for genome_id in GENOMES:
                dsl = {**spec, "exit": dict(spec["exit"])}
                if genome_id in {"queued-fail", "trading-fail"}:
                    dsl["exit"]["stop_pips"] = 55
                db.add(
                    models.StrategyGenome(
                        id=genome_id,
                        generation_id="gen",
                        dsl_json=dsl,
                        origin=models.GenomeOrigin.SEED,
                        validator_passed=genome_id != "already-failed",
                        validation_failures=["stale reason"],
                        validation_robustness={"stale": "evidence"},
                    )
                )
                db.add(
                    models.HoldoutEvaluation(
                        genome_id=genome_id,
                        spec_key=holdout_spec_key(dsl),
                        instrument="EUR_USD",
                        granularity="H1",
                        holdout_start=OOS_END,
                        holdout_end=HOLDOUT_END,
                        passed=True,
                    )
                )
                db.add(
                    models.ValidationAttempt(
                        genome_id=genome_id,
                        instrument="EUR_USD",
                        granularity="H1",
                        oos_start=TRAIN_END,
                        oos_end=OOS_END,
                    )
                )
                db.add_all(
                    models.ValidationFold(
                        id=generate_validation_fold_id(genome_id, i),
                        genome_id=genome_id,
                        fold_index=i,
                        fold_start=start,
                        fold_end=end,
                        is_oos=i > 0,
                        sharpe=3.0,
                        passed_gate_b=True,
                        regime_trend="trending",
                        created_at=OLD,
                    )
                    for i, (start, end) in enumerate(
                        ((START, TRAIN_END), (TRAIN_END, OOS_END))
                    )
                )
            for genome_id, status in (
                ("trading-fail", models.RunStatus.RUNNING),
                ("inactive", models.RunStatus.HALTED_MANUAL),
            ):
                db.add(
                    models.Run(
                        id=genome_id,
                        pair="EURUSD",
                        status=status,
                        environment=models.RunEnvironment.PAPER,
                        parameters=spec,
                        user_id=1,
                        strategy_genome_id=genome_id,
                        current_balance=9_012.3,
                    )
                )
            db.commit()

            @event.listens_for(engine, "before_cursor_execute")
            def record_writes(
                conn, cursor, statement, parameters, context, executemany
            ):
                if statement.split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
                    writes.append(statement)

            yield db, writes, calls
    finally:
        engine.dispose()


def _queue(db):
    result = {g.id for g in list_approval_queue_for_user(db, 1).items}
    db.rollback()
    return result


def _rows(db, model):
    snapshot = db.execute(select(model.__table__).order_by(model.id)).all()
    db.rollback()
    return snapshot


def test_apply_replaces_folds_and_verdict_without_touching_paper_runs(setup, capsys):
    db, writes, calls = setup
    initial_runs = _rows(db, models.Run)
    assert _queue(db) == {"pass", "queued-fail"}
    assert job.revalidate(db, apply=True) == 0
    assert _queue(db) == {"pass"}
    assert _rows(db, models.Run) == initial_runs

    passing = db.get(models.StrategyGenome, "pass")
    failed = db.get(models.StrategyGenome, "trading-fail")
    assert passing.validator_passed is True
    assert passing.validation_failures == []
    assert passing.validation_dsr["trial_count"] == len(GENOMES)
    assert passing.validation_robustness["status"] == "passed"
    assert passing.validation_holdout["status"] == "passed"
    assert failed.validator_passed is False
    assert any("OOS fold 1/1" in reason for reason in failed.validation_failures)
    assert failed.validation_robustness is None
    assert failed.validation_folds[1].passed_gate_b is False
    assert failed.validation_folds[1].regime_trend == "trending"
    assert failed.validation_folds[1].created_at > OLD.replace(tzinfo=None)
    assert failed.validation_folds[1].sharpe == METRICS["sharpe"]
    assert db.get(models.StrategyGenome, "inactive").validation_failures == [
        "stale reason"
    ]
    assert db.get(models.StrategyGenome, "already-failed").validation_failures == [
        "stale reason"
    ]
    db.rollback()
    assert (calls[0]["start"], calls[0]["end"]) == (START, TRAIN_END)
    assert (calls[1]["start"], calls[1]["end"]) == (TRAIN_END, OOS_END)
    assert any(
        (call["start"], call["end"])
        == (OOS_END + timedelta(microseconds=1), HOLDOUT_END)
        for call in calls
    )
    output = capsys.readouterr().out
    assert "Apply: 1 pass, 2 fail, 0 skipped, 3 replaced, 0 unchanged." in output
    assert "Failing genomes with running paper runs: trading-fail" in output
    refreshed_folds = _rows(db, models.ValidationFold)
    writes.clear()
    assert job.revalidate(db, apply=True) == 0
    assert not writes
    assert _rows(db, models.ValidationFold) == refreshed_folds
    assert (
        "Apply: 1 pass, 0 fail, 0 skipped, 0 replaced, 1 unchanged."
        in capsys.readouterr().out
    )


def test_dry_run_reports_failures_and_respects_id_filter_without_writing(setup, capsys):
    db, writes, _ = setup
    assert job.revalidate(db, genome_ids=["queued-fail", "inactive"]) == 0
    assert not writes
    assert _queue(db) == {"pass", "queued-fail"}
    output = capsys.readouterr().out
    assert "inactive: not eligible" in output
    assert "queued-fail: PASS -> FAIL | failed rules:" in output
    assert "[queued]" in output
    assert "OOS fold 1/1" in output
    assert "Dry run: 0 pass, 1 fail, 0 skipped, 1 would replace, 0 unchanged." in output


def test_legacy_genome_without_reserved_holdout_fails_without_using_new_data(setup):
    db, _, calls = setup
    run = db.get(models.EvolutionRun, "evolution")
    run.config_json = {
        k: v for k, v in run.config_json.items() if not k.startswith("holdout_")
    }
    db.commit()

    assert job.revalidate(db, apply=True, genome_ids=["pass"]) == 0
    genome = db.get(models.StrategyGenome, "pass")
    assert genome.validator_passed is False
    assert genome.validation_holdout["status"] == "unavailable"
    assert all(call["end"] <= OOS_END for call in calls)


@pytest.mark.parametrize(
    "missing",
    [
        "spec",
        "folds",
        "holdout candles",
        "import inputs",
        "holdout error",
        "spread",
        "candle gap",
    ],
)
def test_missing_replay_input_does_not_replace_a_verdict(
    setup, monkeypatch, capsys, missing
):
    db, writes, _ = setup
    if missing == "spec":
        db.get(models.StrategyGenome, "pass").dsl_json = {}
    elif missing == "folds":
        genome = db.get(models.StrategyGenome, "pass")
        genome.validation_folds.clear()
    elif missing == "import inputs":
        db.get(models.EvolutionRun, "evolution").imported_from_run_id = "other-run"
    elif missing == "spread":
        run = db.get(models.EvolutionRun, "evolution")
        run.config_json = {
            **run.config_json,
            "effective_spread_pips_per_pair": {},
            "effective_spread_pips": None,
        }
    else:
        real_backtest = job.run_backtest_from_db

        def missing_holdout(**kwargs):
            if missing == "candle gap":
                raise job.IncompleteCandleWindow("missing M30 candle")
            if kwargs["end"] == HOLDOUT_END:
                if missing == "holdout error":
                    raise RuntimeError("temporary candle read failure")
                raise FileNotFoundError
            return real_backtest(**kwargs)

        monkeypatch.setattr(job, "run_backtest_from_db", missing_holdout)
    db.commit()
    writes.clear()

    assert job.revalidate(db, apply=True, genome_ids=["pass"]) == 1
    assert not writes
    assert "pass: PASS -> NOT CHECKED" in capsys.readouterr().out
    assert db.get(models.StrategyGenome, "pass").validator_passed is True
