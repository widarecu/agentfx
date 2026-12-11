"""Replay current validation on passing genomes trading on paper or in the queue.

After this PR deploys, link the Railway CLI to the staging environment.
Confirm the linked project and environment with `railway status`, then run:

    railway ssh --service agentfx -- python scripts/revalidate_genomes.py

Post the dry-run output on AFX-231 before changing anything. Only after Wilson
explicitly approves that summary on the ticket, repeat with `--apply` and the
same `--genome-ids` list if one was supplied. No paper runs are changed.
Keep this manual script for future rule changes; review its scope and replay
inputs before using it again. It is not an entrypoint or a scheduled job.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from agentfx.agents.validator import HoldoutEvidence, ValidationResult, ValidatorAgent
from agentfx.api import models
from agentfx.api.core.config import settings
from agentfx.api.core.database import SessionLocal
from agentfx.api.services.evolution import (
    SqlAlchemyPersister,
    holdout_spec_key,
    validation_fold_values,
)
from agentfx.core.dsl.grammar import StrategySpec
from agentfx.core.position_sizing import MAX_LEVERAGE
from agentfx.core.validation import WalkForwardFold, oos_window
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
    if run.imported_from_run_id is not None:
        raise ReplayUnavailable(
            "import did not preserve the original backtest inputs or sealed holdout"
        )
    try:
        spec_json = genome.dsl_json
        spec = StrategySpec.from_stored_genome(
            json.loads(spec_json) if isinstance(spec_json, str) else spec_json
        )
    except (ValidationError, json.JSONDecodeError) as exc:
        raise ReplayUnavailable("missing or invalid strategy spec") from exc

    config = run.config_json
    spreads = config.get("effective_spread_pips_per_pair") or {}
    spread = spreads.get(run.instrument)
    if spread is None:
        spread = config.get("effective_spread_pips")
    if spread is None:
        spread = config.get("spread_pips")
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

    validator = ValidatorAgent(backtest_fn=backtest)
    result = validator.validate(
        spec,
        start=folds[0].start,
        end=folds[-1].end,
        original_folds=folds,
        collect_dsr_sample=True,
        **inputs,
    )
    require_successful_backtests()
    oos = oos_window(folds)
    trials = SqlAlchemyPersister(db).count_validation_attempts(
        run.instrument, run.granularity, oos
    )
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
                spec, holdout_window=holdout, oos=oos, **inputs
            )
            require_successful_backtests()
            if holdout_evidence.status == "error":
                raise ReplayUnavailable("sealed holdout backtest did not complete")
            result.apply_holdout(holdout_evidence)
    return result, claim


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


def revalidate(
    db: Session, *, apply: bool = False, genome_ids: list[str] | None = None
) -> int:
    candidate = _candidates(genome_ids)
    ids = db.scalars(
        candidate.with_only_columns(models.StrategyGenome.id).order_by(
            models.StrategyGenome.id
        )
    ).all()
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="replace results (default: dry-run)"
    )
    parser.add_argument(
        "--genome-ids", nargs="+", metavar="ID", help="limit to these genome IDs"
    )
    args = parser.parse_args()
    with SessionLocal() as db:
        return revalidate(db, apply=args.apply, genome_ids=args.genome_ids)


if __name__ == "__main__":
    raise SystemExit(main())
