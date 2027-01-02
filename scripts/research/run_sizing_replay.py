"""Research-only paired replay of stop-risk and training-calibrated sizing."""

from __future__ import annotations

import argparse
import json
import math
import os
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import pstdev
from typing import Any
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS
from agentfx.api.workers.market_calendar import NEW_YORK, market_closure_at
from agentfx.core.metrics import (
    daily_equity_from_trade_ledger,
    summarize_from_trade_ledger,
)
from agentfx.core.position_sizing import DEFAULT_LEVERAGE, MAX_LEVERAGE
from agentfx.services import backtest

CLEAN_START = datetime(2020, 10, 19, tzinfo=UTC)
CLEAN_END = datetime(2021, 12, 20, tzinfo=UTC)
MIN_ACTIVE_DAYS = 20
Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class VolCalibration:
    scale_factor: float
    realized_annual_vol: float
    active_days: int
    clamped: bool


@dataclass(frozen=True)
class ReplayMetrics:
    sharpe: float
    cagr: float
    total_return: float
    max_drawdown: float
    trades: int
    avg_units: float


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    search_id: str
    pair: str
    timeframe: str
    strategy: dict[str, Any]
    spread_pips: float
    leverage: int


class InsufficientTraining(ValueError):
    pass


def _positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


def calibrate_vol_scale(
    daily_returns: list[float],
    *,
    target_annual_vol: float = 0.10,
    vol_floor: float = 0.02,
    min_active_days: int = MIN_ACTIVE_DAYS,
    max_scale: float = 5.0,
) -> VolCalibration:
    if not all(map(_positive, (target_annual_vol, vol_floor, max_scale))):
        raise ValueError(
            "target volatility, volatility floor and max scale must be positive and finite"
        )
    if min_active_days < 1:
        raise ValueError("minimum active days must be positive")
    if not all(math.isfinite(value) for value in daily_returns):
        raise ValueError("training daily returns must be finite")
    active_days = sum(value != 0 for value in daily_returns)
    if active_days < min_active_days:
        raise InsufficientTraining(
            f"need {min_active_days} active training days; found {active_days}"
        )
    realized = pstdev(daily_returns) * math.sqrt(252)
    raw_scale = target_annual_vol / max(realized, vol_floor)
    return VolCalibration(
        min(raw_scale, max_scale),
        realized,
        active_days,
        realized < vol_floor or raw_scale > max_scale,
    )


def compute_vol_targeted_units(
    base_units: int,
    scale_factor: float,
    *,
    balance: float,
    notional_per_unit: float,
    max_leverage: float,
) -> int:
    if not all(
        math.isfinite(value)
        for value in (scale_factor, balance, notional_per_unit, max_leverage)
    ):
        raise ValueError("sizing inputs must be finite")
    if notional_per_unit <= 0:
        raise ValueError("notional per unit must be positive")
    if min(base_units, scale_factor, balance, max_leverage) <= 0:
        return 0
    return math.floor(
        min(base_units * scale_factor, balance * max_leverage / notional_per_unit)
    )


def summarize_replay_delta(
    before: ReplayMetrics, after: ReplayMetrics
) -> dict[str, Any]:
    v1, v2 = asdict(before), asdict(after)
    return {
        "v1_stop_risk": v1,
        "v2_platform_vol_target": v2,
        "delta_v2_minus_v1": {key: v2[key] - value for key, value in v1.items()},
    }


