"""Replay exit variants on one pair/timeframe's real, untouched OHLCV candles.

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
    if len(rows) < ATR_BARS:
        raise ValueError(f"CSV must contain at least {ATR_BARS} candles")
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
        raise ValueError("CSV contains invalid OHLCV values")
    return candles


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
    parser.add_argument(
        "--candles-csv", type=Path, required=True, help="OHLCV CSV; UTC timestamps"
    )
    parser.add_argument(
        "--input-json", type=Path, required=True, help="Raw Q2 evidence snapshot"
    )
    parser.add_argument("--pair", required=True, help="CSV instrument, e.g. AUD_USD")
    parser.add_argument("--timeframe", required=True, help="CSV granularity, e.g. M30")
    parser.add_argument(
        "--candidate-id",
        action="append",
        required=True,
        help="Genome ID; repeat to compare more than one",
    )
    parser.add_argument(
        "--allow-any-window", action="store_true", help="Bypass the date guard only"
    )
    parser.add_argument(
        "--spread-pips", type=float, help="Override the recorded spread"
    )
    parser.add_argument("--slippage-pips-per-side", type=float, default=0.0)
    parser.add_argument("--account-balance", type=float, default=10_000.0)
    parser.add_argument("--leverage", type=int, help="Override the recorded leverage")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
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
        candles = load_candles(args.candles_csv, allow_any_window=args.allow_any_window)
        with args.input_json.open() as source:
            selected = select_candidates(
                json.load(source), pair, timeframe, args.candidate_id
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
