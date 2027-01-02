"""Replay exit variants on real, untouched OHLCV candles from CSV or the app DB.

Example: .venv/bin/python scripts/research/run_exit_ablation.py --candles-csv candles.csv
--input-json evidence.json --pair AUD_USD --timeframe M30 --candidate-id GENOME_ID

Use independently audited candle provenance and coverage. The date guard only
excludes the observed post-reset search windows, not all possible earlier use.
"""

import argparse
import json
import sys
from math import isfinite
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agentfx.core.dsl import StrategySpec  # noqa: E402
from agentfx.core.dsl.indicators import atr  # noqa: E402
from agentfx.core.position_sizing import DEFAULT_LEVERAGE  # noqa: E402
from agentfx.services import backtest  # noqa: E402

CUTOFF = pd.Timestamp("2021-12-20T00:00:00Z")
OHLCV = ["open", "high", "low", "close", "volume"]
ATR_BARS = 14
METRICS = ("sharpe", "cagr", "max_drawdown", "hit_rate", "n_trades", "total_return")


def load_candles(path, *, allow_any_window=False):
    rows = pd.read_csv(path, dtype={"timestamp": str})
    if not {"timestamp", *OHLCV}.issubset(rows.columns):
        raise ValueError("CSV must contain timestamp,open,high,low,close,volume")
    return candle_frame(rows, allow_any_window=allow_any_window)


def candle_frame(rows, *, allow_any_window=False):
    if len(rows) < ATR_BARS:
        raise ValueError(f"Input must contain at least {ATR_BARS} candles")
    index = pd.DatetimeIndex(
        pd.to_datetime(rows["timestamp"], utc=True, format="mixed"), name="timestamp"
    )
    if index.hasnans or not index.is_unique or not index.is_monotonic_increasing:
        raise ValueError("Candle timestamps must be present, unique and increasing")
    if not allow_any_window and index[-1] >= CUTOFF:
        raise ValueError(f"All candles must be strictly before {CUTOFF.isoformat()}")
    candles = rows[OHLCV].astype(float).set_axis(index)
    if (
        not np.isfinite(candles.to_numpy()).all()
        or (candles[OHLCV[:4]] <= 0).any().any()
        or (candles["volume"] < 0).any()
        or (candles["high"] < candles[["open", "close"]].max(axis=1)).any()
        or (candles["low"] > candles[["open", "close"]].min(axis=1)).any()
    ):
        raise ValueError("Input contains invalid OHLCV values")
    return candles


def load_db_candles(pair, timeframe, window_start, window_end):
    from sqlalchemy import select, text

    from agentfx.api.core.database import SessionLocal
    from agentfx.api.models.market_data import Candle

    start, end = (
        pd.to_datetime(bound, utc=True) for bound in (window_start, window_end)
    )
    if pd.isna(start) or pd.isna(end) or not start < end <= CUTOFF:
        raise ValueError(
            f"DB window must satisfy start < end ≤ {CUTOFF.isoformat()} (end exclusive)"
        )
    query = (
        select(
            Candle.timestamp,
            Candle.open,
            Candle.high,
            Candle.low,
            Candle.close,
            Candle.volume,
        )
        .where(
            Candle.exchange == "oanda",
            Candle.instrument == pair,
            Candle.timeframe == timeframe,
            Candle.complete.is_(True),
            Candle.timestamp >= start.to_pydatetime(),
            Candle.timestamp < end.to_pydatetime(),
            Candle.timestamp < CUTOFF.to_pydatetime(),
        )
        .order_by(Candle.timestamp)
    )
    with SessionLocal() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        rows = db.execute(query).all()
    return candle_frame(pd.DataFrame(rows, columns=["timestamp", *OHLCV]))


def median_atr_14_pips(candles, pair):
    pip_size = 0.01 if pair.endswith("_JPY") else 0.0001
    return float(atr(candles, ATR_BARS).iloc[ATR_BARS - 1 :].median() / pip_size)


def build_variants(genome, atr_pips):
    baseline = StrategySpec.from_stored_genome(genome)
    if not isfinite(atr_pips) or atr_pips < 0:
        raise ValueError("ATR in pips must be finite and nonnegative")
    atr_stop = max(5, round(2 * min(200, atr_pips)))

    def with_exit(**changes):
        payload = baseline.model_dump()
        payload["exit"].update(min_hold_bars=0, **changes)
        return StrategySpec.from_stored_genome(payload)

    return {
        "baseline": baseline,
        "no_min_hold": with_exit(),
        "signal_exit_wide_target": with_exit(target_pips=800, opposite_signal=True),
        "atr_stop": with_exit(
            stop_pips=atr_stop, target_pips=max(baseline.exit.target_pips, atr_stop + 1)
        ),
    }


