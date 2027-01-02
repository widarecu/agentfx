import importlib.util
import math
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts/research/run_sizing_replay.py"
_SPEC = importlib.util.spec_from_file_location("run_sizing_replay", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
replay = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = replay
_SPEC.loader.exec_module(replay)


@pytest.mark.unit
def test_calibrates_from_all_open_days_including_flat_days():
    result = replay.calibrate_vol_scale([-0.01, 0.01, 0.0, 0.0] * 10)
    expected = math.sqrt(252 * 0.00005)
    assert result.realized_annual_vol == pytest.approx(expected)
    assert result.scale_factor == pytest.approx(0.10 / expected)
    assert result.active_days == 20
    assert not result.clamped


@pytest.mark.unit
def test_volatility_floor_and_scale_ceiling_are_independent():
    returns = [-0.0001, 0.0001] * 10
    assert replay.calibrate_vol_scale(returns, max_scale=7).scale_factor == 5
    limited = replay.calibrate_vol_scale(returns, vol_floor=0.001, max_scale=3)
    assert limited.clamped and limited.scale_factor == 3
    assert replay.calibrate_vol_scale([0.01] * 20).clamped


@pytest.mark.unit
@pytest.mark.parametrize("returns", [[], [0.0] * 50, [0.01] * 19])
def test_calibration_rejects_insufficient_active_days(returns):
    with pytest.raises(replay.InsufficientTraining, match="20 active training days"):
        replay.calibrate_vol_scale(returns)


@pytest.mark.unit
def test_calibration_rejects_bad_inputs():
    with pytest.raises(ValueError, match="daily returns must be finite"):
        replay.calibrate_vol_scale([float("nan")])
    with pytest.raises(ValueError, match="positive and finite"):
        replay.calibrate_vol_scale([0.01], vol_floor=0)
    with pytest.raises(ValueError, match="minimum active days"):
        replay.calibrate_vol_scale([0.01], min_active_days=0)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base", "factor", "balance", "unit_value", "leverage", "expected"),
    [
        (5, 1.5, 100, 3, 1, 7),
        (20, 5, 100, 3, 2, 66),
        (1, 0.2, 100, 3, 2, 0),
        (0, 5, 100, 3, 2, 0),
        (10, 5, -1, 3, 2, 0),
        (10, -1, 100, 3, 2, 0),
    ],
)
def test_scales_caps_and_floors_units(
    base, factor, balance, unit_value, leverage, expected
):
    assert (
        replay.compute_vol_targeted_units(
            base,
            factor,
            balance=balance,
            notional_per_unit=unit_value,
            max_leverage=leverage,
        )
        == expected
    )


@pytest.mark.unit
@pytest.mark.parametrize("unit_value", [0, -1, math.inf])
def test_rejects_invalid_notional(unit_value):
    with pytest.raises(ValueError, match="positive|finite"):
        replay.compute_vol_targeted_units(
            10, 2, balance=100, notional_per_unit=unit_value, max_leverage=2
        )


@pytest.mark.unit
def test_summarizes_all_metrics_with_signed_drawdown():
    before = replay.ReplayMetrics(1.25, 0.0625, 0.125, -0.0625, 4, 100)
    after = replay.ReplayMetrics(1.0, 0.25, 0.375, -0.25, 6, 240)
    result = replay.summarize_replay_delta(before, after)
    assert result["v1_stop_risk"]["trades"] == 4
    assert result["v2_platform_vol_target"]["sharpe"] == 1.0
    assert result["delta_v2_minus_v1"] == {
        "sharpe": -0.25,
        "cagr": 0.1875,
        "total_return": 0.25,
        "max_drawdown": -0.1875,
        "trades": 2,
        "avg_units": 140,
    }
    empty = replay.ReplayMetrics(0, 0, 0, 0, 0, 0)
    assert not any(
        replay.summarize_replay_delta(empty, empty)["delta_v2_minus_v1"].values()
    )


def _args(*extra):
    return [
        "--snapshot-json",
        "snapshot.json",
        "--candidate-ids",
        "first",
        "second",
        "--train-start",
        "2020-04-19T00:00:00Z",
        "--train-end",
        "2020-10-19T00:00:00Z",
        "--output-json",
        "results.json",
        *extra,
    ]


