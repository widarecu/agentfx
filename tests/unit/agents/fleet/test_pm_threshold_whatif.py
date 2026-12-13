"""Unit tests for AFX-258: PM threshold what-ifs on an older untouched historical window."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from agentfx.agents.fleet import pm_factory_review as review
from agentfx.agents.fleet import pm_threshold_whatif as whatif
from agentfx.agents.fleet.case_files import CaseReadiness
from agentfx.agents.fleet.llm import LLMCallResult
from agentfx.agents.fleet.pm_brief import build_morning_email
from agentfx.api import models
from agentfx.api.models.agent_decision import AgentDecision
from agentfx.api.workers.evolution_runner import (
    DataWindowNotCoveredError,
    _assert_no_what_if_window_overlap,
    _clamp_window_to_data,
)
from agentfx.core.validation import FINAL_HOLDOUT
from agentfx.integrations.linear_client import FilingResult
from agentfx.services import backtest

_MONDAY = datetime(2026, 12, 14, 8, tzinfo=UTC)
_WEEK_START = datetime(2026, 12, 7, tzinfo=UTC)
_SAMPLE_DSL = {
    "name": "test_strat",
    "entry": {"indicator": "rsi", "period": 14, "threshold": 30},
    "exit": {"stop_loss_pips": 20, "take_profit_pips": 40},
}


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(review.settings, "AGENT_FLEET_OWNER_EMAIL", "")
    engine = create_engine("sqlite:///:memory:")
    models.EvolutionRun.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _seed_candles_span(
    db: Session,
    *,
    pair: str = "EUR_USD",
    timeframe: str = "D",
    start: datetime,
    end: datetime,
) -> None:
    """Seed minimal boundary candles (for tests that inject check_coverage)."""
    for ts in (start, end):
        db.add(
            models.Candle(
                exchange="oanda",
                instrument=pair,
                timeframe=timeframe,
                timestamp=ts,
                open=1.10,
                high=1.11,
                low=1.09,
                close=1.105,
                volume=100.0,
                complete=True,
            )
        )


def _seed_complete_candles(
    db: Session,
    *,
    pair: str = "EUR_USD",
    timeframe: str = "H4",
    start: datetime,
    end: datetime,
    drop_index: int | None = None,
) -> list[datetime]:
    """Seed real FX-calendar-complete candles so _check_candle_coverage runs for real."""
    expected = backtest._candle_starts(timeframe, start, end)
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    seconds = GRANULARITY_SECONDS[timeframe]
    open_bars = []
    for ts in expected:
        stop = backtest._next_candle_start(timeframe, ts, seconds)
        if backtest._within_fx_closure(ts, stop - timedelta(microseconds=1)):
            continue
        open_bars.append(ts.to_pydatetime())

    kept = [
        ts
        for idx, ts in enumerate(open_bars)
        if drop_index is None or idx != drop_index
    ]
    for ts in kept:
        db.add(
            models.Candle(
                exchange="oanda",
                instrument=pair,
                timeframe=timeframe,
                timestamp=ts,
                open=1.10,
                high=1.11,
                low=1.09,
                close=1.105,
                volume=100.0,
                complete=True,
            )
        )
    return kept


def _add_evo_run(
    db: Session,
    run_id: str,
    *,
    created_at: datetime = _WEEK_START,
    pair: str = "EUR_USD",
    timeframe: str = "H4",
    config: dict | None = None,
) -> None:
    db.add(
        models.EvolutionRun(
            id=run_id,
            instrument=pair,
            granularity=timeframe,
            status=models.EvolutionRunStatus.COMPLETED,
            created_at=created_at,
            config_json=config or {},
            stop_conditions_json={},
        )
    )
    db.add(models.Generation(id=f"{run_id}-gen", run_id=run_id, index=0))


def _add_rejected_candidate(
    db: Session,
    genome_id: str,
    run_id: str,
    *,
    failures: list[str],
    metrics: dict[str, float],
    thresholds: dict[str, float] | None = None,
    fold_floor_passed: bool = True,
    dsl_json: dict | None = None,
) -> None:
    checks = [
        {
            "name": "aggregate_oos_gate_b",
            "passed": False,
            "failures": failures,
            "thresholds": thresholds
            or {
                "sharpe_min": 1.0,
                "max_drawdown": 0.10,
                "hit_rate_min": 0.48,
                "min_trades": 300,
                "min_cagr": 0.15,
            },
            "metrics": metrics,
        },
        {
            "name": "oos_fold_floor",
            "fold_index": 3,
            "passed": fold_floor_passed,
            "failures": [] if fold_floor_passed else ["OOS fold 1/1: CAGR -1.0%"],
            "thresholds": {"cagr_strictly_above": 0, "max_drawdown": 0.10},
        },
    ]
    db.add(
        models.StrategyGenome(
            id=genome_id,
            generation_id=f"{run_id}-gen",
            dsl_json=_SAMPLE_DSL if dsl_json is None else dsl_json,
            origin=models.GenomeOrigin.SEED,
            validator_passed=False,
            validation_failures=failures,
            validation_walk_forward={"checks": checks},
        )
    )


# ─────────────────────────────────────────────────────────────────────────
# 1. Run-history audit & sealed holdout protection
# ─────────────────────────────────────────────────────────────────────────


def test_audit_returns_largest_untouched_older_window_excluding_all_run_types(db):
    oldest = datetime(2019, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)

    # Evolution run touched 2021-06-01 .. 2026-05-01 (+ sealed holdout after).
    _add_evo_run(
        db,
        "evorun_recent",
        created_at=datetime(2026, 5, 2, tzinfo=UTC),
        config={
            "effective_data_window_start": "2021-06-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
            "holdout_window_start": "2026-05-01T00:00:00+00:00",
            "holdout_window_end": "2026-11-01T00:00:00+00:00",
        },
    )
    # Optimization job touched 2020-06-01 .. 2021-06-01.
    db.add(
        models.OptimizationJob(
            id="optjob_1",
            strategy=models.StrategyType.MA,
            pair="EUR_USD",
            timeframe="H4",
            estimated_iterations=10,
            param_ranges={},
            data_range_start=datetime(2020, 6, 1, tzinfo=UTC),
            data_range_end=datetime(2021, 6, 1, tzinfo=UTC),
        )
    )
    # Backtest run touched 2019-01-01 .. 2019-06-01.
    db.add(
        models.Run(
            id="run_bt_1",
            pair="EURUSD",
            environment=models.RunEnvironment.DEV,
            status=models.RunStatus.COMPLETED,
            parameters={
                "granularity": "H4",
                "start": "2019-01-01T00:00:00+00:00",
                "end": "2019-06-01T00:00:00+00:00",
            },
        )
    )
    # Unrelated pair/timeframe should NOT exclude EUR_USD H4.
    _add_evo_run(
        db,
        "evorun_other_pair",
        pair="GBP_USD",
        timeframe="H4",
        config={
            "effective_data_window_start": "2019-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-12-01T00:00:00+00:00",
        },
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )

    assert result.window is not None
    assert result.reason is None
    # Only untouched gap is strictly between 2019-06-01 and 2020-06-01.
    assert result.window.start > datetime(2019, 6, 1, tzinfo=UTC)
    assert result.window.end < datetime(2020, 6, 1, tzinfo=UTC)
    # Never overlaps the sealed promotion holdout at the tail.
    assert result.window.end < newest - FINAL_HOLDOUT


def test_audit_names_all_overlapping_runs_when_no_untouched_window_exists(db):
    oldest = datetime(2021, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)

    _add_evo_run(
        db,
        "evorun_a",
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2023-01-01T00:00:00+00:00",
        },
    )
    _add_rejected_candidate(
        db,
        "g_fold",
        "evorun_a",
        failures=["Trade Count 10 < 300"],
        metrics={"n_trades": 10},
    )
    db.add(
        models.ValidationFold(
            id="fold_g_fold_0",
            genome_id="g_fold",
            fold_index=0,
            fold_start=datetime(2022, 6, 1, tzinfo=UTC),
            fold_end=datetime(2023, 6, 1, tzinfo=UTC),
            is_oos=True,
            passed_gate_b=False,
        )
    )
    db.add(
        models.ValidationAttempt(
            genome_id="g_attempt",
            instrument="EUR_USD",
            granularity="H4",
            oos_start=datetime(2023, 5, 1, tzinfo=UTC),
            oos_end=datetime(2024, 6, 1, tzinfo=UTC),
        )
    )
    db.add(
        models.HoldoutEvaluation(
            genome_id="g_final",
            spec_key="abc123",
            instrument="EUR_USD",
            granularity="H4",
            holdout_start=datetime(2024, 5, 1, tzinfo=UTC),
            holdout_end=datetime(2025, 6, 1, tzinfo=UTC),
            passed=True,
        )
    )
    db.add(
        models.Run(
            id="run_bt_cover",
            pair="EUR_USD",
            environment=models.RunEnvironment.DEV,
            status=models.RunStatus.COMPLETED,
            parameters={
                "granularity": "H4",
                "start": "2025-05-01T00:00:00+00:00",
                "end": "2026-07-01T00:00:00+00:00",
            },
        )
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )

    assert result.window is None
    assert result.reason is not None
    for expected_name in (
        "evorun_a",
        "walk-forward validation evorun_a",
        "g_attempt",
        "g_final",
        "run_bt_cover",
        "sealed promotion holdout",
    ):
        assert expected_name in result.reason


def test_audit_never_returns_sealed_promotion_holdout_even_with_no_runs(db):
    # Only 200 days of candles: tail 183 days is sealed holdout, leaving only 17 days (< 90d).
    oldest = datetime(2026, 5, 15, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )

    assert result.window is None
    assert result.reason is not None
    assert "sealed promotion holdout" in result.reason


def test_audit_fails_closed_when_backtest_run_has_unrecorded_dates(db):
    oldest = datetime(2019, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)
    db.add(
        models.Run(
            id="run_unknown_dates",
            pair="EUR_USD",
            environment=models.RunEnvironment.DEV,
            status=models.RunStatus.COMPLETED,
            parameters={"granularity": "H4"},
        )
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )
    assert result.window is None
    assert "run_unknown_dates" in (result.reason or "")


def test_audit_ignores_unexecuted_pending_dev_run_records(db):
    oldest = datetime(2019, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)
    db.add(
        models.Run(
            id="run_pending_only",
            pair="EUR_USD",
            environment=models.RunEnvironment.DEV,
            status=models.RunStatus.PENDING,
            parameters={"granularity": "H4"},
        )
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )
    assert result.window is not None
    assert "run_pending_only" not in result.overlapping_runs


# ─────────────────────────────────────────────────────────────────────────
# 2. Real candle-coverage check
# ─────────────────────────────────────────────────────────────────────────


def test_candle_coverage_accepts_complete_window_and_rejects_missing_bar(db):
    # One full trading week (Mon-Fri) plus surrounding weekend.
    win_start = datetime(2024, 1, 8, 0, 0, tzinfo=UTC)
    win_end = datetime(2024, 1, 15, 0, 0, tzinfo=UTC)
    _seed_complete_candles(
        db, pair="EUR_USD", timeframe="H4", start=win_start, end=win_end
    )
    db.commit()

    ok, err = whatif.verify_window_candle_coverage(
        db, pair="EUR_USD", timeframe="H4", start=win_start, end=win_end
    )
    assert ok is True
    assert err is None

    # Drop one mid-week candle on GBP_USD H4 -> must reject with missing candle reason.
    _seed_complete_candles(
        db,
        pair="GBP_USD",
        timeframe="H4",
        start=win_start,
        end=win_end,
        drop_index=5,
    )
    db.commit()

    ok_hole, err_hole = whatif.verify_window_candle_coverage(
        db, pair="GBP_USD", timeframe="H4", start=win_start, end=win_end
    )
    assert ok_hole is False
    assert err_hole is not None
    assert "missing H4 candle" in err_hole


# ─────────────────────────────────────────────────────────────────────────
# 3. Runtime threshold what-if calculation, Triage filing, & window recording
# ─────────────────────────────────────────────────────────────────────────


def test_weekly_review_computes_what_if_files_triage_decision_and_records_window(
    db, monkeypatch
):
    # Candles: 2019-01-01 to 2026-12-01; evolution run used 2021-01-01 .. 2026-05-01.
    # Untouched older window is 2019-01-01 .. 2020-12-31.
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_week",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
            "effective_spread_pips": 0.7,
            "account_balance": 10000.0,
            "leverage": 30,
        },
    )
    # Override runtime GATE_B_THRESHOLDS to prove runtime reading (never hardcoded).
    monkeypatch.setitem(whatif.GATE_B_THRESHOLDS, "min_trades", 320)
    monkeypatch.setitem(review.GATE_B_THRESHOLDS, "min_trades", 320)

    recorded_thr = {
        "sharpe_min": 1.0,
        "max_drawdown": 0.10,
        "hit_rate_min": 0.48,
        "min_trades": 320,
        "min_cagr": 0.15,
    }
    # Three candidates fail min_trades (280, 250, 200); one also fails max_drawdown
    # so only the two single-check near-misses can pass if min_trades is relaxed.
    _add_rejected_candidate(
        db,
        "cand_1",
        "evorun_week",
        failures=["Trade Count 280 < 320"],
        thresholds=recorded_thr,
        metrics={
            "sharpe": 1.4,
            "max_drawdown": 0.06,
            "hit_rate": 0.54,
            "n_trades": 280,
            "cagr": 0.22,
        },
    )
    _add_rejected_candidate(
        db,
        "cand_2",
        "evorun_week",
        failures=["Trade Count 250 < 320"],
        thresholds=recorded_thr,
        metrics={
            "sharpe": 1.25,
            "max_drawdown": 0.07,
            "hit_rate": 0.52,
            "n_trades": 250,
            "cagr": 0.19,
        },
    )
    _add_rejected_candidate(
        db,
        "cand_also_dd",
        "evorun_week",
        failures=["Trade Count 260 < 320", "Max DD 14.0% > cap 10%"],
        thresholds=recorded_thr,
        metrics={
            "sharpe": 1.3,
            "max_drawdown": 0.14,
            "hit_rate": 0.53,
            "n_trades": 260,
            "cagr": 0.20,
        },
    )
    db.commit()

    monkeypatch.setattr(
        whatif, "verify_window_candle_coverage", lambda *args, **kwargs: (True, None)
    )
    replay_mock = Mock(
        return_value={
            "metrics": {
                "sharpe": 1.15,
                "max_drawdown": -0.075,
                "hit_rate": 0.53,
                "n_trades": 45,
                "cagr": 0.18,
            }
        }
    )
    monkeypatch.setattr(whatif.backtest, "run_backtest_from_db", replay_mock)

    slug = "threshold_what_if_EUR_USD_H4_min_trades"
    llm_call = Mock(
        return_value=LLMCallResult(
            review.FactoryAssessment(
                observation="Trade count blocked near-miss EUR/USD H4 candidates.",
                finding_ids=[slug],
            ),
            "",
            "review-model",
            500,
            80,
            0,
            0.03,
        )
    )
    monkeypatch.setattr(review.llm, "structured_call", llm_call)
    monkeypatch.setattr(review, "load_case_readiness", lambda _: CaseReadiness())
    file_finding = Mock(
        return_value=FilingResult(
            filed=True,
            action="created",
            identifier="AFX-999",
            url="https://linear.app/agentfx/issue/AFX-999",
        )
    )
    monkeypatch.setattr(
        review, "prepare_case_filer", Mock(return_value=(file_finding, ""))
    )

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: True)

    # 1. Prompt never contains runtime threshold values.
    assert "320" not in llm_call.call_args.kwargs["system"]

    # 2. Replay ran read-only on the untouched older window (2019-01-01 .. 2020-12-31)
    # and NEVER touched HoldoutEvaluation.
    assert replay_mock.call_count >= 1
    for call_args in replay_mock.call_args_list:
        assert call_args.kwargs["start"] >= datetime(2019, 1, 1, tzinfo=UTC)
        assert call_args.kwargs["end"] < datetime(2021, 1, 1, tzinfo=UTC)
        assert call_args.kwargs["capture_signals"] is True
        assert call_args.kwargs["require_complete_coverage"] is True
    assert db.scalars(select(models.HoldoutEvaluation)).all() == []

    # 3. Triage ticket filed through AFX-248's filing path with approve/reject decision
    # and code-computed numbers + audited window dates.
    file_finding.assert_called_once()
    spec = file_finding.call_args.args[0]
    assert spec.source_label == "PM agent"
    assert spec.area_label == "Validator"
    assert "## Decision" in spec.body
    assert "Approve or reject" in spec.body
    assert "320 trades" in spec.body
    assert "250 trades" in spec.body
    assert "3 candidates failed" in spec.body
    assert "2 more would pass" in spec.body
    assert "2019-01-01" in spec.body
    assert "2020-12-31" in spec.body
    assert "90 trades" in spec.body
    assert "## Risks" in spec.body
    assert "sealed promotion holdout was not touched" in spec.body.lower()

    # 4. Used window was recorded in AgentDecision and ValidationAttempt.
    recorded = whatif.recorded_what_if_windows(db, pair="EUR_USD", timeframe="H4")
    assert len(recorded) == 1
    assert recorded[0].start == datetime(2019, 1, 1, tzinfo=UTC)
    assert recorded[0].end < datetime(2021, 1, 1, tzinfo=UTC)
    attempts = db.scalars(select(models.ValidationAttempt)).all()
    assert {a.genome_id for a in attempts} == {"cand_1", "cand_2"}

    # 5. A subsequent audit treats the used what-if window as seen and refuses it.
    second_audit = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )
    assert second_audit.window is None
    assert any("prior what-if" in name for name in second_audit.overlapping_runs)

    # 6. A later rolling search via _clamp_window_to_data skips the used what-if window.
    clamped = _clamp_window_to_data(
        db,
        instrument="EUR_USD",
        granularity="H4",
        requested_window=(
            datetime(2019, 1, 1, tzinfo=UTC),
            datetime(2026, 12, 1, tzinfo=UTC),
        ),
    )
    assert clamped is not None
    assert clamped[0] >= recorded[0].end

    # 7. Morning brief includes the what-if summary line and filed ticket link.
    review_decision = db.scalars(
        select(AgentDecision).where(AgentDecision.action == review._ACTION)
    ).one()
    through = review_decision.created_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    email = build_morning_email(
        db,
        today=through.date(),
        state={"as_of_utc": through.isoformat(), "paper_runs": {"active": []}},
        recommendations=[],
        genome_facts={},
        owner_id=None,
        queue={},
        previous_brief_at=None,
        actions_through=through,
    )
    md = email.markdown()
    assert "Threshold what-if (EUR/USD H4, Trade count 320 trades → 250 trades)" in md
    assert "AFX-999" in md


# ─────────────────────────────────────────────────────────────────────────
# 4. Refusal cases: no untouched window, incomplete candles, too few trades
# ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "failure_mode", ["no_window", "incomplete_candles", "too_few_trades"]
)
def test_refusal_cases_file_no_threshold_proposal_and_explain_why(
    db, monkeypatch, failure_mode
):
    if failure_mode == "no_window":
        # Entire candle span covered by the evolution run + sealed holdout.
        _seed_candles_span(
            db,
            pair="EUR_USD",
            timeframe="H4",
            start=datetime(2021, 1, 1, tzinfo=UTC),
            end=datetime(2026, 12, 1, tzinfo=UTC),
        )
    else:
        _seed_candles_span(
            db,
            pair="EUR_USD",
            timeframe="H4",
            start=datetime(2019, 1, 1, tzinfo=UTC),
            end=datetime(2026, 12, 1, tzinfo=UTC),
        )

    _add_evo_run(
        db,
        "evorun_blocked",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    for idx, trades in enumerate((250, 220)):
        _add_rejected_candidate(
            db,
            f"cand_{idx}",
            "evorun_blocked",
            failures=[f"Trade Count {trades} < 300"],
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.52,
                "n_trades": trades,
                "cagr": 0.18,
            },
        )
    db.commit()

    if failure_mode == "incomplete_candles":
        monkeypatch.setattr(
            whatif,
            "verify_window_candle_coverage",
            lambda *args, **kwargs: (
                False,
                "missing H4 candle at 2019-06-04 04:00:00+00:00",
            ),
        )
    else:
        monkeypatch.setattr(
            whatif,
            "verify_window_candle_coverage",
            lambda *args, **kwargs: (True, None),
        )

    if failure_mode == "too_few_trades":
        monkeypatch.setattr(
            whatif.backtest,
            "run_backtest_from_db",
            Mock(
                return_value={
                    "metrics": {
                        "sharpe": 1.1,
                        "max_drawdown": -0.05,
                        "hit_rate": 0.55,
                        "n_trades": 4,
                        "cagr": 0.12,
                    }
                }
            ),
        )

    llm_call = Mock(
        return_value=LLMCallResult(
            review.FactoryAssessment(
                observation="No proposal available.", finding_ids=[]
            ),
            "",
            "review-model",
            400,
            40,
            0,
            0.02,
        )
    )
    monkeypatch.setattr(review.llm, "structured_call", llm_call)
    filer_prepare = Mock()
    monkeypatch.setattr(review, "prepare_case_filer", filer_prepare)

    review.run_factory_review_if_due(db=db, now=_MONDAY, can_spend=lambda _: True)

    # No threshold proposal offered in filing_options and nothing filed.
    payload = json.loads(llm_call.call_args.kwargs["user"])
    assert not any(
        opt["id"].startswith("threshold_what_if_") for opt in payload["filing_options"]
    )
    filer_prepare.assert_not_called()

    decision = db.scalars(
        select(AgentDecision).where(AgentDecision.action == review._ACTION)
    ).one()
    joined = " ".join(decision.outputs_json["lines"])
    assert "not produced" in joined
    if failure_mode == "no_window":
        assert "evorun_blocked" in joined
    elif failure_mode == "incomplete_candles":
        assert "missing H4 candle" in joined
    elif failure_mode == "too_few_trades":
        assert "Too few trades" in joined
        # Window was backtested so it is still marked seen.
        assert (
            len(whatif.recorded_what_if_windows(db, pair="EUR_USD", timeframe="H4"))
            == 1
        )


def test_drawdown_what_if_includes_candidates_with_matching_fold_dd_breach(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_dd",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    for idx, dd in enumerate((0.115, 0.12)):
        db.add(
            models.StrategyGenome(
                id=f"dd_cand_{idx}",
                generation_id="evorun_dd-gen",
                dsl_json=_SAMPLE_DSL,
                origin=models.GenomeOrigin.SEED,
                validator_passed=False,
                validation_failures=[
                    f"Max DD {dd * 100:.1f}% > cap 10%",
                    f"OOS fold 1/3: Max DD {dd * 100:.1f}% > cap 10%",
                ],
                validation_walk_forward={
                    "checks": [
                        {
                            "name": "aggregate_oos_gate_b",
                            "passed": False,
                            "failures": [f"Max DD {dd * 100:.1f}% > cap 10%"],
                            "thresholds": {
                                "sharpe_min": 1.0,
                                "max_drawdown": 0.10,
                                "hit_rate_min": 0.48,
                                "min_trades": 300,
                                "min_cagr": 0.15,
                            },
                            "metrics": {
                                "sharpe": 1.4,
                                "max_drawdown": dd,
                                "hit_rate": 0.54,
                                "n_trades": 360,
                                "cagr": 0.20,
                            },
                        },
                        {
                            "name": "oos_fold_floor",
                            "passed": False,
                            "failures": [
                                f"OOS fold 1/3: Max DD {dd * 100:.1f}% > cap 10%"
                            ],
                            "thresholds": {
                                "cagr_strictly_above": 0,
                                "max_drawdown": 0.10,
                            },
                        },
                    ]
                },
            )
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.09,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.17,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].threshold_key == "max_drawdown"
    assert outcomes[0].additional_passing_count == 2


def test_pinned_search_rejects_overlap_with_recorded_what_if_window(db):
    whatif.record_what_if_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        window=whatif.AuditedWindow(
            start=datetime(2019, 1, 1, tzinfo=UTC),
            end=datetime(2020, 12, 31, tzinfo=UTC),
        ),
        threshold_key="min_trades",
        genome_ids=("cand_1",),
        review_key="2026-12-14",
        status="evaluated",
    )
    db.commit()

    with pytest.raises(DataWindowNotCoveredError, match="already been seen"):
        _assert_no_what_if_window_overlap(
            db,
            instrument="EUR_USD",
            granularity="H4",
            requested_window=(
                datetime(2020, 6, 1, tzinfo=UTC),
                datetime(2025, 6, 1, tzinfo=UTC),
            ),
            available=(
                datetime(2019, 1, 1, tzinfo=UTC),
                datetime(2026, 12, 1, tzinfo=UTC),
            ),
        )

    # Non-overlapping pinned window is allowed.
    _assert_no_what_if_window_overlap(
        db,
        instrument="EUR_USD",
        granularity="H4",
        requested_window=(
            datetime(2021, 1, 1, tzinfo=UTC),
            datetime(2025, 6, 1, tzinfo=UTC),
        ),
        available=(
            datetime(2019, 1, 1, tzinfo=UTC),
            datetime(2026, 12, 1, tzinfo=UTC),
        ),
    )


def test_audit_extends_optimization_job_window_back_to_start_time(db):
    oldest = datetime(2020, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)
    # Job started 2025-01-01 with data_years=5 (actually saw from 2020-01-02),
    # but finished 6 months later so completion-based data_range_start is 2020-07-02.
    db.add(
        models.OptimizationJob(
            id="optjob_long",
            strategy=models.StrategyType.MA,
            pair="EUR_USD",
            timeframe="H4",
            data_years=5,
            estimated_iterations=10,
            param_ranges={},
            started_at=datetime(2025, 1, 1, tzinfo=UTC),
            completed_at=datetime(2025, 7, 1, tzinfo=UTC),
            data_range_start=datetime(2020, 7, 2, tzinfo=UTC),
            data_range_end=datetime(2025, 7, 1, tzinfo=UTC),
        )
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )
    assert result.window is None or result.window.start >= datetime(
        2025, 7, 1, tzinfo=UTC
    )


def test_mixed_threshold_runs_use_exact_baseline_never_synthetic_median(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_cagr_15",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    _add_evo_run(
        db,
        "evorun_cagr_25",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    # Two candidates failed min_cagr=0.15; two failed min_cagr=0.25.
    # Runtime GATE_B_THRESHOLDS["min_cagr"] is 0.15, so it must pick 0.15 (NOT 0.20)
    # and only count the 2 candidates actually evaluated against 0.15.
    for idx, cagr in enumerate((0.12, 0.13)):
        _add_rejected_candidate(
            db,
            f"cagr15_{idx}",
            "evorun_cagr_15",
            failures=[f"CAGR {cagr * 100:.1f}% < 15.0%"],
            thresholds={
                "sharpe_min": 1.0,
                "max_drawdown": 0.10,
                "hit_rate_min": 0.48,
                "min_trades": 300,
                "min_cagr": 0.15,
            },
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": 360,
                "cagr": cagr,
            },
        )
    for idx, cagr in enumerate((0.20, 0.21)):
        _add_rejected_candidate(
            db,
            f"cagr25_{idx}",
            "evorun_cagr_25",
            failures=[f"CAGR {cagr * 100:.1f}% < 25.0%"],
            thresholds={
                "sharpe_min": 1.0,
                "max_drawdown": 0.10,
                "hit_rate_min": 0.48,
                "min_trades": 300,
                "min_cagr": 0.25,
            },
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": 360,
                "cagr": cagr,
            },
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.06,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.14,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].current_value == pytest.approx(0.15)
    assert outcomes[0].failed_count == 2
    assert outcomes[0].additional_passing_count == 2


def test_audit_recovers_complete_subwindow_around_missing_candle_gap(db):
    # 200-day untouched span (2024-01-01 .. 2024-07-20) with a single missing bar
    # near the start; the complete sub-window after the gap is > 90 days.
    span_start = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    span_end = datetime(2024, 7, 20, 0, 0, tzinfo=UTC)
    _seed_complete_candles(
        db,
        pair="EUR_USD",
        timeframe="D",
        start=span_start,
        end=span_end,
        drop_index=10,
    )
    # Add a tail candle far enough out so the 183-day sealed holdout doesn't overlap span_end.
    db.add(
        models.Candle(
            exchange="oanda",
            instrument="EUR_USD",
            timeframe="D",
            timestamp=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
            open=1.10,
            high=1.11,
            low=1.09,
            close=1.105,
            volume=100.0,
            complete=True,
        )
    )
    _add_evo_run(
        db,
        "evorun_recent_d",
        timeframe="D",
        config={
            "effective_data_window_start": "2024-07-21T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="D",
        min_window=timedelta(days=90),
    )
    assert result.window is not None
    assert result.window.start > span_start
    assert result.window.end < datetime(2024, 7, 21, 0, 0, tzinfo=UTC)
    assert result.window.end - result.window.start >= timedelta(days=90)


def test_different_threshold_proposals_produce_distinct_fingerprints():
    summary = whatif.WindowReplaySummary(
        candidates_replayed=2,
        total_trades=90,
        median_sharpe=1.2,
        median_cagr=0.18,
        worst_max_drawdown=0.07,
        median_hit_rate=0.53,
        profitable_count=2,
        within_dd_cap_count=2,
    )
    snap = {
        "week_start": "2026-12-07",
        "search_coverage": [],
        "paper_runs": [],
        "validation_checks_not_evaluated": {},
    }
    out_250 = whatif.ThresholdWhatIfOutcome(
        pair="EUR_USD",
        timeframe="H4",
        threshold_key="min_trades",
        threshold_label="Trade count",
        status="evaluated",
        window_start="2019-01-01",
        window_end="2020-12-31",
        current_value=300.0,
        proposed_value=250.0,
        failed_count=3,
        additional_passing_count=2,
        window_results=summary,
    )
    out_275 = whatif.ThresholdWhatIfOutcome(
        pair="EUR_USD",
        timeframe="H4",
        threshold_key="min_trades",
        threshold_label="Trade count",
        status="evaluated",
        window_start="2019-01-01",
        window_end="2020-12-31",
        current_value=300.0,
        proposed_value=275.0,
        failed_count=3,
        additional_passing_count=1,
        window_results=summary,
    )
    opt_a = review._filing_options(snap, now=_MONDAY, what_ifs=[out_250])
    opt_b = review._filing_options(snap, now=_MONDAY, what_ifs=[out_275])
    slug = "threshold_what_if_EUR_USD_H4_min_trades"
    assert opt_a[slug].fingerprint != opt_b[slug].fingerprint
    assert opt_a[slug].fingerprint.endswith("300_to_250")
    assert opt_b[slug].fingerprint.endswith("300_to_275")


def test_split_top_threshold_falls_back_to_next_eligible_threshold_group(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_split",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    # 3 candidates failed min_cagr across 3 DIFFERENT floors (1 each -> undersized),
    # while 2 candidates failed min_trades at the exact same floor 300.
    for idx, floor in enumerate((0.15, 0.20, 0.25)):
        _add_rejected_candidate(
            db,
            f"split_cagr_{idx}",
            "evorun_split",
            failures=[f"CAGR 10.0% < {floor * 100:.1f}%"],
            thresholds={
                "sharpe_min": 1.0,
                "max_drawdown": 0.10,
                "hit_rate_min": 0.48,
                "min_trades": 300,
                "min_cagr": floor,
            },
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": 360,
                "cagr": 0.10,
            },
        )
    for idx, trades in enumerate((260, 270)):
        _add_rejected_candidate(
            db,
            f"trades_cand_{idx}",
            "evorun_split",
            failures=[f"Trade Count {trades} < 300"],
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": trades,
                "cagr": 0.20,
            },
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.06,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.17,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].threshold_key == "min_trades"
    assert outcomes[0].current_value == 300.0


def test_fold_only_drawdown_rejections_are_counted_in_drawdown_what_if(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_fold_dd",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    for idx, fold_dd in enumerate((0.115, 0.12)):
        db.add(
            models.StrategyGenome(
                id=f"fold_dd_only_{idx}",
                generation_id="evorun_fold_dd-gen",
                dsl_json=_SAMPLE_DSL,
                origin=models.GenomeOrigin.SEED,
                validator_passed=False,
                validation_failures=[
                    f"OOS fold 2/3: Max DD {fold_dd * 100:.1f}% > cap 10%"
                ],
                validation_walk_forward={
                    "checks": [
                        {
                            "name": "aggregate_oos_gate_b",
                            "passed": True,
                            "failures": [],
                            "thresholds": {
                                "sharpe_min": 1.0,
                                "max_drawdown": 0.10,
                                "hit_rate_min": 0.48,
                                "min_trades": 300,
                                "min_cagr": 0.15,
                            },
                            "metrics": {
                                "sharpe": 1.35,
                                "max_drawdown": 0.08,
                                "hit_rate": 0.54,
                                "n_trades": 360,
                                "cagr": 0.20,
                            },
                        },
                        {
                            "name": "oos_fold_floor",
                            "passed": False,
                            "failures": [
                                f"OOS fold 2/3: Max DD {fold_dd * 100:.1f}% > cap 10%"
                            ],
                            "thresholds": {
                                "cagr_strictly_above": 0,
                                "max_drawdown": 0.10,
                            },
                        },
                    ]
                },
            )
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.09,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.17,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].threshold_key == "max_drawdown"
    assert outcomes[0].failed_count == 2
    assert outcomes[0].additional_passing_count == 2
    assert outcomes[0].margin_min is not None and outcomes[0].margin_min > 0


def test_audit_ignores_pinned_evolution_run_rejected_before_running(db):
    oldest = datetime(2019, 1, 1, tzinfo=UTC)
    newest = datetime(2026, 12, 1, tzinfo=UTC)
    _seed_candles_span(db, pair="EUR_USD", timeframe="H4", start=oldest, end=newest)
    db.add(
        models.EvolutionRun(
            id="evorun_rejected_pin",
            instrument="EUR_USD",
            granularity="H4",
            status=models.EvolutionRunStatus.FAILED,
            stop_reason="data_window_not_covered",
            created_at=_WEEK_START,
            config_json={
                "data_window_start": "2019-01-01T00:00:00+00:00",
                "data_window_end": "2026-05-01T00:00:00+00:00",
            },
            stop_conditions_json={},
        )
    )
    db.commit()

    result = whatif.audit_untouched_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        check_coverage=lambda *_: (True, None),
    )
    assert result.window is not None
    assert "evorun_rejected_pin" not in result.overlapping_runs


def test_unusable_top_failure_group_falls_back_to_next_relaxable_group(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_fallback",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    # 3 candidates failed min_cagr far below safety bound (negative CAGR) -> unusable.
    for idx in range(3):
        _add_rejected_candidate(
            db,
            f"unusable_cagr_{idx}",
            "evorun_fallback",
            failures=["CAGR -5.0% < 15.0%"],
            metrics={
                "sharpe": 1.2,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": 350,
                "cagr": -0.05,
            },
        )
    # 2 candidates failed min_trades narrowly (265, 275 < 300) -> safely relaxable.
    for idx, trades in enumerate((265, 275)):
        _add_rejected_candidate(
            db,
            f"relaxable_trades_{idx}",
            "evorun_fallback",
            failures=[f"Trade Count {trades} < 300"],
            metrics={
                "sharpe": 1.3,
                "max_drawdown": 0.06,
                "hit_rate": 0.54,
                "n_trades": trades,
                "cagr": 0.20,
            },
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.06,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.17,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].threshold_key == "min_trades"
    assert outcomes[0].current_value == 300.0


def test_fold_only_drawdown_prefers_exact_stored_fold_drawdown_over_rounded_text(db):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 12, 1, tzinfo=UTC),
    )
    _add_evo_run(
        db,
        "evorun_exact_dd",
        created_at=_WEEK_START,
        config={
            "effective_data_window_start": "2021-01-01T00:00:00+00:00",
            "effective_data_window_end": "2026-05-01T00:00:00+00:00",
        },
    )
    for idx, exact_dd in enumerate((0.106, 0.106)):
        genome_id = f"exact_fold_dd_{idx}"
        db.add(
            models.StrategyGenome(
                id=genome_id,
                generation_id="evorun_exact_dd-gen",
                dsl_json=_SAMPLE_DSL,
                origin=models.GenomeOrigin.SEED,
                validator_passed=False,
                # Rounded text says 11%, whereas exact stored ValidationFold says 10.6%.
                validation_failures=["OOS fold 2/3: Max DD 11% > cap 10%"],
                validation_walk_forward={
                    "checks": [
                        {
                            "name": "aggregate_oos_gate_b",
                            "passed": True,
                            "failures": [],
                            "thresholds": {
                                "sharpe_min": 1.0,
                                "max_drawdown": 0.10,
                                "hit_rate_min": 0.48,
                                "min_trades": 300,
                                "min_cagr": 0.15,
                            },
                            "metrics": {
                                "sharpe": 1.35,
                                "max_drawdown": 0.08,
                                "hit_rate": 0.54,
                                "n_trades": 360,
                                "cagr": 0.20,
                            },
                        }
                    ]
                },
            )
        )
        db.add(
            models.ValidationFold(
                id=f"vf_exact_{idx}",
                genome_id=genome_id,
                fold_index=1,
                is_oos=True,
                fold_start=datetime(2022, 1, 1, tzinfo=UTC),
                fold_end=datetime(2023, 1, 1, tzinfo=UTC),
                passed_gate_b=False,
                sharpe=1.35,
                max_drawdown=-exact_dd,
                hit_rate=0.54,
                n_trades=180,
                cagr=0.20,
            )
        )
    db.commit()

    outcomes = whatif.evaluate_threshold_what_ifs(
        db,
        start=_WEEK_START,
        end=_MONDAY,
        owner_id=None,
        review_key="2026-12-14",
        check_coverage=lambda *_: (True, None),
        backtest_fn=lambda **_: {
            "metrics": {
                "sharpe": 1.2,
                "max_drawdown": -0.07,
                "hit_rate": 0.53,
                "n_trades": 40,
                "cagr": 0.17,
            }
        },
    )
    assert len(outcomes) == 1
    assert outcomes[0].status == "evaluated"
    assert outcomes[0].threshold_key == "max_drawdown"
    assert outcomes[0].proposed_value == pytest.approx(0.106, abs=1e-4)


def test_clamp_window_mid_history_what_if_logs_and_keeps_longest_valid_span(db, caplog):
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2019, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 1, tzinfo=UTC),
    )
    whatif.record_what_if_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        window=whatif.AuditedWindow(
            start=datetime(2021, 1, 1, tzinfo=UTC),
            end=datetime(2021, 7, 1, tzinfo=UTC),
        ),
        threshold_key="min_trades",
        review_key="2026-12-14",
        genome_ids=["g_mid"],
        status="evaluated",
    )
    db.commit()

    with caplog.at_level("WARNING"):
        clamped = _clamp_window_to_data(
            db,
            instrument="EUR_USD",
            granularity="H4",
            requested_window=(
                datetime(2019, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 1, tzinfo=UTC),
            ),
        )
    assert clamped is not None
    assert clamped[0] > datetime(2021, 7, 1, tzinfo=UTC)
    assert clamped[1] == datetime(2026, 1, 1, tzinfo=UTC)
    assert any(
        "narrowed by 1 recorded what-if window(s)" in rec.message
        and "requested=2019-01-01" in rec.message
        and "effective=2021-07-01" in rec.message
        for rec in caplog.records
    )


def test_clamp_window_mid_history_what_if_refuses_when_remaining_spans_too_short(
    db, caplog
):
    # Total span is 500 days; a 90-day what-if right in the middle leaves ~205-day halves,
    # each shorter than 2 * FINAL_HOLDOUT (366 days).
    _seed_candles_span(
        db,
        pair="EUR_USD",
        timeframe="H4",
        start=datetime(2024, 1, 1, tzinfo=UTC),
        end=datetime(2025, 5, 16, tzinfo=UTC),
    )
    whatif.record_what_if_window(
        db,
        pair="EUR_USD",
        timeframe="H4",
        window=whatif.AuditedWindow(
            start=datetime(2024, 7, 25, tzinfo=UTC),
            end=datetime(2024, 10, 23, tzinfo=UTC),
        ),
        threshold_key="min_trades",
        review_key="2026-12-14",
        genome_ids=["g_short"],
        status="evaluated",
    )
    db.commit()

    with caplog.at_level("WARNING"):
        clamped = _clamp_window_to_data(
            db,
            instrument="EUR_USD",
            granularity="H4",
            requested_window=(
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2025, 5, 16, tzinfo=UTC),
            ),
        )
    assert clamped is None
    assert any(
        "Refusing rolling evolution window" in rec.message
        and "minimum 366 days" in rec.message
        for rec in caplog.records
    )