def select_candidates(snapshot, pair, timeframe, candidate_ids):
    wanted = set(candidate_ids)
    if not wanted or len(wanted) != len(candidate_ids):
        raise ValueError("Specify one or more distinct candidate IDs")
    selected = {}
    for search in snapshot["searches"]:
        if (search["pair"], search["timeframe"]) != (pair, timeframe):
            continue
        for candidate in snapshot["candidates"][search["id"]]:
            genome_id = candidate["id"]
            if genome_id in wanted:
                if genome_id in selected or not candidate["strategy"]:
                    raise ValueError(f"Ambiguous or missing genome for {genome_id}")
                selected[genome_id] = (search, candidate["strategy"])
    missing = wanted - selected.keys()
    if missing:
        raise ValueError(
            f"Candidate IDs not found for {pair} {timeframe}: {', '.join(sorted(missing))}"
        )
    return [(genome_id, *selected[genome_id]) for genome_id in candidate_ids]


def top_candidate_ids(snapshot, pair, timeframe, count):
    if count <= 0:
        raise ValueError("--top-n must be positive")
    scores = []
    for search in snapshot["searches"]:
        if (search["pair"], search["timeframe"]) != (pair, timeframe):
            continue
        for candidate in snapshot["candidates"][search["id"]]:
            if candidate["validator_passed"] is None or not candidate["strategy"]:
                continue
            for check in candidate["checks"]:
                if (
                    check["name"] == "aggregate_oos_gate_b"
                    and check["metric"] == "sharpe"
                ):
                    value = check["value"]
                    if value is not None and isfinite(value):
                        scores.append((value, candidate["id"]))
                    break
    if not scores:
        raise ValueError(
            f"No completed validations with recorded aggregate OOS Sharpe for {pair} {timeframe}"
        )
    return [
        genome_id
        for _, genome_id in sorted(scores, key=lambda score: (-score[0], score[1]))[
            :count
        ]
    ]


def run_comparison(
    candles,
    selected,
    *,
    pair,
    timeframe,
    spread_pips=None,
    slippage_pips=0.0,
    account_balance=10_000.0,
    leverage=None,
):
    start, end = (
        stamp.to_pydatetime() for stamp in (candles.index[0], candles.index[-1])
    )
    atr_pips = median_atr_14_pips(candles, pair)
    rows = []
    # Inject only external inputs. Use the validation backtest (including its
    # production trade ledger) without reading candles or financing from a DB.
    with (
        patch.object(backtest, "load_price_df_from_db", return_value=candles),
        patch.object(backtest, "_lookup_financing_rates", return_value=(None, None)),
        backtest.reuse_candles(),
    ):
        for genome_id, search, genome in selected:
            spread = (
                spread_pips if spread_pips is not None else search.get("spread_pips")
            )
            gearing = leverage if leverage is not None else search.get("leverage")
            if gearing is None:
                gearing = DEFAULT_LEVERAGE
            if spread is None or not isfinite(spread) or spread < 0:
                raise ValueError(f"Provide nonnegative --spread-pips for {genome_id}")
            if gearing <= 0:
                raise ValueError(f"Provide positive --leverage for {genome_id}")
            baseline = None
            for name, spec in build_variants(genome, atr_pips).items():
                result = backtest.run_backtest_from_db(
                    instrument=pair,
                    granularity=timeframe,
                    start=start,
                    end=end,
                    strategy_name="dsl",
                    strategy_params={"spec": spec},
                    spread_pips=spread,
                    slippage_pips_per_side=slippage_pips,
                    account_balance=account_balance,
                    leverage=gearing,
                    capture_signals=True,
                )
                metrics = {
                    key: (
                        int(result["metrics"][key])
                        if key == "n_trades"
                        else float(result["metrics"][key])
                    )
                    for key in METRICS
                }
                metrics["take_profit_hits"] = sum(
                    trade["exit_reason"] == "target" for trade in result["trades"]
                )
                if baseline is None:
                    baseline = metrics
                rows.append(
                    {
                        "candidate_id": genome_id,
                        "search_id": search["id"],
                        "variant": name,
                        "exit": spec.exit.model_dump(),
                        "spread_pips": spread,
                        "leverage": gearing,
                        "metrics": metrics,
                        "delta_vs_baseline": {
                            key: value - baseline[key] for key, value in metrics.items()
                        },
                    }
                )
    return {
        "pair": pair,
        "timeframe": timeframe,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "candle_count": len(candles),
        "median_atr_14_pips": atr_pips,
        "account_balance": account_balance,
        "slippage_pips_per_side": slippage_pips,
        "financing": "zero (offline; no swap rates supplied)",
        "rows": rows,
    }


