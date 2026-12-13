"""Validator agent tests with a mocked backtest function.

The integrity property under test: Gate B is enforced **only on the OOS
fold**. Training-fold metrics are recorded but do not gate promotion.
A genome that fails Gate B on every training fold but passes it on OOS
should be marked `validator_passed=True`.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from agentfx.agents.validator import (
    FoldEvaluation,
    HoldoutEvidence,
    RobustnessEvidence,
    ValidationResult,
    ValidatorAgent,
)
from agentfx.core.dsl import (
    Comparison,
    EntryConditions,
    ExitRules,
    IndicatorCall,
    SizeRules,
    StrategySpec,
)
from agentfx.core.dsl.seeds import MA_CROSSOVER_SEED, RSI_MEAN_REVERSION_SEED
from agentfx.core.validation import (
    WalkForwardFold,
    make_rolling_walk_forward_folds,
    oos_window,
    split_final_holdout,
)


def _utc(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


def _passing_metrics(sharpe: float = 1.5) -> dict:
    """Metrics that pass Gate B."""
    return {
        "sharpe": sharpe,
        "max_drawdown": 0.05,
        "hit_rate": 0.55,
        "n_trades": 500,
        "cagr": 0.20,  # 20% net annualised — above the 15% Gate B floor
    }


def _failing_metrics(sharpe: float = 0.3) -> dict:
    """Metrics that fail Gate B (insufficient trades)."""
    return {
        "sharpe": sharpe,
        "max_drawdown": 0.05,
        "hit_rate": 0.55,
        "n_trades": 100,  # < 300 required
        "cagr": 0.20,
    }


def _backtest_returning(metrics_per_fold: list[dict]) -> MagicMock:
    """Build a mock backtest_fn whose i-th call returns metrics_per_fold[i]."""
    side_effect = [{"metrics": m} for m in metrics_per_fold]
    return MagicMock(side_effect=side_effect)


@pytest.mark.parametrize(
    "original_folds",
    [[], [WalkForwardFold(0, _utc(2024, 1, 1), _utc(2025, 1, 1), False)]],
)
def test_validate_rejects_original_folds_without_oos(original_folds):
    backtest = MagicMock()
    with pytest.raises(ValueError, match="must include training and OOS"):
        ValidatorAgent(backtest_fn=backtest).validate(
            MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2025, 1, 1),
            original_folds=original_folds,
        )
    backtest.assert_not_called()


@pytest.mark.parametrize("fold_sharpe", [1.5, 0.9])
def test_full_oos_dsr_adds_to_gate_b(fold_sharpe):
    def backtest(**kwargs):
        if not kwargs.get("require_full_window"):
            return {"metrics": _passing_metrics(sharpe=fold_sharpe)}
        start = kwargs["start"]
        assert start >= _utc(2024, 9, 1)
        assert kwargs["end"] == _utc(2025, 1, 1) - timedelta(microseconds=1)
        assert kwargs["capture_signals"] is True
        balance = 10_000
        trades = []
        for day in range((kwargs["end"].date() - start.date()).days + 1):
            pnl = balance * (0.0026 + (-1) ** day * 0.01)
            trades.append(
                {
                    "exit_timestamp": start + timedelta(days=day),
                    "net_pnl_dollars": pnl,
                }
            )
            balance += pnl
        return {"sizing": {"starting_balance": 10_000}, "trades": trades}

    agent = ValidatorAgent()
    fn = MagicMock(side_effect=backtest)

    def validate(count):
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2025, 1, 1),
            backtest_fn=fn,
            collect_dsr_sample=True,
        )
        assert fn.call_args.kwargs["start"] == result.oos_evaluations[0].fold.start
        result.apply_dsr(trial_count=count, threshold=0.95)
        return result

    few = validate(1)
    many = validate(3_075)
    assert fn.call_count == 2 * 9  # eight folds and one full OOS pass per evaluation
    assert few.dsr.passed is True
    assert few.validator_passed is (fold_sharpe >= 1.0)
    assert many.validator_passed is False
    assert few.dsr.raw_sharpe == many.dsr.raw_sharpe
    assert few.dsr.sharpe_bar < few.dsr.raw_sharpe < many.dsr.sharpe_bar
    assert many.dsr.reason in many.validation_failures
    assert "3075 trials" in many.dsr.reason


def test_full_oos_dsr_excludes_fully_closed_fx_days():
    fn = MagicMock(
        return_value={
            "metrics": _passing_metrics(),
            "sizing": {"starting_balance": 10_000},
            "trades": [
                {"exit_timestamp": _utc(2024, 9, 16), "net_pnl_dollars": 100},
                {"exit_timestamp": _utc(2024, 9, 17), "net_pnl_dollars": -50},
            ],
        }
    )
    result = ValidatorAgent().validate(
        spec=MA_CROSSOVER_SEED,
        instrument="EUR_USD",
        start=_utc(2024, 1, 1),
        end=_utc(2025, 1, 1),
        backtest_fn=fn,
        collect_dsr_sample=True,
    )
    # Sept 13–Dec 31 includes 16 closed Saturdays. Sundays and Christmas Day
    # reopen in the evening, and open days without trades still count.
    assert result.dsr_sample.size == 94


def test_full_oos_without_returns_fails_explicitly():
    fn = MagicMock(
        return_value={
            "metrics": _passing_metrics(),
            "sizing": {"starting_balance": 10_000},
            "trades": [],
        }
    )
    result = ValidatorAgent().validate(
        spec=MA_CROSSOVER_SEED,
        instrument="EUR_USD",
        start=_utc(2024, 1, 1),
        end=_utc(2024, 5, 1),
        backtest_fn=fn,
        collect_dsr_sample=True,
    )
    result.apply_dsr(trial_count=12, threshold=0.95)
    assert result.validator_passed is False
    assert result.dsr.probability is None
    assert "no measurable variation" in result.validation_failures[0]


# ─────────────────────────────────────────────────────────────────────────
# Validator basics
# ─────────────────────────────────────────────────────────────────────────


class TestValidatorBasics:
    def test_default_geometry_is_three_train_five_oos(self) -> None:
        # v0.4.0 default — 3 training folds + 5 OOS folds = 8 total
        agent = ValidatorAgent()
        assert agent.n_train_folds == 3
        assert agent.n_oos_folds == 5
        assert agent.k == 8  # back-compat shim sums them

    def test_legacy_k_maps_to_kfold_geometry(self) -> None:
        # Passing k=K maps to n_train_folds=K-1, n_oos_folds=1 — identical
        # fold layout to the v0.3.0 design so existing callers don't break
        agent = ValidatorAgent(k=4)
        assert agent.n_train_folds == 3
        assert agent.n_oos_folds == 1
        assert agent.k == 4

    def test_custom_k(self) -> None:
        agent = ValidatorAgent(k=6)
        assert agent.k == 6
        assert agent.n_train_folds == 5
        assert agent.n_oos_folds == 1

    def test_k_below_two_raises(self) -> None:
        with pytest.raises(ValueError, match="k must be >= 2"):
            ValidatorAgent(k=1)

    def test_agent_type(self) -> None:
        assert ValidatorAgent().agent_type == "validator"


class TestValidateInputs:
    def test_missing_spec_fails(self) -> None:
        agent = ValidatorAgent()
        ok, errs = agent.validate_inputs(
            instrument="EUR_USD", start=_utc(2024, 1, 1), end=_utc(2024, 5, 1)
        )
        assert ok is False
        assert any("spec" in e for e in errs)

    def test_non_strategy_spec_fails(self) -> None:
        agent = ValidatorAgent()
        ok, errs = agent.validate_inputs(
            spec="not a spec",
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
        )
        assert ok is False
        assert any("StrategySpec" in e for e in errs)

    def test_full_inputs_ok(self) -> None:
        agent = ValidatorAgent()
        ok, errs = agent.validate_inputs(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
        )
        assert ok is True
        assert errs == []


# ─────────────────────────────────────────────────────────────────────────
# Walk-forward execution
# ─────────────────────────────────────────────────────────────────────────


class TestValidate:
    def test_calls_backtest_per_fold(self) -> None:
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            granularity="M1",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        assert backtest.call_count == 4
        assert len(result.folds) == 4

    def test_passes_full_dsl_spec_via_strategy_params(self) -> None:
        agent = ValidatorAgent(k=2)
        backtest = _backtest_returning([_passing_metrics()] * 2)
        agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 3, 1),
            backtest_fn=backtest,
        )
        # Each call must dispatch via the DSL path
        for call in backtest.call_args_list:
            kwargs = call.kwargs
            assert kwargs["strategy_name"] == "dsl"
            assert "spec" in kwargs["strategy_params"]
            assert kwargs["strategy_params"]["spec"]["version"] == 1

    def test_each_fold_gets_its_own_date_range(self) -> None:
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        # Extract (start, end) pairs from call args
        ranges = [(c.kwargs["start"], c.kwargs["end"]) for c in backtest.call_args_list]
        # Contiguous: fold[i].end == fold[i+1].start
        for i in range(3):
            assert ranges[i][1] == ranges[i + 1][0]
        # First starts at input start, last ends at input end
        assert ranges[0][0] == _utc(2024, 1, 1)
        assert ranges[3][1] == _utc(2024, 5, 1)

    def test_oos_fold_is_marked(self) -> None:
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        oos_folds = [fe for fe in result.folds if fe.is_oos]
        assert len(oos_folds) == 1
        # OOS is the LAST fold by index
        assert oos_folds[0].fold.index == 3


# ─────────────────────────────────────────────────────────────────────────
# Gate B integrity — the whole point of this agent
# ─────────────────────────────────────────────────────────────────────────


class TestGateBIntegrity:
    def test_passes_when_oos_passes(self) -> None:
        # All training folds also pass — straightforward case
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        assert result.validator_passed is True
        assert result.validation_failures == []

    def test_fails_when_oos_fails(self) -> None:
        # All training folds pass, OOS fails — must fail validation
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning(
            [
                _passing_metrics(),
                _passing_metrics(),
                _passing_metrics(),
                _failing_metrics(),
            ]
        )
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        assert result.validator_passed is False
        assert len(result.validation_failures) > 0
        # The failure must reference Trade Count (the failing dimension)
        assert any("Trade Count" in f for f in result.validation_failures)

    def test_passes_when_only_training_fails_but_oos_passes(self) -> None:
        # KEY INTEGRITY TEST — Gate B is enforced ONLY on OOS, training
        # folds are informational. A genome that randomly underperformed
        # on early folds but works on the held-out OOS still validates.
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning(
            [
                _failing_metrics(),
                _failing_metrics(),
                _failing_metrics(),
                _passing_metrics(),
            ]
        )
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        assert result.validator_passed is True
        assert result.validation_failures == []
        # But training-fold failures are still RECORDED for the audit trail
        train_evals = [fe for fe in result.folds if not fe.is_oos]
        assert all(fe.passed_gate_b is False for fe in train_evals)
        assert all(len(fe.gate_b_failures) > 0 for fe in train_evals)

    def test_fails_when_oos_fails_even_if_training_passes(self) -> None:
        # Conversely: training looked good but OOS doesn't generalize.
        # This is exactly the failure mode walk-forward validation exists
        # to catch.
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning(
            [
                _passing_metrics(),
                _passing_metrics(),
                _passing_metrics(),
                _failing_metrics(0.2),
            ]
        )
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        assert result.validator_passed is False

    def test_oos_evaluation_property_returns_held_out_fold(self) -> None:
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        oos_eval = result.oos_evaluation
        assert isinstance(oos_eval, FoldEvaluation)
        assert oos_eval.is_oos is True


# ─────────────────────────────────────────────────────────────────────────
# Run() — BaseAgent contract wrapper
# ─────────────────────────────────────────────────────────────────────────


class TestRunWrapper:
    def test_returns_failed_on_invalid_input(self) -> None:
        agent = ValidatorAgent()
        result = agent.run(
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            # missing spec
        )
        assert result.status == "failed"
        assert result.errors

    def test_returns_success_on_oos_pass(self) -> None:
        agent = ValidatorAgent(k=2)
        backtest = _backtest_returning([_passing_metrics()] * 2)
        result = agent.run(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 3, 1),
            backtest_fn=backtest,
        )
        assert result.status == "success"
        assert result.outputs["validator_passed"] is True

    def test_returns_partial_on_oos_fail(self) -> None:
        agent = ValidatorAgent(k=2)
        backtest = _backtest_returning([_passing_metrics(), _failing_metrics()])
        result = agent.run(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 3, 1),
            backtest_fn=backtest,
        )
        # "partial" because the validation completed but didn't pass
        assert result.status == "partial"
        assert result.outputs["validator_passed"] is False

    def test_outputs_include_per_fold_metrics(self) -> None:
        agent = ValidatorAgent(k=4)
        backtest = _backtest_returning([_passing_metrics()] * 4)
        result = agent.run(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 5, 1),
            backtest_fn=backtest,
        )
        fold_metrics = result.outputs["fold_metrics"]
        assert len(fold_metrics) == 4
        assert fold_metrics[3]["is_oos"] is True
        assert fold_metrics[0]["is_oos"] is False
        for fm in fold_metrics:
            assert "metrics" in fm
            assert "sharpe" in fm["metrics"]


# ─────────────────────────────────────────────────────────────────────────
# Multiple genomes — orchestrator-style usage
# ─────────────────────────────────────────────────────────────────────────


class TestMultipleGenomes:
    def test_validate_two_genomes_independently(self) -> None:
        # Verify the agent is reusable across genomes (no shared mutable
        # state between calls).
        agent = ValidatorAgent(k=2)
        backtest_a = _backtest_returning([_passing_metrics()] * 2)
        result_a = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 3, 1),
            backtest_fn=backtest_a,
        )

        backtest_b = _backtest_returning([_passing_metrics(), _failing_metrics()])
        result_b = agent.validate(
            spec=RSI_MEAN_REVERSION_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 3, 1),
            backtest_fn=backtest_b,
        )

        assert result_a.validator_passed is True
        assert result_b.validator_passed is False
        # The two ValidationResult objects must hold their own data
        assert result_a.spec == MA_CROSSOVER_SEED
        assert result_b.spec == RSI_MEAN_REVERSION_SEED


# ─────────────────────────────────────────────────────────────────────────
# Rolling walk-forward (v0.4.0 default) — median aggregation
# ─────────────────────────────────────────────────────────────────────────


class TestRollingValidation:
    def _build_agent_default(self) -> ValidatorAgent:
        # Default geometry: 3 train folds + 5 OOS folds = 8 backtest calls
        return ValidatorAgent()

    def test_runs_eight_backtests_at_default_geometry(self) -> None:
        agent = self._build_agent_default()
        # 8 folds → 8 backtest calls. Mix passing + failing per-fold; the
        # verdict goes through aggregation.
        per_fold = [_passing_metrics() for _ in range(8)]
        fn = _backtest_returning(per_fold)
        agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=fn,
        )
        assert fn.call_count == 8

    def test_passes_when_majority_of_oos_folds_pass(self) -> None:
        agent = self._build_agent_default()
        # Folds 0,1,2 = training (don't gate). Folds 3-7 = OOS.
        # 4 of 5 OOS pass, 1 fails → median Sharpe still strong, validator passes.
        oos_metrics = [
            _passing_metrics(sharpe=1.5),  # OOS-1 pass
            _passing_metrics(sharpe=1.6),  # OOS-2 pass
            _failing_metrics(sharpe=0.3),  # OOS-3 fail (low n_trades)
            _passing_metrics(sharpe=1.4),  # OOS-4 pass
            _passing_metrics(sharpe=1.7),  # OOS-5 pass
        ]
        train_metrics = [_passing_metrics() for _ in range(3)]
        fn = _backtest_returning(train_metrics + oos_metrics)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=fn,
        )
        # Median Sharpe across OOS = 1.5 (passes); n_trades summed = 4×500+100 = 2100 (passes)
        assert result.validator_passed is True
        # Aggregate metrics are surfaced for the UI
        assert result.oos_aggregate_metrics["sharpe"] == pytest.approx(1.5, abs=0.01)
        assert result.oos_aggregate_metrics["n_trades"] == 2100

    def test_fails_when_median_oos_sharpe_below_threshold(self) -> None:
        agent = self._build_agent_default()
        # All training folds pass spectacularly; OOS median is negative
        # — exactly the pattern the 2026-06-07 analysis identified
        train_metrics = [_passing_metrics(sharpe=2.5) for _ in range(3)]
        oos_metrics = [
            _passing_metrics(sharpe=-1.1),
            _passing_metrics(sharpe=-0.8),
            _passing_metrics(sharpe=-1.5),  # median = -1.1
            _passing_metrics(sharpe=-1.0),
            _passing_metrics(sharpe=-1.3),
        ]
        fn = _backtest_returning(train_metrics + oos_metrics)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=fn,
        )
        assert result.validator_passed is False
        # Median is robust to the worst slice — even the -1.5 doesn't drag it past -1.1
        assert result.oos_aggregate_metrics["sharpe"] == pytest.approx(-1.1, abs=0.01)

    def test_oos_aggregate_n_trades_is_sum_not_median(self) -> None:
        agent = self._build_agent_default()
        # Each OOS fold has 100 trades; total should be 500 (sum), not 100 (median)
        train = [_passing_metrics() for _ in range(3)]
        oos = [
            {
                "sharpe": 1.5,
                "max_drawdown": 0.05,
                "hit_rate": 0.55,
                "n_trades": 100,
                "cagr": 0.2,
            }
            for _ in range(5)
        ]
        fn = _backtest_returning(train + oos)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=fn,
        )
        # 5 OOS × 100 trades = 500 total — passes the 300 minimum
        assert result.oos_aggregate_metrics["n_trades"] == 500
        assert result.validator_passed is True
        assert all(fe.passed_gate_b for fe in result.oos_evaluations)
        assert all(not fe.gate_b_failures for fe in result.oos_evaluations)

    def test_legacy_k_path_still_uses_single_oos_fold(self) -> None:
        # Back-compat: k=4 → 3 train + 1 OOS. Median of one value is that value.
        agent = ValidatorAgent(k=4)
        metrics = [_failing_metrics()] * 3 + [_passing_metrics()]
        fn = _backtest_returning(metrics)
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=fn,
        )
        # Behaviour identical to v0.3.0 K=4 — passes because the single OOS passes
        assert result.validator_passed is True
        assert fn.call_count == 4

    def test_oos_evaluations_property_returns_only_oos_folds(self) -> None:
        agent = self._build_agent_default()
        per_fold = [_passing_metrics() for _ in range(8)]
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=_backtest_returning(per_fold),
        )
        assert len(result.oos_evaluations) == 5
        for fe in result.oos_evaluations:
            assert fe.is_oos is True

    def test_oos_evaluation_property_returns_median_fold(self) -> None:
        # Back-compat property: when there's >1 OOS fold, return the one
        # whose Sharpe sits at the median
        agent = self._build_agent_default()
        train = [_passing_metrics() for _ in range(3)]
        oos = [
            _passing_metrics(sharpe=0.5),
            _passing_metrics(sharpe=1.0),
            _passing_metrics(sharpe=2.0),  # median
            _passing_metrics(sharpe=3.0),
            _passing_metrics(sharpe=4.0),
        ]
        result = agent.validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=_backtest_returning(train + oos),
        )
        assert result.oos_evaluation.metrics["sharpe"] == 2.0


# ─────────────────────────────────────────────────────────────────────────
# Every OOS fold must be profitable (AFX-49)
# ─────────────────────────────────────────────────────────────────────────


class TestEveryOosFoldProfitable:
    """The median aggregate alone let a genome pass while most OOS folds
    failed Gate B. Every OOS fold must now be net profitable after costs
    and within the drawdown cap, on top of Gate B on the aggregate."""

    def _validate(
        self,
        oos_metrics: list[dict],
        gate_b_overrides: dict[str, float] | None = None,
    ) -> ValidationResult:
        train = [_passing_metrics() for _ in range(3)]
        return ValidatorAgent().validate(
            spec=MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=_utc(2024, 1, 1),
            end=_utc(2024, 12, 31),
            backtest_fn=_backtest_returning(train + oos_metrics),
            gate_b_overrides=gate_b_overrides,
        )

    def test_fails_when_most_oos_folds_fail_gate_b(self) -> None:
        # 3 of 5 OOS folds fail Gate B (two lose money, one breaches the
        # drawdown cap), yet every median clears Gate B.
        oos = [
            {**_passing_metrics(), "cagr": -0.10},
            {**_passing_metrics(), "max_drawdown": -0.25, "cagr": 0.30},
            {**_passing_metrics(), "cagr": -0.05},
            {**_passing_metrics(), "cagr": 0.30},
            {**_passing_metrics(), "cagr": 0.30},
        ]
        result = self._validate(oos)
        assert sum(not fe.passed_gate_b for fe in result.oos_evaluations) == 3
        aggregate = result.oos_aggregate_metrics
        assert aggregate["cagr"] == pytest.approx(0.30)
        assert result.validator_passed is False
        assert len(result.validation_failures) == 3
        assert result.fold_failures == result.validation_failures
        assert any("OOS fold 1/5" in f for f in result.validation_failures)
        assert any("OOS fold 2/5" in f for f in result.validation_failures)
        assert any("OOS fold 3/5" in f for f in result.validation_failures)

    def test_fails_when_one_oos_fold_loses_money(self) -> None:
        oos = [_passing_metrics() for _ in range(4)]
        oos.insert(2, {**_passing_metrics(), "cagr": -0.01})
        result = self._validate(oos)
        assert result.validator_passed is False
        assert result.validation_failures == [
            "OOS fold 3/5: CAGR -1.0% is not profitable"
        ]
        failed_fold = result.oos_evaluations[2]
        assert failed_fold.passed_gate_b is False
        assert failed_fold.gate_b_failures == ["CAGR -1.0% is not profitable"]
        aggregate, *floors = result.walk_forward_checks
        assert aggregate["name"] == "aggregate_oos_gate_b"
        assert aggregate["passed"] is True
        assert floors[2] == {
            "name": "oos_fold_floor",
            "fold_index": failed_fold.fold.index,
            "passed": False,
            "failures": failed_fold.gate_b_failures,
            "thresholds": {"cagr_strictly_above": 0, "max_drawdown": 0.10},
        }

    def test_fails_when_one_oos_fold_breaches_drawdown_cap(self) -> None:
        oos = [_passing_metrics() for _ in range(4)]
        oos.append({**_passing_metrics(), "max_drawdown": -0.12})
        result = self._validate(oos)
        assert result.validator_passed is False
        assert result.validation_failures == ["OOS fold 5/5: Max DD 12.0% > cap 10%"]
        failed_fold = result.oos_evaluations[-1]
        assert failed_fold.passed_gate_b is False
        assert failed_fold.gate_b_failures == ["Max DD 12.0% > cap 10%"]

    def test_fold_with_missing_metrics_fails(self) -> None:
        oos = [_passing_metrics() for _ in range(4)] + [{}]
        result = self._validate(oos)
        assert result.validator_passed is False
        assert any("OOS fold 5/5" in f for f in result.validation_failures)
        failed_fold = result.oos_evaluations[-1]
        assert failed_fold.passed_gate_b is False
        assert failed_fold.gate_b_failures == [
            "CAGR -100.0% is not profitable",
            "Max DD 100.0% > cap 10%",
        ]

    def test_per_fold_sharpe_and_hit_rate_do_not_block(self) -> None:
        # One short fold is too noisy to judge on Sharpe or hit rate: a
        # profitable fold within the cap does not block the genome.
        oos = [_passing_metrics() for _ in range(4)]
        oos.append({**_passing_metrics(sharpe=0.4), "hit_rate": 0.40})
        result = self._validate(oos)
        assert result.validator_passed is True
        assert result.validation_failures == []
        assert result.oos_evaluations[-1].passed_gate_b is True
        assert result.oos_evaluations[-1].gate_b_failures == []

    def test_fold_drawdown_cap_honours_override(self) -> None:
        oos = [_passing_metrics() for _ in range(4)]
        oos.append({**_passing_metrics(), "max_drawdown": -0.12})
        result = self._validate(oos, gate_b_overrides={"max_drawdown": 0.15})
        assert result.validator_passed is True
        assert result.oos_evaluations[-1].passed_gate_b is True
        assert result.oos_evaluations[-1].gate_b_failures == []

    def test_fold_drawdown_reason_displays_sub_percent_breach(self) -> None:
        oos = [{**_passing_metrics(), "max_drawdown": -0.005} for _ in range(4)]
        oos.append({**_passing_metrics(), "max_drawdown": -0.0086})
        result = self._validate(oos, gate_b_overrides={"max_drawdown": 0.00666})
        assert result.oos_evaluations[-1].gate_b_failures == [
            "Max DD 0.86% > cap 0.67%"
        ]
        assert result.validation_failures == ["OOS fold 5/5: Max DD 0.86% > cap 0.67%"]


# ─────────────────────────────────────────────────────────────────────────
# Sealed final holdout (AFX-151)
# ─────────────────────────────────────────────────────────────────────────


class TestSealedHoldout:
    """The latest six months are judged once, apart from the folds."""

    SEARCH, HOLDOUT = split_final_holdout(_utc(2021, 11, 26), _utc(2026, 11, 26))

    def _judge(self, metrics: dict | Exception, **kwargs):
        backtest = MagicMock(
            side_effect=metrics
            if isinstance(metrics, Exception)
            else [{"metrics": metrics}]
        )
        oos = oos_window(make_rolling_walk_forward_folds(*self.SEARCH))
        evidence = ValidatorAgent().evaluate_holdout(
            MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            holdout_window=self.HOLDOUT,
            oos=oos,
            backtest_fn=backtest,
            **kwargs,
        )
        return evidence, backtest

    def test_walk_forward_and_holdout_share_no_candle(self) -> None:
        """Zero leakage: every training, OOS and Deflated Sharpe backtest
        ends at or before the cutoff, and the holdout backtest starts
        after it. The candle loader includes both ends of a window."""
        cutoff = self.HOLDOUT[0]
        backtest = MagicMock(return_value={"metrics": _passing_metrics()})
        ValidatorAgent().validate(
            MA_CROSSOVER_SEED,
            instrument="EUR_USD",
            start=self.SEARCH[0],
            end=self.SEARCH[1],
            backtest_fn=backtest,
            collect_dsr_sample=True,
        )
        assert backtest.call_count == 9  # 3 training + 5 OOS + full OOS
        assert all(c.kwargs["end"] <= cutoff for c in backtest.call_args_list)

        _, holdout_backtest = self._judge(_passing_metrics())
        [call] = holdout_backtest.call_args_list
        assert call.kwargs["start"] > cutoff
        assert call.kwargs["start"] - cutoff == timedelta(microseconds=1)
        assert call.kwargs["end"] == self.HOLDOUT[1]

    def test_passes_gate_b_with_the_trade_minimum_scaled(self) -> None:
        # 4.5 years of search → 30% OOS ≈ 16 months; six months of that
        # (300 × 183 / 492.9 days) needs 112 trades, not Gate B's 300.
        metrics = {**_passing_metrics(), "n_trades": 112}
        evidence, backtest = self._judge(metrics)

        backtest.assert_called_once()
        assert evidence.min_trades == 112
        assert evidence.thresholds["min_trades"] == 112
        assert evidence.passed and evidence.status == "passed"
        assert evidence.failures == []
        assert evidence.metrics == metrics
        assert evidence.window_start == self.HOLDOUT[0].isoformat()
        assert evidence.window_end == self.HOLDOUT[1].isoformat()

    def test_fails_one_trade_short_of_the_scaled_minimum(self) -> None:
        evidence, _ = self._judge({**_passing_metrics(), "n_trades": 111})
        assert evidence.status == "failed" and not evidence.passed
        assert evidence.failures == ["Trade Count 111 < 112"]
        assert evidence.reason == "Sealed holdout failed: Trade Count 111 < 112"

    @pytest.mark.parametrize(
        ("change", "failure"),
        [
            ({"sharpe": 0.99}, "Sharpe 0.99 < 1.0"),
            ({"max_drawdown": -0.11}, "Max DD 11.0% > cap 10%"),
            ({"hit_rate": 0.47}, "Hit Rate 47.0% < 48.0%"),
            ({"cagr": 0.14}, "CAGR +14.0% < 15%"),
        ],
    )
    def test_other_gate_b_bars_are_not_loosened(self, change, failure) -> None:
        evidence, _ = self._judge({**_passing_metrics(), **change})
        assert evidence.status == "failed"
        assert evidence.failures == [failure]

    def test_honours_the_runs_minimum_return(self) -> None:
        evidence, _ = self._judge(
            _passing_metrics(), gate_b_overrides={"min_cagr": 0.25}
        )
        assert evidence.failures == ["CAGR +20.0% < 25%"]

    def test_missing_metrics_fail(self) -> None:
        evidence, _ = self._judge({})
        assert evidence.status == "failed"
        assert len(evidence.failures) == 5

    def test_crashed_backtest_is_an_error_not_a_pass(self) -> None:
        evidence, _ = self._judge(RuntimeError("db down"))
        assert evidence.status == "error" and not evidence.passed
        assert "spent" in evidence.reason

    def test_anything_but_a_pass_rejects_the_genome(self) -> None:
        def result() -> ValidationResult:
            return ValidationResult(
                spec=MA_CROSSOVER_SEED, folds=[], validator_passed=True
            )

        passed = result()
        passed.apply_holdout(HoldoutEvidence(status="passed", reason="ok"))
        assert passed.validator_passed and passed.validation_failures == []

        for status in ("failed", "blocked", "unavailable", "error"):
            rejected = result()
            rejected.apply_holdout(HoldoutEvidence(status=status, reason="why"))
            assert not rejected.validator_passed
            assert rejected.validation_failures == ["why"]


# ─────────────────────────────────────────────────────────────────────────
# ±10% parameter robustness (AFX-153)
# ─────────────────────────────────────────────────────────────────────────


def _rsi_spec(period: float = 10.7525) -> StrategySpec:
    """Shaped like the losing paper genome from AFX-49: RSI period
    10.7525 on both sides."""
    rsi = IndicatorCall(ind="rsi", args=[period])
    return StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=rsi, cmp="<", rhs=30),
            short=Comparison(lhs=rsi, cmp=">", rhs=70),
        ),
        exit=ExitRules(
            stop_pips=20, target_pips=60, max_hold_bars=240, min_hold_bars=5
        ),
        size=SizeRules(risk_pct=0.005),
    )


def _rsi_periods(kwargs: dict) -> list[int]:
    entry = kwargs["strategy_params"]["spec"]["entry"]
    return [int(entry[side]["lhs"]["args"][0]) for side in ("long", "short")]


def _landscape(*, spike: bool):
    """A fake backtest whose OOS results depend on the RSI period the
    strategy runs with (10). On a spike, any other period collapses to a
    loss; on a plateau, results fade gently with distance from 10."""

    def backtest(**kwargs):
        off = max(abs(p - 10) for p in _rsi_periods(kwargs))
        if spike and off:
            sharpe, cagr = 0.3, -0.02
        else:
            sharpe, cagr = 2.0 - 0.1 * off, 0.30 - 0.02 * off
        return {
            "metrics": {
                "sharpe": sharpe,
                "cagr": cagr,
                "max_drawdown": -0.04,
                "hit_rate": 0.55,
                "n_trades": 120,
            }
        }

    return MagicMock(side_effect=backtest)


class TestParameterRobustness:
    SEARCH, HOLDOUT = split_final_holdout(_utc(2021, 11, 26), _utc(2026, 11, 26))

    def _finalist(self, spec: StrategySpec | None = None) -> ValidationResult:
        result = ValidatorAgent().validate(
            spec or _rsi_spec(),
            instrument="EUR_USD",
            start=self.SEARCH[0],
            end=self.SEARCH[1],
            backtest_fn=_landscape(spike=False),
        )
        assert result.validator_passed  # a Gate B finalist
        assert result.oos_aggregate_metrics["sharpe"] == 2.0
        return result

    def _check(self, backtest, result: ValidationResult | None = None, **kwargs):
        result = result or self._finalist()
        evidence = ValidatorAgent().evaluate_robustness(
            result, instrument="EUR_USD", backtest_fn=backtest, **kwargs
        )
        return result, evidence

    def test_fragile_spike_strategy_is_rejected_and_names_the_parameter(self) -> None:
        result, evidence = self._check(_landscape(spike=True))

        assert evidence.status == "failed" and not evidence.passed
        assert evidence.failed_parameters == [
            "entry.long.lhs.args[0]",
            "entry.short.lhs.args[0]",
        ]
        [period] = [
            p for p in evidence.parameters if p.path == "entry.long.lhs.args[0]"
        ]
        assert period.description == "rsi argument 1"
        assert period.baseline_value == 10.7525
        assert [(v.direction, v.value, v.status) for v in period.variants] == [
            ("down", 9, "failed"),
            ("up", 11, "failed"),
        ]
        assert period.variants[0].metrics["sharpe"] == 0.3
        assert period.variants[0].failures == [
            "net return -2.0% is not profitable",
            "Sharpe 0.30 keeps under 50% of baseline 2.00",
            "net return -2.0% keeps under 50% of baseline +30.0%",
        ]
        # Thresholds and exits don't move this strategy: they pass.
        assert all(
            p.passed
            for p in evidence.parameters
            if p.path not in evidence.failed_parameters
        )
        assert evidence.reason.startswith(
            "Parameter robustness failed on 2 of 8 parameters: "
            "entry.long.lhs.args[0] (rsi argument 1) down to 9: "
        )

        result.apply_robustness(evidence)
        assert result.validator_passed is False
        assert result.validation_failures == [evidence.reason]

    def test_stable_plateau_strategy_is_accepted(self) -> None:
        backtest = _landscape(spike=False)
        result, evidence = self._check(backtest)

        assert evidence.status == "passed" and evidence.failed_parameters == []
        assert all(p.passed for p in evidence.parameters)
        # 8 parameters; min_hold_bars 5 → 4/6 and every other one both
        # ways: 16 variants, each on the 5 OOS folds.
        n_variants = sum(len(p.variants) for p in evidence.parameters)
        assert n_variants == 16
        assert backtest.call_count == 16 * 5
        assert evidence.reason == (
            "Parameter robustness passed: 16 ±10% variants of 8 parameters "
            "held up on OOS"
        )
        assert evidence.baseline == {"sharpe": 2.0, "cagr": 0.30}
        assert (evidence.perturbation, evidence.min_retention) == (0.10, 0.5)
        assert evidence.max_drawdown_cap == 0.10

        result.apply_robustness(evidence)
        assert result.validator_passed is True
        assert result.validation_failures == []

    def test_runs_on_the_regular_oos_folds_never_the_sealed_holdout(self) -> None:
        backtest = _landscape(spike=False)
        result, _ = self._check(backtest, spread_pips=0.8, account_balance=5_000)

        folds = {(fe.fold.start, fe.fold.end) for fe in result.oos_evaluations}
        seen = {(c.kwargs["start"], c.kwargs["end"]) for c in backtest.call_args_list}
        assert seen == folds
        assert all(end <= self.HOLDOUT[0] for _, end in seen)
        for call in backtest.call_args_list:
            assert call.kwargs["capture_signals"] is True
            assert call.kwargs["spread_pips"] == 0.8
            assert call.kwargs["account_balance"] == 5_000
            assert call.kwargs["strategy_name"] == "dsl"

    @pytest.mark.parametrize(
        ("variant", "failure"),
        [
            ({"sharpe": 1.0, "cagr": 0.15}, None),  # keeps exactly 50%: holds
            ({"sharpe": 0.99}, "Sharpe 0.99 keeps under 50% of baseline 2.00"),
            ({"cagr": 0.149}, "net return +14.9% keeps under 50% of baseline +30.0%"),
            ({"cagr": 0.0}, "net return +0.0% is not profitable"),
            ({"max_drawdown": -0.101}, "Max DD 10.1% > cap 10%"),
        ],
    )
    def test_pass_rule(self, variant, failure) -> None:
        """Every variant keeps at least half the baseline Sharpe and net
        return, stays profitable after costs and within the 10% cap."""
        base = {
            "sharpe": 2.0,
            "cagr": 0.30,
            "max_drawdown": -0.04,
            "hit_rate": 0.55,
            "n_trades": 120,
        }

        def backtest(**kwargs):
            nudged = _rsi_periods(kwargs)[0] != 10
            return {"metrics": {**base, **variant} if nudged else base}

        _, evidence = self._check(MagicMock(side_effect=backtest))
        [period] = [
            p for p in evidence.parameters if p.path == "entry.long.lhs.args[0]"
        ]
        if failure is None:
            assert evidence.passed
        else:
            assert evidence.failed_parameters == ["entry.long.lhs.args[0]"]
            assert all(failure in v.failures for v in period.variants)

    def test_one_fold_over_the_drawdown_cap_fails_the_variant(self) -> None:
        """The drawdown cap is a hard risk limit: judged on the worst OOS
        fold, not the median."""
        calls = {"n": 0}
        inner = _landscape(spike=False)

        def backtest(**kwargs):
            out = inner(**kwargs)
            if _rsi_periods(kwargs)[0] == 11:
                calls["n"] += 1
                if calls["n"] == 3:
                    out["metrics"] = {**out["metrics"], "max_drawdown": -0.12}
            return out

        _, evidence = self._check(MagicMock(side_effect=backtest))
        [period] = [
            p for p in evidence.parameters if p.path == "entry.long.lhs.args[0]"
        ]
        up = period.variants[1]
        assert up.status == "failed"
        assert up.failures == ["Max DD 12.0% > cap 10%"]
        assert up.metrics["max_drawdown"] == -0.04  # the median looks fine
        assert up.metrics["worst_fold_drawdown"] == 0.12

    def test_honours_the_runs_drawdown_cap(self) -> None:
        _, evidence = self._check(
            _landscape(spike=False), gate_b_overrides={"max_drawdown": 0.03}
        )
        assert evidence.max_drawdown_cap == 0.03
        assert not evidence.passed
        assert all(
            "Max DD 4.0% > cap 3%" in v.failures
            for p in evidence.parameters
            for v in p.variants
        )

    def test_crashed_variant_backtest_fails_closed(self) -> None:
        inner = _landscape(spike=False)

        def backtest(**kwargs):
            if _rsi_periods(kwargs)[1] == 9:
                raise RuntimeError("db down")
            return inner(**kwargs)

        _, evidence = self._check(MagicMock(side_effect=backtest))
        assert evidence.failed_parameters == ["entry.short.lhs.args[0]"]
        [period] = [p for p in evidence.parameters if not p.passed]
        assert [v.status for v in period.variants] == ["error", "passed"]
        assert period.variants[0].failures == ["the backtest failed"]

    def test_invalid_variant_is_recorded_but_not_held_against_the_genome(
        self,
    ) -> None:
        spec = _rsi_spec()
        spec = spec.model_copy(
            update={"exit": spec.exit.model_copy(update={"stop_pips": 57})}
        )
        result, evidence = self._check(
            _landscape(spike=False), result=self._finalist(spec)
        )
        [stop] = [p for p in evidence.parameters if p.path == "exit.stop_pips"]
        assert [(v.direction, v.status) for v in stop.variants] == [
            ("down", "passed"),
            ("up", "invalid"),  # 63 pips would be past the 60-pip target
        ]
        assert stop.passed and evidence.passed

    def test_evidence_is_json_serialisable_for_the_validation_record(self) -> None:
        _, evidence = self._check(_landscape(spike=True))
        record = json.loads(json.dumps(asdict(evidence)))
        assert record["status"] == "failed"
        assert record["failed_parameters"] == evidence.failed_parameters
        assert record["parameters"][0]["variants"][0]["metrics"]["n_trades"] == 600

    def test_anything_but_a_pass_rejects_the_genome(self) -> None:
        def result() -> ValidationResult:
            return ValidationResult(
                spec=MA_CROSSOVER_SEED, folds=[], validator_passed=True
            )

        passed = result()
        passed.apply_robustness(RobustnessEvidence(status="passed", reason="ok"))
        assert passed.validator_passed and passed.validation_failures == []

        for status in ("failed", "error"):
            rejected = result()
            rejected.apply_robustness(RobustnessEvidence(status=status, reason="why"))
            assert not rejected.validator_passed
            assert rejected.validation_failures == ["why"]


def test_robustness_reads_each_oos_fold_from_the_database_once(monkeypatch):
    """With the production backtest, all variants share one candle load
    per OOS fold."""
    import numpy as np
    import pandas as pd

    from agentfx.services import backtest as bt_module

    times = pd.date_range("2024-01-01", periods=400, freq="min", tz="UTC")
    close = 1.1 + np.cumsum(np.random.default_rng(7).normal(0, 0.0002, len(times)))
    df = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1},
        index=times,
    )
    loads: list[tuple] = []

    def load(**kwargs):
        loads.append((kwargs["start"], kwargs["end"]))
        return df

    monkeypatch.setattr(bt_module, "load_price_df_from_db", load)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))
    result = ValidatorAgent().validate(
        _rsi_spec(),
        instrument="EUR_USD",
        start=_utc(2024, 1, 1),
        end=_utc(2025, 1, 1),
        backtest_fn=_landscape(spike=False),
    )

    evidence = ValidatorAgent().evaluate_robustness(
        result, instrument="EUR_USD", spread_pips=0.5
    )

    folds = [(fe.fold.start, fe.fold.end) for fe in result.oos_evaluations]
    assert loads == folds  # 16 variants × 5 folds, 5 loads
    assert sum(len(p.variants) for p in evidence.parameters) == 16
