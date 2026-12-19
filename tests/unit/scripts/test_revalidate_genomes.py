import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from scripts import afx, revalidate_genomes
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentfx.agents import validator as validator_module
from agentfx.agents.validator import _default_backtest_fn
from agentfx.api import models
from agentfx.api.core import database
from agentfx.api.core.config import settings
from agentfx.api.core.database import Base
from agentfx.api.services import revalidation as job
from agentfx.api.services.evolution import (
    generate_validation_fold_id,
    holdout_spec_key,
    override_validator_verdict,
)
from agentfx.api.services.paper import list_approval_queue_for_user
from agentfx.api.services.verified_gap import VerifiedGapService
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED
from agentfx.core.position_sizing import MAX_LEVERAGE
from agentfx.integrations.revalidation_output import REVALIDATION_HEARTBEAT
from agentfx.services import backtest as bt_module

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


@pytest.mark.parametrize("args", [["--apply"], ["--genome-ids", "--apply"]])
def test_evidence_cli_rejects_apply(args):
    with pytest.raises(SystemExit, match="2"):
        afx.main(["evidence", "revalidation", *args])


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (b'{"genome_id":"g"}\nDry run: 1 pass\n', afx.EXIT_OK),
        (b'{"genome_id":"g"}\n', afx.EXIT_ERROR),
        (b"Dry run: truncated", afx.EXIT_ERROR),
    ],
)
def test_evidence_cli_requires_complete_summary(output, expected, capsys):
    assert afx._stream_revalidation(BytesIO(output), "test-key") == expected
    captured = capsys.readouterr()
    assert captured.out == output.decode()
    assert ("incomplete" in captured.err) == (expected == afx.EXIT_ERROR)


@pytest.mark.parametrize(("errors", "passes"), [(0, 2), (1, 1), (2, 0)])
def test_fidelity_cli_prints_complete_report_and_fails_on_strategy_errors(
    errors, passes, monkeypatch, capsys
):
    lines = [
        *(json.dumps({"today_verdict": "error"}) for _ in range(errors)),
        *(json.dumps({"today_verdict": "pass"}) for _ in range(passes)),
        f"Dry run: {passes} pass, 0 fail, 0 not checked, {errors} errors. No validation results changed.",
    ]
    output = "\n".join(lines) + "\n"
    assert afx._stream_revalidation(BytesIO(output.encode()), "test-key") == (
        afx.EXIT_ERROR if errors else afx.EXIT_OK
    )
    remote = capsys.readouterr()
    assert remote.out == output
    assert ("strategy error(s)" in remote.err) == bool(errors)
    assert "incomplete" not in remote.err

    monkeypatch.setattr(revalidate_genomes, "SessionLocal", nullcontext)
    monkeypatch.setattr(revalidate_genomes, "fidelity_lines", lambda *_: iter(lines))
    monkeypatch.setattr("sys.argv", ["revalidate_genomes.py", "--fidelity"])
    assert revalidate_genomes.main() == int(errors > 0)
    assert capsys.readouterr().out == output


@pytest.mark.parametrize(
    "failure",
    [None, "strategy error", "no summary", "missing record", "duplicate record"],
)
def test_evidence_cli_discovers_and_batches_all_strategies(
    monkeypatch, capsys, failure
):
    all_ids = [f"id-{i}" for i in range(73)]
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            batch = parse_qs(urlsplit(request.full_url).query).get("genome_ids", [])
            calls.append(batch)
            if not batch:
                return BytesIO(json.dumps({"genome_ids": all_ids}).encode())
            first_batch = batch[0] == all_ids[0]
            error = first_batch and failure == "strategy error"
            records = [
                {
                    "genome_id": gid,
                    "today_verdict": "error" if error and not i else "pass",
                }
                for i, gid in enumerate(batch)
            ]
            if first_batch and failure == "missing record":
                records.pop()
            if first_batch and failure == "duplicate record":
                records.append(records[-1])
            lines = [
                REVALIDATION_HEARTBEAT,
                *(json.dumps(record) for record in records),
            ]
            if not (first_batch and failure == "no summary"):
                lines.extend(
                    [
                        f"Dry run: {len(batch) - error} pass, 0 fail, 0 not checked, {int(error)} errors.",
                        REVALIDATION_HEARTBEAT,
                    ]
                )
            return BytesIO(("\n".join(lines) + "\n").encode())

    monkeypatch.setenv("AFX_EVIDENCE_KEY", "test-key")
    monkeypatch.delenv("AFX_EVIDENCE_URL", raising=False)
    monkeypatch.setattr(afx, "build_opener", lambda *args: Opener())
    assert afx.main(["evidence", "revalidation"]) == (
        afx.EXIT_ERROR if failure else afx.EXIT_OK
    )
    assert calls == [[], *(all_ids[i : i + 5] for i in range(0, 73, 5))]
    captured = capsys.readouterr()
    assert all_ids[-1] in captured.out
    assert REVALIDATION_HEARTBEAT not in captured.out
    assert ("incomplete" in captured.err) == (
        failure in {"no summary", "missing record", "duplicate record"}
    )