def markdown(report):
    header = (
        "Candidate",
        "Variant",
        "Stop / target (pips)",
        "Min hold",
        "Spread",
        "Leverage",
        "Sharpe",
        "CAGR",
        "Max drawdown",
        "Hit rate",
        "Trades",
        "Net return",
        "TP hits",
    )
    lines = [
        "# Paired exit ablation",
        "",
        f"{report['pair']} {report['timeframe']}: {report['candle_count']} candles, "
        f"{report['start']} to {report['end']}.",
        f"Date guard: {report['date_guard']}. This is not an audit of prior window use or candle coverage.",
        f"Starting balance: {report['account_balance']:g} USD; "
        f"slippage: {report['slippage_pips_per_side']:g} pips/side; "
        f"financing: {report['financing']}.",
        f"Median ATR(14): {report['median_atr_14_pips']:.4f} pips, measured on the replay "
        "window (retrospective calibration). Stop size also changes risk-based position sizing. "
        "The 800-pip target is not disabled.",
        "",
        "Metrics are values followed by deltas from the same candidate's baseline. "
        "Return, drawdown and hit rate are fractions; the engine reports drawdown as nonpositive.",
        "",
    ]
    cells = [header, ["---"] * len(header)]
    for row in report["rows"]:
        exits = row["exit"]
        cells.append(
            [
                row["candidate_id"],
                row["variant"],
                f"{exits['stop_pips']} / {exits['target_pips']}",
                exits["min_hold_bars"],
                row["spread_pips"],
                row["leverage"],
                *(
                    f"{value:.6g} ({row['delta_vs_baseline'][key]:+.6g})"
                    for key, value in row["metrics"].items()
                ),
            ]
        )
    return "\n".join(
        [*lines, *("| " + " | ".join(map(str, row)) + " |" for row in cells)]
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    candles_source = parser.add_mutually_exclusive_group(required=True)
    candles_source.add_argument(
        "--candles-csv", type=Path, help="OHLCV CSV; UTC timestamps"
    )
    candles_source.add_argument(
        "--from-db",
        action="store_true",
        help="Read OANDA candles from the app DB inside the authorised staging service",
    )
    parser.add_argument(
        "--window-start", help="Inclusive UTC lower bound (required with --from-db)"
    )
    parser.add_argument(
        "--window-end", help="Exclusive UTC upper bound (required with --from-db)"
    )
    parser.add_argument(
        "--evidence-json",
        "--input-json",
        dest="input_json",
        type=Path,
        required=True,
        help="Raw Q2 evidence snapshot",
    )
    parser.add_argument("--pair", required=True, help="Instrument, e.g. AUD_USD")
    parser.add_argument("--timeframe", required=True, help="Granularity, e.g. M30")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--candidate-id",
        action="append",
        help="Genome ID; repeat to compare more than one",
    )
    selection.add_argument(
        "--candidate-ids", nargs="+", help="Explicit space-separated genome IDs"
    )
    selection.add_argument(
        "--top-n", type=int, help="Rank completed validations by aggregate OOS Sharpe"
    )
    parser.add_argument(
        "--allow-any-window", action="store_true", help="Bypass the CSV date guard only"
    )
    parser.add_argument(
        "--spread-pips", type=float, help="Override the recorded spread"
    )
    parser.add_argument("--slippage-pips-per-side", type=float, default=0.0)
    parser.add_argument("--account-balance", type=float, default=10_000.0)
    parser.add_argument("--leverage", type=int, help="Override the recorded leverage")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    if args.from_db and (
        args.allow_any_window or not args.window_start or not args.window_end
    ):
        parser.error(
            "--from-db requires --window-start and --window-end and forbids --allow-any-window"
        )
    if not args.from_db and (args.window_start or args.window_end):
        parser.error("--window-start and --window-end require --from-db")
    if (
        not isfinite(args.account_balance)
        or args.account_balance <= 0
        or not isfinite(args.slippage_pips_per_side)
        or args.slippage_pips_per_side < 0
        or (args.leverage is not None and args.leverage <= 0)
    ):
        parser.error(
            "Balance and leverage must be positive; slippage must be nonnegative"
        )
    pair, timeframe = args.pair.upper(), args.timeframe.upper()
    try:
        with args.input_json.open() as source:
            snapshot = json.load(source)
        ids = args.candidate_ids or args.candidate_id
        if args.top_n is not None:
            ids = top_candidate_ids(snapshot, pair, timeframe, args.top_n)
        selected = select_candidates(snapshot, pair, timeframe, ids)
        candles = (
            load_db_candles(pair, timeframe, args.window_start, args.window_end)
            if args.from_db
            else load_candles(args.candles_csv, allow_any_window=args.allow_any_window)
        )
        report = run_comparison(
            candles,
            selected,
            pair=pair,
            timeframe=timeframe,
            spread_pips=args.spread_pips,
            slippage_pips=args.slippage_pips_per_side,
            account_balance=args.account_balance,
            leverage=args.leverage,
        )
        report["date_guard"] = (
            "bypassed"
            if args.allow_any_window
            else f"all candles strictly before {CUTOFF.isoformat()}"
        )
        print(
            json.dumps(report, indent=2, allow_nan=False)
            if args.format == "json"
            else markdown(report)
        )
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Exit ablation failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
