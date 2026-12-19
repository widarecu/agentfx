"""Replay validation on passing genomes trading on paper or in the queue."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator
from copy import copy
from dataclasses import asdict
from datetime import UTC, datetime
from math import isclose, isfinite

from pydantic import ValidationError
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from agentfx.agents.validator import HoldoutEvidence, ValidationResult, ValidatorAgent
from agentfx.api import models
from agentfx.api.core.config import settings
from agentfx.api.services.evolution import (
    SqlAlchemyPersister,
    holdout_spec_key,
    validation_fold_values,
)
from agentfx.core.dsl.grammar import StrategySpec
from agentfx.core.gates import GATE_B_THRESHOLDS, evaluate_gate_b
from agentfx.core.position_sizing import MAX_LEVERAGE, configured_leverage
from agentfx.core.validation import WalkForwardFold, oos_window
from agentfx.integrations.revalidation_output import FIDELITY_REPORT_NOTE
from agentfx.services.backtest import (
    IncompleteCandleWindow,
    VerifiedGap,
    reuse_candles,
    run_backtest_from_db,
)


class ReplayUnavailable(ValueError):
    pass


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _candidates(genome_ids: list[str] | None):
    genome, run = models.StrategyGenome, models.Run
    owner = models.EvolutionRun.created_by
    touched = select(run.id).where(
        run.strategy_genome_id == genome.id, run.user_id == owner
    )
    trading = (
        select(run.id)
        .where(
            run.strategy_genome_id == genome.id,
            run.environment == models.RunEnvironment.PAPER,
            run.status == models.RunStatus.RUNNING,
        )
        .exists()
    )
    query = (
        select(genome, models.EvolutionRun, trading.label("trading"))
        .join(models.Generation, models.Generation.id == genome.generation_id)
        .join(models.EvolutionRun, models.EvolutionRun.id == models.Generation.run_id)
        .where(
            genome.validator_passed.is_(True),
            or_(trading, owner.is_not(None) & ~touched.exists()),
        )
    )
    return query if genome_ids is None else query.where(genome.id.in_(genome_ids))


def eligible_genome_ids(db: Session, genome_ids: list[str] | None = None) -> list[str]:
    genome_id = models.StrategyGenome.id
    return list(
        db.scalars(
            _candidates(genome_ids).with_only_columns(genome_id).order_by(genome_id)
        )
    )


def _original_folds(rows: list[models.ValidationFold]) -> list[WalkForwardFold]:
    folds = [
        WalkForwardFold(
            row.fold_index, _utc(row.fold_start), _utc(row.fold_end), row.is_oos
        )
        for row in rows
    ]
    if (
        not any(f.is_oos for f in folds)
        or all(f.is_oos for f in folds)
        or any(f.start >= f.end or f.index != i for i, f in enumerate(folds))
        or any(
            a.end != b.start or (a.is_oos and not b.is_oos)
            for a, b in zip(folds, folds[1:])
        )
    ):
        raise ReplayUnavailable("missing or inconsistent original validation folds")
    return folds


def _original_holdout(
    db: Session, genome: models.StrategyGenome, run: models.EvolutionRun
) -> models.HoldoutEvaluation | None:
    claim = models.HoldoutEvaluation
    config = run.config_json
    start, end = config.get("holdout_window_start"), config.get("holdout_window_end")
    if start is None and end is None:
        return None
    if not isinstance(start, str) or not isinstance(end, str):
        raise ReplayUnavailable("incomplete original holdout window")
    try:
        window = (
            _utc(datetime.fromisoformat(start)),
            _utc(datetime.fromisoformat(end)),
        )
    except ValueError as exc:
        raise ReplayUnavailable("invalid original holdout window") from exc
    original = db.scalar(
        select(claim).where(
            claim.genome_id == genome.id,
            claim.spec_key == holdout_spec_key(genome.dsl_json),
            claim.instrument == run.instrument,
            claim.granularity == run.granularity,
            claim.holdout_start == window[0],
            claim.holdout_end == window[1],
        )
    )
    if original is None:
        raise ReplayUnavailable("no sealed holdout claim for this genome and window")
    return original


def _replay(
    db: Session,
    genome: models.StrategyGenome,
    run: models.EvolutionRun,
    folds: list[WalkForwardFold],
    on_verified_gap: Callable[[VerifiedGap], None],
) -> tuple[ValidationResult, models.HoldoutEvaluation | None]:
    spec = _stored_spec(genome, run)
    inputs, _ = _today_inputs(run)
    validator, require_successful_backtests = _validator(on_verified_gap)
    result = _validate_folds(validator, spec, folds, inputs, collect_dsr_sample=True)
    require_successful_backtests()
    claim = _today_gates(
        db, genome, run, folds, validator, result, inputs, require_successful_backtests
    )
    return result, claim


def _stored_spec(genome, run):
    if run.imported_from_run_id is not None:
        raise ReplayUnavailable(
            "import did not preserve the original backtest inputs or sealed holdout"
        )
    try:
        spec_json = genome.dsl_json
        return StrategySpec.from_stored_genome(
            json.loads(spec_json) if isinstance(spec_json, str) else spec_json
        )
    except (ValidationError, json.JSONDecodeError) as exc:
        raise ReplayUnavailable("missing or invalid strategy spec") from exc


def _today_inputs(run):
    config = run.config_json
    spreads = config.get("effective_spread_pips_per_pair") or {}
    spread = spreads.get(run.instrument)
    source = f"effective_spread_pips_per_pair[{run.instrument}]"
    if spread is None:
        spread = config.get("effective_spread_pips")
        source = "effective_spread_pips"
    if spread is None:
        spread = config.get("spread_pips")
        source = "spread_pips"
    if spread is None:
        raise ReplayUnavailable("no recorded spread for this run")
    inputs = {
        "instrument": run.instrument,
        "granularity": run.granularity,
        "leverage": MAX_LEVERAGE,
        "spread_pips": spread,
        "gate_b_overrides": (
            {"min_cagr": config["min_cagr_pct"]} if "min_cagr_pct" in config else None
        ),
    }
    if config.get("account_balance") is not None:
        inputs["account_balance"] = config["account_balance"]
    return inputs, f"EvolutionRun.config_json.{source}"


def _validator(on_verified_gap):
    backtest_error = None

    def backtest(**kwargs):
        nonlocal backtest_error
        try:
            return run_backtest_from_db(
                **{
                    **kwargs,
                    "require_complete_coverage": True,
                    "on_verified_gap": on_verified_gap,
                }
            )
        except FileNotFoundError as exc:
            backtest_error = f"missing candles for {kwargs['start']} to {kwargs['end']}"
            if isinstance(exc, IncompleteCandleWindow):
                backtest_error += f" ({exc})"
            raise ReplayUnavailable(backtest_error) from None
        except Exception as exc:
            backtest_error = (
                f"backtest failed for {kwargs['start']} to {kwargs['end']} "
                f"({type(exc).__name__}); see validator logs"
            )
            raise ReplayUnavailable(backtest_error) from exc

    def require_successful_backtests():
        if backtest_error:
            raise ReplayUnavailable(backtest_error)

    return ValidatorAgent(backtest_fn=backtest), require_successful_backtests


def _validate_folds(validator, spec, folds, inputs, *, collect_dsr_sample=False):
    return validator.validate(
        spec,
        start=folds[0].start,
        end=folds[-1].end,
        original_folds=folds,
        collect_dsr_sample=collect_dsr_sample,
        **inputs,
    )


def _today_gates(
    db,
    genome,
    run,
    folds,
    validator,
    result,
    inputs,
    require_successful_backtests,
    *,
    trials=None,
):
    oos = oos_window(folds)
    if trials is None:
        trials = _trial_count(db, run, folds)
    if not trials:
        raise ReplayUnavailable("no historical validation attempts for the OOS window")
    result.apply_dsr(trial_count=trials, threshold=settings.AFX_DSR_THRESHOLD)
    if result.validator_passed:
        with reuse_candles():
            result.apply_robustness(validator.evaluate_robustness(result, **inputs))
        require_successful_backtests()

    claim = None
    if result.validator_passed:
        claim = _original_holdout(db, genome, run)
        if claim is None:
            result.apply_holdout(
                HoldoutEvidence.unavailable(
                    "Sealed holdout unavailable: no final holdout was reserved for the original run"
                )
            )
        elif claim.passed is not True:
            result.apply_holdout(
                HoldoutEvidence(
                    status="blocked",
                    reason="Sealed holdout already used without a pass",
                )
            )
        else:
            holdout = (_utc(claim.holdout_start), _utc(claim.holdout_end))
            if holdout[0] < oos[1] or holdout[1] <= holdout[0]:
                raise ReplayUnavailable(
                    "original sealed holdout overlaps validation or is empty"
                )
            holdout_evidence = validator.evaluate_holdout(
                result.spec, holdout_window=holdout, oos=oos, **inputs
            )
            require_successful_backtests()
            if holdout_evidence.status == "error":
                raise ReplayUnavailable("sealed holdout backtest did not complete")
            result.apply_holdout(holdout_evidence)
    return claim


def _trial_count(db, run, folds):
    return SqlAlchemyPersister(db).count_validation_attempts(
        run.instrument, run.granularity, oos_window(folds)
    )


def _replacement(genome, old_folds, result):
    evidence = {
        "validator_passed": result.validator_passed,
        "validation_failures": result.validation_failures,
        "validation_dsr": asdict(result.dsr) if result.dsr else None,
        "validation_robustness": asdict(result.robustness)
        if result.robustness
        else None,
        "validation_holdout": asdict(result.holdout) if result.holdout else None,
    }
    new_folds = []
    folds_changed = False
    for old, evaluated in zip(old_folds, result.folds, strict=True):
        values = validation_fold_values(genome.id, evaluated)
        for name in ("regime_volatility", "regime_trend", "regime_direction"):
            values[name] = getattr(old, name)
        folds_changed |= any(
            (
                _utc(getattr(old, name))
                if isinstance(value, datetime)
                else getattr(old, name)
            )
            != value
            for name, value in values.items()
        )
        new_folds.append(values)
    changed = folds_changed or any(getattr(genome, k) != v for k, v in evidence.items())
    return changed, evidence, new_folds


def _format_verified_gaps(gaps: set[VerifiedGap]) -> str:
    return (
        "; ".join(
            f"{gap.instrument} {gap.timeframe} {gap.start.isoformat()} to {gap.end.isoformat()}"
            for gap in sorted(gaps)
        )
        or "none"
    )


_FOLD_METRICS = (
    "sharpe",
    "cagr",
    "max_drawdown",
    "hit_rate",
    "n_trades",
    "net_pnl_dollars",
)
_ABS_TOLERANCE = 1e-6
_EXECUTION_CHANGES = (
    ("wick_gap_fills", datetime(2026, 11, 20, 11, 42, 49, tzinfo=UTC), "d755622"),
    ("wick_spread_triggers", datetime(2026, 11, 21, 5, 39, 33, tzinfo=UTC), "fda3808"),
    ("catastrophic_min_hold", datetime(2026, 12, 3, 0, 7, 3, tzinfo=UTC), "e1f0b30"),
)
_DRAWDOWN_MAGNITUDE = datetime(2026, 11, 12, 0, 6, 51, tzinfo=UTC)  # f80af4b
_FOLD_FLOOR = datetime(2026, 11, 25, 12, 19, 54, tzinfo=UTC)  # 374ecf1
_LEVERAGE_CAP = datetime(2026, 12, 6, 20, 41, 54, tzinfo=UTC)  # fc137ae


def _finite(value):
    return value if isinstance(value, (int, float)) and isfinite(value) else None


def _fold_comparison(old, original, today):
    metrics = {}
    for name in _FOLD_METRICS:
        stored = _finite(getattr(old, name, None))
        replay = _finite(original.metrics.get(name)) if original else None
        current = _finite(today.metrics.get(name)) if today else None
        if name == "net_pnl_dollars":
            if original and original.metrics.get("n_trades") == 0:
                replay = 0
            if today and today.metrics.get("n_trades") == 0:
                current = 0
        agrees = None
        if stored is not None and replay is not None:
            agrees = isclose(
                stored,
                replay,
                rel_tol=0.0,
                abs_tol=(0.0 if name == "n_trades" else _ABS_TOLERANCE),
            )
        metrics[name] = {
            "stored": stored,
            "original": replay,
            "today": current,
            "agrees": agrees,
        }
    return {
        "index": old.fold_index,
        "start": _utc(old.fold_start),
        "end": _utc(old.fold_end),
        "is_oos": old.is_oos,
        "stored_at": _utc(old.created_at),
        "metrics": metrics,
    }


def _agreement(periods):
    checks = [
        metric["agrees"]
        for period in periods
        for name, metric in period["metrics"].items()
        if name != "net_pnl_dollars"  # original ValidationFold never saved it
    ]
    if any(agrees is False for agrees in checks):
        return "mismatch"
    if not checks or any(agrees is None for agrees in checks):
        return "not checked"
    return "match"


def _original_inputs(run, old_folds, today, spec):
    config = run.config_json
    validated = min(_utc(row.created_at) for row in old_folds)
    inputs = dict(today)
    if validated >= _LEVERAGE_CAP:
        inputs["leverage"] = configured_leverage(config)
    else:
        try:
            inputs["leverage"] = int(config.get("leverage", 30))
        except (TypeError, ValueError) as exc:
            raise ReplayUnavailable("invalid original leverage") from exc
    inputs["account_balance"] = float(config.get("account_balance", 10_000.0))
    inputs["gate_b_overrides"] = {"min_cagr": float(config.get("min_cagr_pct", 0.15))}

    changes = {}
    for name, merged, commit in _EXECUTION_CHANGES:
        applied = validated >= merged
        inputs[name] = applied
        affects_spec = (
            bool(spec.exit.min_hold_bars)
            if name == "catastrophic_min_hold"
            else spec.exit.eval_mode == "wick"
        )
        changes[name] = {
            "value": applied,
            "source": f"ValidationFold.created_at compared to {commit} ({merged.isoformat()})",
            "applies_to_spec": affects_spec,
        }
    return inputs, changes, validated


def _base_gates(result, inputs, *, magnitude, fold_floor):
    metrics = dict(result.oos_aggregate_metrics)
    drawdown = metrics.get("max_drawdown")
    # Before f80af4b a negative drawdown was compared directly to the cap.
    if not magnitude and drawdown is not None and drawdown < 0:
        metrics["max_drawdown"] = 0.0
    _, failures = evaluate_gate_b(metrics, overrides=inputs["gate_b_overrides"])
    if fold_floor:
        failures += result.fold_failures
    return failures


def _describe_inputs(
    *, inputs, run, spread_source, leverage_source, execution, trials, trial_source
):
    config = run.config_json
    return {
        "instrument": {"value": run.instrument, "source": "EvolutionRun.instrument"},
        "granularity": {"value": run.granularity, "source": "EvolutionRun.granularity"},
        "spread_pips": {"value": inputs["spread_pips"], "source": spread_source},
        "account_balance": {
            "value": inputs.get("account_balance", 10_000.0),
            "source": (
                "EvolutionRun.config_json.account_balance"
                if "account_balance" in inputs
                and config.get("account_balance") is not None
                else "10,000 USD default in evolution_runner and run_backtest_from_db"
            ),
        },
        "leverage": {"value": inputs["leverage"], "source": leverage_source},
        "min_cagr": {
            "value": (inputs["gate_b_overrides"] or GATE_B_THRESHOLDS)["min_cagr"],
            "source": (
                "EvolutionRun.config_json.min_cagr_pct (fraction)"
                if "min_cagr_pct" in config
                else "evolution_runner default (fraction)"
                if inputs["gate_b_overrides"]
                else "Gate B default (no override supplied)"
            ),
        },
        "trial_count": {"value": trials, "source": trial_source},
        "holdout_window": {
            "value": [
                config.get("holdout_window_start"),
                config.get("holdout_window_end"),
            ],
            "source": "EvolutionRun.config_json.holdout_window_start/end; only an original claim can be replayed",
        },
        "execution": execution,
    }


def _first_failing_change(
    validator,
    spec,
    folds,
    original,
    today,
    original_inputs,
    today_inputs,
    changes,
    validated,
    require_successful_backtests,
    stored,
):
    if (
        stored["passed"] is not True
        or stored["failures"]
        or (stored["dsr"] and stored["dsr"].get("passed") is not True)
        or any(
            stored[gate] and stored[gate].get("status") != "passed"
            for gate in ("robustness", "holdout")
        )
    ):
        return None, "Stored validation evidence does not show an original pass", []
    magnitude = validated >= _DRAWDOWN_MAGNITUDE
    original_floor = validated >= _FOLD_FLOOR
    failures = _base_gates(
        original, original_inputs, magnitude=magnitude, fold_floor=original_floor
    )
    if failures:
        return (
            None,
            "Original-settings replay already fails its reconstructed base gates",
            failures,
        )
    old_dsr = stored["dsr"] or {}
    trial_count = old_dsr.get("trial_count")
    dsr_threshold = old_dsr.get("threshold")
    has_old_dsr = isinstance(trial_count, int) and isinstance(
        dsr_threshold, (int, float)
    )

    def dsr_failure(result):
        result.apply_dsr(trial_count=trial_count, threshold=dsr_threshold)
        return [] if result.dsr.passed else [result.dsr.reason]

    if has_old_dsr and (failures := dsr_failure(original)):
        return (
            None,
            "Historical DSR did not reproduce on the original-settings replay",
            failures,
        )
    if not magnitude:
        failures = _base_gates(
            original, original_inputs, magnitude=True, fold_floor=original_floor
        )
        if failures:
            return "drawdown magnitude", None, failures
    staged = dict(original_inputs)
    simulation_steps = [
        (name, True)
        for name, details in changes.items()
        if not details["value"] and details["applies_to_spec"]
    ]
    if original_inputs["leverage"] != today_inputs["leverage"]:
        simulation_steps.append(("leverage", today_inputs["leverage"]))
    for index, (name, value) in enumerate(simulation_steps):
        staged[name] = value
        if index == len(simulation_steps) - 1:
            latest = today
        else:
            latest = _validate_folds(
                validator, spec, folds, staged, collect_dsr_sample=has_old_dsr
            )
            require_successful_backtests()
        failures = _base_gates(
            latest, staged, magnitude=True, fold_floor=original_floor
        )
        if failures:
            return name, None, failures
        if has_old_dsr:
            if latest is today:
                # Keep today's separately reported verdict and DSR evidence intact.
                latest = copy(today)
            if failures := dsr_failure(latest):
                return name, None, failures
    failures = _base_gates(
        today, today_inputs, magnitude=True, fold_floor=original_floor
    )
    if failures:
        if staged["gate_b_overrides"] != today_inputs["gate_b_overrides"]:
            return "growth override", None, failures
        return (
            None,
            "Today's metrics fail Gate B, but no isolated input change explained why",
            failures,
        )
    if today.fold_failures:
        return "per-period floor", None, today.fold_failures
    if today.dsr and not today.dsr.passed:
        if has_old_dsr and trial_count != today.dsr.trial_count:
            same_threshold = copy(today)
            same_threshold.apply_dsr(
                trial_count=today.dsr.trial_count, threshold=dsr_threshold
            )
            if not same_threshold.dsr.passed:
                return "Deflated Sharpe trial count", None, [same_threshold.dsr.reason]
            return "Deflated Sharpe threshold", None, [today.dsr.reason]
        if has_old_dsr and dsr_threshold != today.dsr.threshold:
            return "Deflated Sharpe threshold", None, [today.dsr.reason]
        return "Deflated Sharpe", None, [today.dsr.reason]
    if today.robustness and not today.robustness.passed:
        if stored["robustness"]:
            return (
                None,
                "Robustness also ran originally; its first causal input change is not isolated",
                [today.robustness.reason],
            )
        return "parameter robustness", None, [today.robustness.reason]
    if today.holdout and not today.holdout.passed:
        if stored["holdout"]:
            return (
                None,
                "The sealed holdout also ran originally; its first causal input change is not isolated",
                [today.holdout.reason],
            )
        return "sealed holdout", None, [today.holdout.reason]
    return None, "No single change isolated", []


def _fidelity_strategy(db, genome, run, old_folds, report):
    folds = _original_folds(old_folds)
    spec = _stored_spec(genome, run)
    today_inputs, spread_source = _today_inputs(run)
    original_dsr = genome.validation_dsr or {}
    original = today = None
    stage = {}
    errors = {}
    gaps: set[VerifiedGap] = set()
    report["errors"] = errors
    report["inputs"] = {
        "common": {
            "test_periods": "ValidationFold.fold_start/fold_end/is_oos (see periods)",
            "strategy_spec": "StrategyGenome.dsl_json parsed by StrategySpec.from_stored_genome",
            "candle_data": "current stored candles; original candle snapshot not retained",
            "financing": "current cached instrument rates; original rates not retained",
            "slippage_pips_per_side": 0.0,
            "trade_ledger_metrics": True,
        }
    }
    report["spec_exit_mode"] = spec.exit.eval_mode
    report["min_hold_bars"] = spec.exit.min_hold_bars
    try:
        original_inputs, changes, validated = _original_inputs(
            run, old_folds, today_inputs, spec
        )
        report["inputs"]["original"] = _describe_inputs(
            inputs=original_inputs,
            run=run,
            spread_source=spread_source,
            leverage_source="EvolutionRun.config_json.leverage or worker default 30; cap from fc137ae inferred from ValidationFold.created_at, not a recorded deployment SHA",
            execution=changes,
            trials=original_dsr.get("trial_count"),
            trial_source="StrategyGenome.validation_dsr.trial_count (null if no DSR evidence saved)",
        )
        validator, require_successful_backtests = _validator(gaps.add)
        original = _validate_folds(
            validator,
            spec,
            folds,
            original_inputs,
            collect_dsr_sample=bool(original_dsr),
        )
        require_successful_backtests()
    except (ReplayUnavailable, ValueError, TypeError) as exc:
        errors["original"] = str(exc)

    trials = _trial_count(db, run, folds)
    configured = run.config_json.get("leverage")
    report["inputs"]["today"] = _describe_inputs(
        inputs=today_inputs,
        run=run,
        spread_source=spread_source,
        leverage_source="core.position_sizing.MAX_LEVERAGE (existing revalidation rules)",
        execution={
            name: {"value": True, "source": "run_backtest_from_db"}
            for name, _, _ in _EXECUTION_CHANGES
        },
        trials=trials,
        trial_source="ValidationAttempt rows sharing the original OOS window for this pair and granularity",
    )
    report["inputs"]["today"]["configured_leverage"] = {
        "value": configured,
        "source": "EvolutionRun.config_json.leverage",
    }
    if configured is not None and configured != MAX_LEVERAGE:
        report["inputs"]["today"]["leverage"]["note"] = (
            "Configured leverage differs; today's rules replay at MAX_LEVERAGE."
        )
    try:
        validator, require_successful_backtests = _validator(gaps.add)
        today = _validate_folds(
            validator, spec, folds, today_inputs, collect_dsr_sample=True
        )
        require_successful_backtests()
        _today_gates(
            db,
            genome,
            run,
            folds,
            validator,
            today,
            today_inputs,
            require_successful_backtests,
            trials=trials,
        )
        report["today_verdict"] = "pass" if today.validator_passed else "fail"
    except ReplayUnavailable as exc:
        errors["today"] = str(exc)
    if today is not None:
        stage = {
            "overall_oos_metrics": {
                name: _finite(today.oos_aggregate_metrics.get(name))
                for name in _FOLD_METRICS
            },
            "failures": today.validation_failures,
            "dsr": asdict(today.dsr) if today.dsr else None,
            "robustness": "not reached"
            if today.robustness is None
            else ("pass" if today.robustness.passed else "fail"),
            "holdout": asdict(today.holdout)
            if today.holdout
            else {
                "status": "not reached",
                "reason": "earlier gate failed or did not complete",
            },
        }
    report["today_evidence"] = stage
    report["verified_empty_gaps"] = _format_verified_gaps(gaps)
    report["periods"] = [
        _fold_comparison(
            old,
            original.folds[i] if original else None,
            today.folds[i] if today else None,
        )
        for i, old in enumerate(old_folds)
    ]
    report["agreement"] = _agreement(report["periods"])
    if report["today_verdict"] == "fail":
        if report["agreement"] != "match":
            report["attribution_unavailable"] = (
                "Original-settings metrics were not reproduced"
            )
        elif original and today:
            try:
                change, reason, failures = _first_failing_change(
                    validator,
                    spec,
                    folds,
                    original,
                    today,
                    original_inputs,
                    today_inputs,
                    changes,
                    validated,
                    require_successful_backtests,
                    report["stored"],
                )
                report.update(
                    first_failing_change=change,
                    attribution_unavailable=reason,
                    first_change_failures=failures,
                )
            except ReplayUnavailable as exc:
                report["attribution_unavailable"] = str(exc)


def fidelity_lines(
    db: Session,
    genome_ids: list[str] | None = None,
    *,
    counts: Counter[str] | None = None,
) -> Iterator[str]:
    yield FIDELITY_REPORT_NOTE
    rows = db.execute(_candidates(genome_ids).order_by(models.StrategyGenome.id)).all()
    if counts is None:
        counts = Counter()
    found = set()
    for genome, run, trading in rows:
        genome_id = genome.id
        found.add(genome_id)
        report = {
            "genome_id": genome_id,
            "group": "trading on paper" if trading else "queued",
            "agreement": "not checked",
            "today_verdict": "not checked",
            "first_failing_change": None,
        }
        try:
            with db.begin_nested():
                old_folds = list(genome.validation_folds)
                imported = run.imported_from_run_id is not None
                report["stored"] = {
                    "passed": genome.validator_passed,
                    "failures": None if imported else genome.validation_failures,
                    "dsr": genome.validation_dsr,
                    "robustness": genome.validation_robustness,
                    "holdout": genome.validation_holdout,
                    "source": "StrategyGenome validation columns; periods from ValidationFold",
                    "net_pnl_dollars": None,
                    "net_pnl_note": "Not stored in ValidationFold; excluded from agreement",
                }
                report["periods"] = [
                    _fold_comparison(old, None, None) for old in old_folds
                ]
                try:
                    _fidelity_strategy(db, genome, run, old_folds, report)
                except ReplayUnavailable as exc:
                    report["reason"] = str(exc)
                line = json.dumps(report, default=_json_value, allow_nan=False)
        except Exception as exc:
            report = {
                "genome_id": genome_id,
                "group": report["group"],
                "agreement": "not checked",
                "today_verdict": "error",
                "first_failing_change": None,
                "reason": f"Unexpected fidelity replay error ({type(exc).__name__})",
            }
            line = json.dumps(report)
        counts[report["today_verdict"]] += 1
        counts["processed"] += 1
        yield (
            f"{genome_id}: stored PASS; original-settings {report['agreement']}; "
            f"today {report['today_verdict']}"
        )
        yield line
    for genome_id in sorted(set(genome_ids or ()) - found):
        counts["not checked"] += 1
        yield json.dumps(
            {
                "genome_id": genome_id,
                "agreement": "not checked",
                "today_verdict": "not checked",
                "reason": "not eligible (not passing, not trading/queued, or not found)",
            }
        )
    yield (
        f"Dry run: {counts['pass']} pass, {counts['fail']} fail, "
        f"{counts['not checked']} not checked, {counts['error']} errors. "
        "No validation results changed."
    )


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported fidelity output type: {type(value).__name__}")


def revalidate(
    db: Session, *, apply: bool = False, genome_ids: list[str] | None = None
) -> int:
    candidate = _candidates(genome_ids)
    ids = eligible_genome_ids(db, genome_ids)
    db.rollback()
    counts: Counter[str] = Counter()
    trading_failures = []
    distinct_gaps: set[VerifiedGap] = set()
    if genome_ids:
        for genome_id in sorted(set(genome_ids) - set(ids)):
            print(
                f"{genome_id}: not eligible (not passing, not trading/queued, or not found)"
            )

    for genome_id in ids:
        with db.begin():
            query = candidate.where(models.StrategyGenome.id == genome_id)
            if apply:
                query = query.with_for_update(of=models.StrategyGenome)
            row = db.execute(query).one_or_none()
            if row is None:
                continue
            genome, run, trading = row
            group = "trading on paper" if trading else "queued"
            old_folds = list(genome.validation_folds)
            used_gaps: set[VerifiedGap] = set()
            try:
                result, claim = _replay(
                    db, genome, run, _original_folds(old_folds), used_gaps.add
                )
            except ReplayUnavailable as exc:
                counts["skipped"] += 1
                print(f"{genome_id}: PASS -> NOT CHECKED | [{group}] {exc}")
                continue
            finally:
                distinct_gaps.update(used_gaps)
                if used_gaps:
                    print(
                        f"{genome_id}: verified empty gaps used in replay coverage: "
                        + _format_verified_gaps(used_gaps)
                    )
            changed, evidence, new_folds = _replacement(genome, old_folds, result)
            if apply and changed:
                db.execute(
                    delete(models.ValidationFold).where(
                        models.ValidationFold.genome_id == genome_id
                    )
                )
                db.add_all(models.ValidationFold(**values) for values in new_folds)
                for name, value in evidence.items():
                    setattr(genome, name, value)
                if (
                    claim is not None
                    and result.holdout
                    and result.holdout.status == "failed"
                ):
                    claim.passed = False
        verdict = "PASS" if result.validator_passed else "FAIL"
        counts[verdict] += 1
        counts["changed"] += changed
        if trading and not result.validator_passed:
            trading_failures.append(genome_id)
        reasons = "; ".join(result.validation_failures) or "none"
        print(f"{genome_id}: PASS -> {verdict} | failed rules: {reasons} [{group}]")

    if trading_failures:
        print("Failing genomes with running paper runs: " + ", ".join(trading_failures))
    mode = "Apply" if apply else "Dry run"
    print(
        f"{mode}: {counts['PASS']} pass, {counts['FAIL']} fail, {counts['skipped']} skipped, "
        f"{counts['changed']} {'replaced' if apply else 'would replace'}, "
        f"{counts['PASS'] + counts['FAIL'] - counts['changed']} unchanged."
    )
    print("Distinct verified empty gaps used: " + _format_verified_gaps(distinct_gaps))
    return int(counts["skipped"] > 0)