def test_fidelity_discovery_uses_the_replay_candidate_set(setup):
    db, _, calls = setup
    assert job.eligible_genome_ids(db) == ["pass", "queued-fail", "trading-fail"]
    assert calls == []


def test_fidelity_reports_all_periods_and_isolates_leverage(setup, monkeypatch):
    db, writes, _ = setup
    genome = db.get(models.StrategyGenome, "pass")
    genome.validation_failures = []
    genome.validation_robustness = None
    for fold in db.scalars(
        select(models.ValidationFold).where(models.ValidationFold.genome_id == "pass")
    ):
        for name, value in METRICS.items():
            setattr(fold, name, value)
    db.commit()
    writes.clear()
    original_calls = []

    def backtest(**kwargs):
        original_calls.append(kwargs)
        metrics = {**METRICS, "net_pnl_dollars": 42}
        if kwargs["leverage"] == 30:
            metrics["sharpe"] = 0.5
        return {"metrics": metrics}

    monkeypatch.setattr(job, "run_backtest_from_db", backtest)
    lines = list(job.fidelity_lines(db, ["pass"]))
    assert "merge dates" in lines[0] and "not from a recorded build" in lines[0]
    assert "agreement" in lines[0] and "not the largest cause" in lines[0]
    report = json.loads(next(line for line in lines if line.startswith("{")))
    assert report["agreement"] == "match"
    assert report["today_verdict"] == "fail"
    assert report["first_failing_change"] == "leverage"
    assert report["inputs"]["original"]["leverage"]["value"] == 50
    assert report["inputs"]["today"]["leverage"]["value"] == 30
    assert len(report["periods"]) == 2
    for period in report["periods"]:
        assert period["metrics"]["sharpe"] == {
            "stored": 2.0,
            "original": 2.0,
            "today": 0.5,
            "agrees": True,
        }
        assert period["metrics"]["net_pnl_dollars"] == {
            "stored": None,
            "original": 42,
            "today": 42,
            "agrees": None,
        }
    assert any(call.get("catastrophic_min_hold") is False for call in original_calls)
    assert lines[-1].startswith("Dry run: 0 pass, 1 fail, 0 not checked, 0 errors.")
    assert writes == []


def test_fidelity_does_not_call_mismatched_replay_an_explained_failure(
    setup, monkeypatch
):
    db, _, _ = setup
    monkeypatch.setattr(
        job, "run_backtest_from_db", lambda **kwargs: {"metrics": METRICS}
    )
    lines = list(job.fidelity_lines(db, ["pass", "not-found"]))
    mismatch, missing = (json.loads(line) for line in lines if line.startswith("{"))
    assert mismatch["agreement"] == "mismatch"
    assert mismatch["first_failing_change"] is None
    assert mismatch["periods"][0]["metrics"]["sharpe"]["agrees"] is False
    assert missing["today_verdict"] == "not checked"


def test_fidelity_does_not_disclose_imported_failure_messages(setup):
    db, _, calls = setup
    db.get(models.EvolutionRun, "evolution").imported_from_run_id = "other-run"
    db.get(models.StrategyGenome, "pass").validation_failures = ["private import text"]
    db.commit()

    lines = list(job.fidelity_lines(db, ["pass"]))
    report = json.loads(next(line for line in lines if line.startswith("{")))
    assert report["today_verdict"] == "not checked"
    assert report["stored"]["failures"] is None
    assert all("private import text" not in line for line in lines)
    assert calls == []


def test_revalidation_uses_max_leverage_under_today_rules(setup, monkeypatch):
    db, _, _ = setup
    run = db.get(models.EvolutionRun, "evolution")
    run.config_json = {**run.config_json, "leverage": 12}
    db.commit()
    leverages = []

    def backtest(**kwargs):
        leverages.append(kwargs["leverage"])
        return {"metrics": METRICS}

    monkeypatch.setattr(job, "run_backtest_from_db", backtest)
    report = json.loads(
        next(line for line in job.fidelity_lines(db, ["pass"]) if line.startswith("{"))
    )
    assert report["inputs"]["today"]["leverage"]["value"] == MAX_LEVERAGE
    assert (
        "Configured leverage differs" in report["inputs"]["today"]["leverage"]["note"]
    )
    assert report["inputs"]["today"]["configured_leverage"]["value"] == 12
    assert report["inputs"]["original"]["leverage"]["value"] == 12
    assert set(leverages) == {12, MAX_LEVERAGE}

    leverages.clear()
    assert job.revalidate(db, apply=False, genome_ids=["pass"]) == 0
    assert set(leverages) == {MAX_LEVERAGE}