def _utc_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "expected an ISO-8601 timestamp with timezone"
        ) from exc
    if timestamp.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamp must have an explicit timezone")
    return timestamp.astimezone(UTC)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db-url",
        default=os.environ.get("DATABASE_URL"),
        help="PostgreSQL URL; defaults to DATABASE_URL",
    )
    parser.add_argument("--snapshot-json", required=True, type=Path)
    parser.add_argument(
        "--candidate-ids",
        required=True,
        nargs="+",
        help="Full genome IDs in the saved snapshot",
    )
    parser.add_argument("--train-start", required=True, type=_utc_timestamp)
    parser.add_argument("--train-end", required=True, type=_utc_timestamp)
    parser.add_argument("--test-start", default=CLEAN_START, type=_utc_timestamp)
    parser.add_argument("--test-end", default=CLEAN_END, type=_utc_timestamp)
    parser.add_argument("--target-vol", default=0.10, type=float)
    parser.add_argument("--vol-floor", default=0.02, type=float)
    parser.add_argument("--max-scale", default=5.0, type=float)
    parser.add_argument("--balance", default=10_000.0, type=float)
    parser.add_argument("--output-json", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.db_url:
        parser.error("set DATABASE_URL or supply --db-url")
    if (
        not args.train_start
        < args.train_end
        <= args.test_start
        < args.test_end
        <= CLEAN_END
    ):
        parser.error(
            "require train-start < train-end <= test-start < test-end <= 2021-12-20T00:00:00Z"
        )
    if not all(
        map(_positive, (args.target_vol, args.vol_floor, args.max_scale, args.balance))
    ):
        parser.error(
            "target volatility, volatility floor, max scale and balance must be positive and finite"
        )
    if len(set(args.candidate_ids)) != len(args.candidate_ids):
        parser.error("candidate IDs must be distinct")
    return args


def select_candidates(
    snapshot: dict[str, Any], candidate_ids: Sequence[str]
) -> list[Candidate]:
    selected: dict[str, Candidate] = {}
    wanted = set(candidate_ids)
    for search in snapshot["searches"]:
        for row in snapshot["candidates"].get(search["id"], []):
            candidate_id = row["id"]
            if candidate_id not in wanted:
                continue
            if candidate_id in selected or not row.get("strategy"):
                raise ValueError(f"ambiguous or missing strategy for {candidate_id}")
            spread = search.get("spread_pips")
            if (
                not isinstance(spread, (float, int))
                or not math.isfinite(spread)
                or spread < 0
            ):
                raise ValueError(
                    f"missing or invalid recorded spread for {candidate_id}"
                )
            gearing = search.get("leverage")
            if gearing is None:
                gearing = DEFAULT_LEVERAGE
            if (
                isinstance(gearing, bool)
                or not isinstance(gearing, (int, float))
                or not 1 <= gearing <= MAX_LEVERAGE
                or int(gearing) != gearing
            ):
                raise ValueError(
                    f"recorded leverage outside the supported range for {candidate_id}"
                )
            selected[candidate_id] = Candidate(
                candidate_id,
                search["id"],
                search["pair"],
                search["timeframe"],
                row["strategy"],
                float(spread),
                int(gearing),
            )
    missing = wanted - selected.keys()
    if missing:
        raise ValueError(f"candidate IDs not found: {', '.join(sorted(missing))}")
    return [selected[candidate_id] for candidate_id in candidate_ids]


def load_candles(
    db: Connection, pair: str, timeframe: str, window: Window
) -> pd.DataFrame:
    start, end = window
    seconds = GRANULARITY_SECONDS.get(timeframe)
    if seconds is None:
        raise ValueError(f"unknown candle granularity: {timeframe}")
    if timeframe in ("D", "W", "M"):
        offset = {
            "D": pd.DateOffset(days=1),
            "W": pd.DateOffset(weeks=1),
            "M": pd.DateOffset(months=1),
        }[timeframe]
        latest_open = (pd.Timestamp(end).tz_convert(NEW_YORK) - offset).tz_convert(UTC)
    else:
        latest_open = pd.Timestamp(end - timedelta(seconds=seconds))
    rows = db.execute(
        text(
            "SELECT timestamp, open, high, low, close, COALESCE(volume, 0) AS volume "
            "FROM candles WHERE exchange = 'oanda' AND complete IS TRUE "
            "AND instrument = :pair AND timeframe = :timeframe "
            "AND timestamp >= :start AND timestamp < :end ORDER BY timestamp"
        ),
        {"pair": pair, "timeframe": timeframe, "start": start, "end": end},
    )
    candles = pd.DataFrame(rows.fetchall(), columns=list(rows.keys()))
    candles.index = pd.DatetimeIndex(pd.to_datetime(candles.pop("timestamp"), utc=True))
    candles = candles.loc[candles.index <= latest_open]
    if candles.index.has_duplicates:
        raise ValueError(f"duplicate candles for {pair} {timeframe}")
    backtest._check_candle_coverage(candles.index, timeframe, start, latest_open)
    return candles


def _run_backtest(
    candidate: Candidate,
    candles: pd.DataFrame,
    balance: float,
    calibration: VolCalibration | None = None,
) -> list[dict[str, Any]]:
    original_size = backtest._dsl_position_size

    def apply_scale(
        strat: Any,
        instrument: str,
        price: float,
        capital: float,
        leverage: int,
        *,
        require_whole_unit: bool = False,
    ) -> tuple[int, bool]:
        assert calibration is not None
        base_units, _ = original_size(
            strat,
            instrument,
            price,
            capital,
            leverage,
            require_whole_unit=require_whole_unit,
        )
        units = compute_vol_targeted_units(
            base_units,
            calibration.scale_factor,
            balance=capital,
            notional_per_unit=backtest._notional_usd_per_unit(instrument, price),
            max_leverage=leverage,
        )
        return units, units < math.floor(base_units * calibration.scale_factor)

    with (
        patch.object(backtest, "load_price_df_from_db", return_value=candles),
        patch.object(backtest, "_lookup_financing_rates", return_value=(None, None)),
        patch.object(
            backtest,
            "_dsl_position_size",
            new=original_size if calibration is None else apply_scale,
        ),
    ):
        result = backtest.run_backtest_from_db(
            instrument=candidate.pair,
            granularity=candidate.timeframe,
            start=candles.index[0].to_pydatetime(),
            end=candles.index[-1].to_pydatetime(),
            strategy_name="dsl",
            strategy_params={"spec": candidate.strategy},
            spread_pips=candidate.spread_pips,
            account_balance=balance,
            leverage=candidate.leverage,
            capture_signals=True,
        )
    return [trade for trade in result["trades"] if trade["position_size"] > 0]


def training_daily_returns(
    trades: list[dict[str, Any]],
    balance: float,
    candles: pd.DataFrame,
) -> list[float]:
    equity = daily_equity_from_trade_ledger(
        trades,
        starting_balance=balance,
        window_start=candles.index[0],
        window_end=candles.index[-1],
    )
    if equity.min() <= 0:
        raise ValueError("training account ran out of equity")
    previous = balance
    returns: list[float] = []
    for day, value in equity.items():
        if (
            market_closure_at(day)[0]
            and market_closure_at(day + timedelta(days=1, microseconds=-1))[0]
        ):
            continue
        returns.append(float(value / previous - 1))
        previous = float(value)
    return returns


def _metrics(
    trades: list[dict[str, Any]], balance: float, candles: pd.DataFrame
) -> ReplayMetrics:
    result = summarize_from_trade_ledger(
        trades,
        starting_balance=balance,
        window_start=candles.index[0],
        window_end=candles.index[-1],
    )
    return ReplayMetrics(
        result["sharpe"],
        result["cagr"],
        result["total_return"],
        result["max_drawdown"],
        len(trades),
        sum(row["position_size"] for row in trades) / len(trades) if trades else 0.0,
    )


def run_replay(
    db: Connection, snapshot: dict[str, Any], args: argparse.Namespace
) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    candidates = select_candidates(snapshot, args.candidate_ids)
    groups = dict.fromkeys(
        (candidate.pair, candidate.timeframe) for candidate in candidates
    )
    for pair, timeframe in groups:
        frames = {}
        for label in ("train", "test"):
            window = (getattr(args, f"{label}_start"), getattr(args, f"{label}_end"))
            try:
                frames[label] = load_candles(db, pair, timeframe, window)
            except backtest.IncompleteCandleWindow as exc:
                raise ValueError(f"{pair} {timeframe} {label} window: {exc}") from exc
        train, test = frames["train"], frames["test"]
        for candidate in candidates:
            if (candidate.pair, candidate.timeframe) != (pair, timeframe):
                continue
            row = {
                "candidate_id": candidate.candidate_id,
                "search_id": candidate.search_id,
                "pair": pair,
                "timeframe": timeframe,
                "leverage": candidate.leverage,
                "spread_pips": candidate.spread_pips,
            }
            rows[candidate.candidate_id] = row
            before = _metrics(
                _run_backtest(candidate, test, args.balance), args.balance, test
            )
            training = _run_backtest(candidate, train, args.balance)
            try:
                calibration = calibrate_vol_scale(
                    training_daily_returns(training, args.balance, train),
                    target_annual_vol=args.target_vol,
                    vol_floor=args.vol_floor,
                    max_scale=args.max_scale,
                )
            except InsufficientTraining as exc:
                row.update(
                    calibration_error=str(exc),
                    v1_stop_risk=asdict(before),
                    v2_platform_vol_target=None,
                    delta_v2_minus_v1=None,
                )
                continue
            after = _metrics(
                _run_backtest(candidate, test, args.balance, calibration),
                args.balance,
                test,
            )
            row.update(
                calibration=asdict(calibration), **summarize_replay_delta(before, after)
            )
    return {
        "snapshot_as_of": snapshot.get("as_of"),
        "train_window": [args.train_start.isoformat(), args.train_end.isoformat()],
        "test_window": [args.test_start.isoformat(), args.test_end.isoformat()],
        "target_annual_vol": args.target_vol,
        "vol_floor": args.vol_floor,
        "max_scale": args.max_scale,
        "min_active_days": MIN_ACTIVE_DAYS,
        "starting_balance": args.balance,
        "financing": 0.0,
        "slippage_pips_per_side": 0.0,
        "candidates": [rows[candidate.candidate_id] for candidate in candidates],
    }


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        snapshot = json.loads(args.snapshot_json.read_text(encoding="utf-8"))
        engine = create_engine(args.db_url)
        try:
            if engine.dialect.name != "postgresql":
                raise ValueError("the read-only replay requires PostgreSQL")
            with engine.begin() as db:
                db.execute(text("SET TRANSACTION READ ONLY"))
                report = run_replay(db, snapshot, args)
        finally:
            engine.dispose()
        args.output_json.write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
    except SQLAlchemyError:
        raise SystemExit(
            "replay database operation failed; no results written"
        ) from None
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"replay failed: {exc}") from None


if __name__ == "__main__":
    main()
