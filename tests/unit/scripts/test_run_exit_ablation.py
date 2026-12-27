import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts/research/run_exit_ablation.py"
_spec = importlib.util.spec_from_file_location("run_exit_ablation", _SCRIPT)
assert _spec is not None and _spec.loader is not None
ablation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ablation)


@pytest.fixture
def genome():
    return {
        "entry": {"long": {"lhs": {"ind": "sma", "args": [2]}, "cmp": ">", "rhs": 0.5}},
        "exit": {
            "min_hold_bars": 3,
            "max_hold_bars": 48,
            "stop_pips": 20,
            "target_pips": 40,
            "opposite_signal": False,
            "eval_mode": "wick",
        },
        "size": {"risk_pct": 0.01},
    }


def candle_frame(start, close):
    price = pd.Series(
        close, index=pd.date_range(start, periods=len(close), freq="30min")
    )
    return pd.DataFrame(
        {
            "open": price,
            "high": price + 0.001,
            "low": price - 0.001,
            "close": price,
            "volume": 20,
        }
    ).rename_axis("timestamp")


def test_variant_builder_preserves_entry_sizing_and_other_exit_rules(genome):
    variants = ablation.build_variants(genome, 50)
    assert {
        name: (spec.exit.min_hold_bars, spec.exit.stop_pips, spec.exit.target_pips)
        for name, spec in variants.items()
    } == {
        "baseline": (3, 20, 40),
        "no_min_hold": (0, 20, 40),
        "signal_exit_wide_target": (0, 20, 800),
        "atr_stop": (0, 100, 101),
    }
    baseline = variants["baseline"]
    for name, spec in variants.items():
        assert spec.entry == baseline.entry
        assert spec.size == baseline.size
        assert spec.exit.max_hold_bars == 48
        assert spec.exit.opposite_signal is (name == "signal_exit_wide_target")
        assert spec.exit.eval_mode == "wick"
    assert genome["exit"]["min_hold_bars"] == 3
    assert genome["exit"]["target_pips"] == 40


def test_atr_uses_pair_pip_size_and_clamps_to_grammar(genome):
    candles = candle_frame("2021-12-17T00:00:00Z", [1.1] * 20)
    assert ablation.median_atr_14_pips(candles, "EUR_USD") == pytest.approx(20)
    assert ablation.median_atr_14_pips(candles, "USD_JPY") == pytest.approx(0.2)
    assert ablation.build_variants(genome, 20.4)["atr_stop"].exit.stop_pips == 41
    assert ablation.build_variants(genome, 0.2)["atr_stop"].exit.stop_pips == 5
    assert ablation.build_variants(genome, 500)["atr_stop"].exit.stop_pips == 400
    with pytest.raises(ValueError, match="ATR in pips"):
        ablation.build_variants(genome, float("nan"))


def test_csv_window_guard_is_strict_and_override_keeps_data_checks(tmp_path):
    path = tmp_path / "candles.csv"
    frame = candle_frame("2021-12-19T17:30:00Z", [1.1] * 14)
    frame.iloc[:-1].to_csv(path)
    with pytest.raises(ValueError, match="at least 14"):
        ablation.load_candles(path)
    frame.to_csv(path)
    assert frame.index[-1] == ablation.CUTOFF
    with pytest.raises(ValueError, match="strictly before"):
        ablation.load_candles(path)
    pd.testing.assert_frame_equal(
        ablation.load_candles(path, allow_any_window=True),
        frame.astype(float),
        check_freq=False,
    )
    frame["high"] = 0.1
    frame.to_csv(path)
    with pytest.raises(ValueError, match="invalid OHLCV"):
        ablation.load_candles(path, allow_any_window=True)


def test_cli_runs_production_trade_ledger_and_outputs_paired_results(
    tmp_path, capsys, genome
):
    path = tmp_path / "candles.csv"
    candle_frame("2021-12-17T00:00:00Z", [1.1] * 10 + [1.19] * 10).to_csv(path)
    evidence = tmp_path / "evidence.json"
    evidence.write_text(
        json.dumps(
            {
                "searches": [
                    {
                        "id": "search",
                        "pair": "EUR_USD",
                        "timeframe": "M30",
                        "spread_pips": 0.7,
                        "leverage": 30,
                    },
                ],
                "candidates": {"search": [{"id": "genome", "strategy": genome}]},
            }
        )
    )
    args = [
        "--candles-csv",
        str(path),
        "--input-json",
        str(evidence),
        "--pair",
        "EUR_USD",
        "--timeframe",
        "M30",
        "--candidate-id",
        "genome",
    ]
    assert ablation.main([*args, "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["candle_count"] == 20
    assert report["financing"].startswith("zero")
    assert report["date_guard"].startswith("all candles strictly before")
    rows = {row["variant"]: row for row in report["rows"]}
    assert len(rows) == 4
    assert all(
        row["spread_pips"] == 0.7 and row["leverage"] == 30 for row in rows.values()
    )
    baseline = rows["baseline"]["metrics"]
    wide = rows["signal_exit_wide_target"]
    assert baseline["n_trades"] == 1
    assert wide["metrics"]["take_profit_hits"] == 1
    assert wide["delta_vs_baseline"]["take_profit_hits"] == 0
    assert wide["delta_vs_baseline"]["total_return"] == pytest.approx(
        wide["metrics"]["total_return"] - baseline["total_return"]
    )
    assert ablation.main(args) == 0
    markdown = capsys.readouterr().out
    assert "| Candidate | Variant |" in markdown
    assert "| genome | signal_exit_wide_target | 20 / 800 |" in markdown
    assert "| 1 (+0) |" in markdown

    candle_frame("2021-12-17T00:00:00Z", [1.1] * 20).to_csv(path)
    assert ablation.main([*args, "--format", "json"]) == 0
    empty = json.loads(capsys.readouterr().out)
    assert all(row["metrics"]["n_trades"] == 0 for row in empty["rows"])

    args[-1] = "absent"
    with pytest.raises(SystemExit) as error:
        ablation.main(args)
    assert error.value.code == 1
    assert "Candidate IDs not found for EUR_USD M30: absent" in capsys.readouterr().err