@pytest.mark.parametrize(
    "failure", ["today gates", "trial count", "nonfinite evidence"]
)
def test_fidelity_continues_after_one_strategy_errors(setup, monkeypatch, failure):
    db, writes, _ = setup
    if failure == "nonfinite evidence":
        db.get(models.StrategyGenome, "pass").validation_robustness = {
            "score": float("nan")
        }
        db.commit()
    elif failure == "trial count":
        trial_count = job._trial_count
        first_call = True

        def broken_trial_count(*args):
            nonlocal first_call
            if first_call:
                first_call = False
                raise RuntimeError("trial count failed")
            return trial_count(*args)

        monkeypatch.setattr(job, "_trial_count", broken_trial_count)
    else:
        today_gates = job._today_gates

        def broken_today_gates(db, genome, *args, **kwargs):
            if genome.id == "pass":
                raise RuntimeError("today's gates failed")
            return today_gates(db, genome, *args, **kwargs)

        monkeypatch.setattr(job, "_today_gates", broken_today_gates)
    writes.clear()

    lines = list(job.fidelity_lines(db, ["pass", "queued-fail"]))
    failed, following = (json.loads(line) for line in lines if line.startswith("{"))
    assert failed["genome_id"] == "pass"
    assert failed["today_verdict"] == "error"
    assert "Unexpected fidelity replay error" in failed["reason"]
    assert following["genome_id"] == "queued-fail"
    assert following["today_verdict"] == "fail"
    assert lines[-1].startswith("Dry run: 0 pass, 1 fail, 0 not checked, 1 errors.")
    assert writes == []


@pytest.mark.parametrize("stored_gate", ["failures", "robustness", "holdout"])
def test_fidelity_does_not_attribute_an_overridden_verdict(
    setup, monkeypatch, stored_gate
):
    db, _, _ = setup
    genome = db.get(models.StrategyGenome, "pass")
    genome.validator_passed = False
    genome.validation_failures = []
    genome.validation_robustness = None
    setattr(
        genome,
        f"validation_{stored_gate}",
        ["Original validation failed"]
        if stored_gate == "failures"
        else {"status": "failed"},
    )
    for fold in genome.validation_folds:
        for name, value in METRICS.items():
            setattr(fold, name, value)
    override_validator_verdict(
        db,
        genome_id=genome.id,
        new_value=True,
        reason="Manual approval",
        actor_user=models.User(id=1, email="admin@example.test"),
    )

    def backtest(**kwargs):
        return {
            "metrics": {**METRICS, "sharpe": 0.5 if kwargs["leverage"] == 30 else 2.0}
        }

    monkeypatch.setattr(job, "run_backtest_from_db", backtest)
    report = json.loads(
        next(line for line in job.fidelity_lines(db, ["pass"]) if line.startswith("{"))
    )
    assert report["stored"]["passed"] is True
    assert report["agreement"] == "match"
    assert report["today_verdict"] == "fail"
    assert report["first_failing_change"] is None
    assert (
        report["attribution_unavailable"]
        == "Stored validation evidence does not show an original pass"
    )


def test_fidelity_isolates_changed_dsr_trial_count(setup, monkeypatch):
    db, _, _ = setup
    genome = db.get(models.StrategyGenome, "pass")
    genome.validation_failures = []
    genome.validation_robustness = None
    genome.validation_dsr = {"trial_count": 1, "threshold": 0.95, "passed": True}
    run = db.get(models.EvolutionRun, "evolution")
    run.config_json = {**run.config_json, "leverage": 30}
    for fold in genome.validation_folds:
        for name, value in METRICS.items():
            setattr(fold, name, value)
    db.commit()
    monkeypatch.setattr(
        validator_module,
        "deflated_sharpe",
        lambda sample, *, trial_count, threshold: (
            0.96 if trial_count == 1 else 0.01,
            3,
        ),
    )
    report = json.loads(
        next(line for line in job.fidelity_lines(db, ["pass"]) if line.startswith("{"))
    )
    assert report["first_failing_change"] == "Deflated Sharpe trial count"
    assert report["inputs"]["original"]["trial_count"]["value"] == 1
    assert report["inputs"]["today"]["trial_count"]["value"] > 1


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