@pytest.mark.unit
def test_cli_defaults_and_explicit_options(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql:///environment")
    args = replay.parse_args(_args())
    assert args.db_url == "postgresql:///environment"
    assert args.candidate_ids == ["first", "second"]
    assert (args.test_start, args.test_end) == (replay.CLEAN_START, replay.CLEAN_END)
    assert (args.target_vol, args.vol_floor, args.max_scale, args.balance) == (
        0.10,
        0.02,
        5,
        10000,
    )
    args = replay.parse_args(
        _args(
            "--db-url",
            "postgresql:///explicit",
            "--test-end",
            "2021-12-01T03:00:00+03:00",
            "--target-vol",
            "0.15",
            "--vol-floor",
            "0.03",
            "--max-scale",
            "3",
            "--balance",
            "5000",
        )
    )
    assert args.db_url == "postgresql:///explicit"
    assert args.test_end.isoformat() == "2021-12-01T00:00:00+00:00"
    assert (args.target_vol, args.vol_floor, args.max_scale, args.balance) == (
        0.15,
        0.03,
        3,
        5000,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("extra", "error"),
    [
        (["--train-end", "2020-11-01T00:00:00Z"], "require train-start"),
        (["--test-end", "2021-12-21T00:00:00Z"], "require train-start"),
        (["--train-end", "2020-10-19"], "explicit timezone"),
        (["--target-vol", "nan"], "positive and finite"),
        (["--candidate-ids", "first", "first"], "must be distinct"),
    ],
)
def test_cli_invalid_args(extra, error, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql:///environment")
    with pytest.raises(SystemExit) as exc:
        replay.parse_args(_args(*extra))
    assert exc.value.code == 2
    assert error in capsys.readouterr().err


@pytest.mark.unit
def test_cli_requires_connection_url(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit):
        replay.parse_args(_args())
    assert "set DATABASE_URL or supply --db-url" in capsys.readouterr().err


@pytest.mark.unit
def test_main_marks_transaction_read_only_before_dispatch(monkeypatch, tmp_path):
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text('{"saved": true}', encoding="utf-8")
    output_path = tmp_path / "report.json"
    calls = []

    @contextmanager
    def begin():
        yield SimpleNamespace(execute=lambda query: calls.append(str(query)))

    engine = SimpleNamespace(
        begin=begin,
        dialect=SimpleNamespace(name="postgresql"),
        dispose=lambda: calls.append("dispose"),
    )
    monkeypatch.setattr(replay, "create_engine", lambda url: engine)

    def run(db, snapshot, args):
        assert calls == ["SET TRANSACTION READ ONLY"]
        assert snapshot == {"saved": True}
        assert args.output_json == output_path
        return {"ok": True}

    monkeypatch.setattr(replay, "run_replay", run)
    replay.main(
        _args(
            "--db-url",
            "postgresql:///fake",
            "--snapshot-json",
            str(snapshot_path),
            "--output-json",
            str(output_path),
        )
    )
    assert calls == ["SET TRANSACTION READ ONLY", "dispose"]
    assert output_path.read_text(encoding="utf-8") == '{\n  "ok": true\n}\n'


@pytest.mark.unit
def test_load_h4_candles_includes_exact_close_but_excludes_straddling_cutoff(
    monkeypatch,
):
    start = pd.Timestamp("2020-10-18T20:00:00Z")
    cutoff = pd.Timestamp("2020-10-19T00:00:00Z")
    straddler = pd.Timestamp("2020-10-18T21:00:00Z")
    columns = ["timestamp", "open", "high", "low", "close", "volume"]
    rows = SimpleNamespace(
        keys=lambda: columns,
        fetchall=lambda: [(start, 1, 1, 1, 1, 0), (straddler, 2, 2, 2, 2, 0)],
    )
    db = SimpleNamespace(execute=lambda *_: rows)

    def check_coverage(timestamps, granularity, window_start, latest_open):
        assert granularity == "H4"
        assert window_start == latest_open == start
        assert timestamps.tolist() == [start]

    monkeypatch.setattr(replay.backtest, "_check_candle_coverage", check_coverage)
    candles = replay.load_candles(db, "GBP_USD", "H4", (start, cutoff))
    assert candles.index.tolist() == [start]
    assert candles["close"].tolist() == [1]


@pytest.mark.unit
def test_load_h4_candles_does_not_require_a_bar_that_straddles_cutoff():
    start = pd.Timestamp("2020-10-19T17:00:00Z")
    cutoff = pd.Timestamp("2020-10-20T00:00:00Z")
    rows = SimpleNamespace(
        keys=lambda: ["timestamp", "open", "high", "low", "close", "volume"],
        fetchall=lambda: [(start, 1, 1, 1, 1, 0)],
    )
    db = SimpleNamespace(execute=lambda *_: rows)
    candles = replay.load_candles(db, "GBP_USD", "H4", (start, cutoff))
    assert candles.index.tolist() == [start]


@pytest.mark.unit
def test_load_monthly_candles_uses_the_calendar_month_across_dst():
    start = pd.Timestamp("2020-10-01T21:00:00Z")
    rows = SimpleNamespace(
        keys=lambda: ["timestamp", "open", "high", "low", "close", "volume"],
        fetchall=lambda: [(start, 1, 1, 1, 1, 0)],
    )
    db = SimpleNamespace(execute=lambda *_: rows)
    cutoff = pd.Timestamp("2020-11-01T22:00:00Z")
    with pytest.raises(replay.backtest.IncompleteCandleWindow, match="no candles"):
        replay.load_candles(db, "GBP_USD", "M", (start, cutoff - pd.Timedelta(hours=1)))
    assert replay.load_candles(db, "GBP_USD", "M", (start, cutoff)).index.tolist() == [
        start
    ]


@pytest.mark.unit
def test_load_candles_rejects_unknown_granularity_before_query():
    with pytest.raises(ValueError, match="unknown candle granularity: H5"):
        replay.load_candles(
            None, "GBP_USD", "H5", (replay.CLEAN_START, replay.CLEAN_END)
        )


@pytest.mark.unit
def test_replay_keeps_calibration_frozen_and_reports_empty_training(monkeypatch):
    args = replay.parse_args(_args("--db-url", "postgresql:///fake"))
    train = pd.DataFrame(index=pd.date_range("2020-09-01", periods=2, tz="UTC"))
    test = pd.DataFrame(index=pd.date_range("2020-11-01", periods=2, tz="UTC"))
    candidate_rows = [
        {"id": key, "strategy": {"size": {}}} for key in args.candidate_ids
    ]
    snapshot = {
        "searches": [
            {
                "id": "s",
                "pair": "GBP_USD",
                "timeframe": "H4",
                "spread_pips": 0.8,
                "leverage": 15,
            }
        ],
        "candidates": {"s": candidate_rows},
    }
    monkeypatch.setattr(
        replay,
        "load_candles",
        lambda db, pair, tf, window: train if window[0] == args.train_start else test,
    )

    def run(candidate, candles, balance, calibration=None):
        if candles is train:
            assert calibration is None
            return (
                [{"returns": [-0.001, 0.001] * 10}]
                if candidate.candidate_id == "first"
                else []
            )
        if calibration is not None:
            assert candidate.candidate_id == "first"
            assert calibration.scale_factor == 5
        return [
            {
                "exit_timestamp": test.index[-1],
                "position_size": 100 if calibration is None else 500,
                "net_pnl_dollars": 10 if calibration is None else 50,
            }
        ]

    monkeypatch.setattr(replay, "_run_backtest", run)
    monkeypatch.setattr(
        replay,
        "training_daily_returns",
        lambda trades, balance, candles: trades[0]["returns"] if trades else [],
    )
    first, second = replay.run_replay(None, snapshot, args)["candidates"]
    assert first["v1_stop_risk"]["avg_units"] == 100
    assert first["v2_platform_vol_target"]["avg_units"] == 500
    assert second["v1_stop_risk"]["avg_units"] == 100
    assert second["v2_platform_vol_target"] is None
    assert second["calibration_error"] == "need 20 active training days; found 0"


@pytest.mark.unit
def test_scaled_backtest_replaces_only_sizing_and_external_data(monkeypatch):
    strategy = {"size": {"risk_pct": 0.01}, "exit": {"stop_pips": 400}}
    candidate = replay.Candidate("id", "s", "GBP_USD", "H4", strategy, 0.8, 10)
    candles = pd.DataFrame(index=pd.date_range("2020-11-01", periods=2, tz="UTC"))

    def vanilla_size(*args, **kwargs):
        assert kwargs["require_whole_unit"]
        return 100, False

    def backtest_stub(**kwargs):
        service = replay.backtest
        assert service.load_price_df_from_db() is candles
        assert service._lookup_financing_rates("GBP_USD") == (None, None)
        assert kwargs["strategy_params"]["spec"] == strategy
        assert kwargs["capture_signals"]
        units, _ = service._dsl_position_size(
            None, "GBP_USD", 1.5, 100, 10, require_whole_unit=True
        )
        return {"trades": [{"position_size": units}, {"position_size": 0}]}

    monkeypatch.setattr(replay.backtest, "_dsl_position_size", vanilla_size)
    monkeypatch.setattr(replay.backtest, "run_backtest_from_db", backtest_stub)
    assert replay._run_backtest(candidate, candles, 100) == [{"position_size": 100}]
    calibration = replay.VolCalibration(3, 0.03, 20, False)
    assert replay._run_backtest(candidate, candles, 100, calibration) == [
        {"position_size": 300}
    ]
    assert replay.backtest._dsl_position_size is vanilla_size


@pytest.mark.unit
def test_candidate_lookup_refuses_to_replace_missing_ids():
    with pytest.raises(ValueError, match="candidate IDs not found: missing"):
        replay.select_candidates({"searches": [], "candidates": {}}, ["missing"])