@pytest.mark.parametrize(
    "case",
    [
        "contained",
        "overdue",
        "partial start",
        "partial end",
        "adjacent partials",
        "other instrument",
        "other timeframe",
        "no gap",
        "naive",
        "malformed",
        "read failure",
    ],
)
def test_replay_verified_empty_gap_coverage(setup, monkeypatch, capsys, case):
    db, writes, _ = setup
    start = datetime(2022, 1, 10, 12, tzinfo=UTC)
    bar_start = start + timedelta(hours=1)
    bar_end = bar_start + timedelta(hours=1)
    half_bar = timedelta(minutes=30)
    db.add_all(
        models.Candle(
            exchange="oanda",
            instrument="EUR_USD",
            timeframe="H1",
            timestamp=timestamp,
            open=1.0,
            high=1.0,
            low=1.0,
            close=1.0,
            volume=1,
            complete=True,
        )
        for timestamp in (start, bar_end)
    )
    db.commit()
    writes.clear()
    monkeypatch.setattr(database, "SessionLocal", lambda: Session(db.bind))
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))

    ranges = {
        "partial start": {(bar_start + half_bar, bar_end)},
        "partial end": {(bar_start, bar_end - half_bar)},
        "adjacent partials": {
            (bar_start, bar_start + half_bar),
            (bar_start + half_bar, bar_end),
        },
        "no gap": set(),
        "naive": {(bar_start.replace(tzinfo=None), bar_end.replace(tzinfo=None))},
        "malformed": {("invalid", bar_end), (bar_end, bar_start)},
    }.get(case, {(bar_start, bar_end)})
    recorded_key = (
        "oanda",
        "GBP_USD" if case == "other instrument" else "EUR_USD",
        "M30" if case == "other timeframe" else "H1",
    )
    lookups = []
    real_get_verified_gaps = VerifiedGapService.get_verified_gaps
    if case == "overdue":
        last_verified_at = datetime.now(UTC) - timedelta(
            days=settings.GAP_REVERIFY_DAYS + 1
        )
        db.add(
            models.VerifiedEmptyGap(
                exchange="oanda",
                instrument="EUR_USD",
                timeframe="H1",
                gap_start=bar_start,
                gap_end=bar_end,
                gap_duration_seconds=3600,
                first_verified_at=last_verified_at,
                last_verified_at=last_verified_at,
                reason="provider_empty",
            )
        )
        db.commit()
        writes.clear()

    def recorded_gaps(session, exchange, instrument, timeframe):
        lookup = (exchange, instrument, timeframe)
        lookups.append(lookup)
        if case == "read failure":
            raise SQLAlchemyError("verified gap read failed")
        if case == "overdue":
            # SQLite drops timezone information from the stored UTC bounds.
            return {
                (left.replace(tzinfo=UTC), right.replace(tzinfo=UTC))
                for left, right in real_get_verified_gaps(
                    session, exchange, instrument, timeframe
                )
            }
        return ranges if lookup == recorded_key else set()

    monkeypatch.setattr(VerifiedGapService, "get_verified_gaps", recorded_gaps)
    run_metrics_fixture = job.run_backtest_from_db

    def checked_backtest(**kwargs):
        # Use real coverage on a small price window; keep the saved-fold metrics fixture.
        result = bt_module.run_backtest_from_db(
            **{**kwargs, "start": start, "end": bar_end}
        )
        assert result["n"] == 2
        return run_metrics_fixture(**kwargs)

    monkeypatch.setattr(job, "run_backtest_from_db", checked_backtest)
    if case in ("contained", "overdue"):
        assert job.revalidate(db, genome_ids=["pass", "queued-fail"]) == 0
        output = capsys.readouterr().out
        gap_text = f"EUR_USD H1 {bar_start.isoformat()} to {bar_end.isoformat()}"
        for genome_id in ("pass", "queued-fail"):
            assert (
                f"{genome_id}: verified empty gaps used in replay coverage: {gap_text}"
                in output
            )
        assert (
            output.splitlines()[-1] == "Distinct verified empty gaps used: " + gap_text
        )
        assert "Dry run: 1 pass, 1 fail, 0 skipped" in output
        assert lookups and set(lookups) == {recorded_key}
        lookups.clear()

        normal = {
            "instrument": "EUR_USD",
            "granularity": "H1",
            "start": start,
            "end": bar_end,
            "spread_pips": 1.25,
        }
        assert bt_module.run_backtest_from_db(**normal)["n"] == 2
        assert _default_backtest_fn(**normal)["n"] == 2
        with pytest.raises(bt_module.IncompleteCandleWindow, match="missing H1 candle"):
            bt_module.run_backtest_from_db(**normal, require_complete_coverage=True)
        assert not lookups
    else:
        assert job.revalidate(db, apply=True, genome_ids=["pass"]) == 1
        output = capsys.readouterr().out
        assert "pass: PASS -> NOT CHECKED" in output
        assert "Distinct verified empty gaps used: none" in output
        assert (
            "could not read verified empty gaps"
            if case == "read failure"
            else "missing H1 candle"
        ) in output
        assert lookups and set(lookups) == {("oanda", "EUR_USD", "H1")}
    assert not writes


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


@pytest.mark.parametrize(
    ("case", "should_pass"),
    [
        ("alternate_h4_quiet", True),
        ("contradictory_h1", False),
        ("incomplete_h4", False),
        ("misaligned_h4", False),
        ("may_4_real_hole", False),
    ],
)
def test_replay_alternate_quiet_proof_and_misleading_matches(
    setup, monkeypatch, capsys, case, should_pass
):
    db, writes, _ = setup
    if case == "may_4_real_hole":
        h4_start = datetime(2022, 5, 4, 17, 0, tzinfo=UTC)
        m30_vols: list[int | None] = [100, 100, 100, 100, 291, None, None, 1]
    elif case == "alternate_h4_quiet":
        h4_start = datetime(2023, 1, 1, 22, 0, tzinfo=UTC)
        m30_vols = [None, None, 50, 50, 50, 50, 50, 52]
    else:
        h4_start = datetime(2022, 6, 26, 21, 0, tzinfo=UTC)
        m30_vols = [None, None, 50, 50, 50, 50, 50, 50]

    observed_sum = sum(v for v in m30_vols if v is not None)
    window_end = h4_start + timedelta(minutes=30 * 7)
    db.add_all(
        models.Candle(
            exchange="oanda",
            instrument="AUD_USD",
            timeframe="M30",
            timestamp=h4_start + timedelta(minutes=30 * i),
            open=1.0,
            high=1.0,
            low=1.0,
            close=1.0,
            volume=vol,
            complete=True,
        )
        for i, vol in enumerate(m30_vols)
        if vol is not None
    )
    h4_ts = h4_start - timedelta(hours=1) if case == "misaligned_h4" else h4_start
    db.add(
        models.Candle(
            exchange="oanda",
            instrument="AUD_USD",
            timeframe="H4",
            timestamp=h4_ts,
            open=1.0,
            high=1.0,
            low=1.0,
            close=1.0,
            volume=observed_sum,
            complete=case != "incomplete_h4",
        )
    )
    if case == "contradictory_h1":
        db.add(
            models.Candle(
                exchange="oanda",
                instrument="AUD_USD",
                timeframe="H1",
                timestamp=h4_start,
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=12,
                complete=True,
            )
        )
    elif case == "may_4_real_hole":
        db.add_all(
            models.Candle(
                exchange="oanda",
                instrument="AUD_USD",
                timeframe="M1",
                timestamp=datetime(2022, 5, 4, 19, 30, tzinfo=UTC)
                + timedelta(minutes=i),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=100,
                complete=True,
            )
            for i in range(60)
        )
    db.commit()
    writes.clear()

    monkeypatch.setattr(database, "SessionLocal", lambda: Session(db.bind))
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))
    monkeypatch.setattr(
        VerifiedGapService, "get_verified_gaps", lambda *args, **kwargs: set()
    )
    run_metrics_fixture = job.run_backtest_from_db

    def checked_backtest(**kwargs):
        bt_module.run_backtest_from_db(
            **{
                **kwargs,
                "instrument": "AUD_USD",
                "granularity": "M30",
                "start": h4_start,
                "end": window_end,
            }
        )
        return run_metrics_fixture(**kwargs)

    monkeypatch.setattr(job, "run_backtest_from_db", checked_backtest)

    exit_code = job.revalidate(db, apply=True, genome_ids=["pass"])
    output = capsys.readouterr().out
    assert "Distinct verified empty gaps used: none" in output
    if should_pass:
        assert exit_code == 0
        assert "pass: PASS -> PASS" in output
    else:
        assert exit_code == 1
        assert not writes
        assert "pass: PASS -> NOT CHECKED" in output
        assert "missing M30 candle" in output
        assert db.get(models.StrategyGenome, "pass").validator_passed is True
