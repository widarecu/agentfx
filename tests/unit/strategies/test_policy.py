from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd

from agentfx.core.policy import PolicyConfig, apply_policies


def make_index(n=120, start_time=None):
    if start_time is None:
        start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(
            minutes=n
        )
    else:
        start = start_time
    return pd.date_range(start=start, periods=n, freq="min", tz="UTC")


def test_order_rate_throttle_blocks_excess_trades():
    idx = make_index(120)
    # Alternate position every minute -> 119 trades
    sig = pd.Series([(-1) ** i for i in range(len(idx))], index=idx, dtype=float)
    prices = pd.Series(1.0, index=idx)

    cfg = PolicyConfig(
        max_abs_position=1, max_trades_per_hour=10, daily_loss_threshold=1.0
    )
    res = apply_policies(sig, prices, cfg)

    # With cap of 10 per 60m, we should block many changes
    assert res.trades_blocked_rate >= 1
    # After throttling, changes count should be <= cap in any 60m window
    changes = res.adjusted_signals.diff().fillna(0).abs()
    counts = changes.gt(0).rolling("60min").sum().max()
    assert counts <= 10


def test_daily_loss_halts_until_eod():
    # Use a fixed date at 10 AM UTC to avoid crossing midnight
    start_time = datetime(2023, 6, 15, 10, 0, 0, tzinfo=UTC)
    idx = make_index(300, start_time=start_time)  # 5 hours: 10 AM to 3 PM
    # Flat signals
    sig = pd.Series(1.0, index=idx)
    # Create a drop within day exceeding threshold
    prices = pd.Series(1.0, index=idx)
    # simulate steady price then abrupt 3% drop
    drop_point = idx[120]
    prices.loc[:drop_point] = 1.0
    prices.loc[drop_point:] = 0.97

    cfg = PolicyConfig(
        max_abs_position=1, max_trades_per_hour=1000, daily_loss_threshold=0.02
    )
    res = apply_policies(sig, prices, cfg)

    # Should have at least one halted day
    assert res.halted_days >= 1
    # After drop point, signals should be flattened to 0
    assert (res.adjusted_signals.loc[drop_point:] == 0.0).all()


def test_daily_open_loss_without_further_drawdown_flattens_at_day_end():
    index = pd.to_datetime(
        [
            "2026-06-10T23:59Z",
            "2026-06-11T00:01Z",
            "2026-06-11T00:02Z",
            "2026-06-11T23:59Z",
            "2026-06-12T00:01Z",
        ]
    )
    signals = pd.Series(1.0, index=index)
    prices = pd.Series([1.0, 0.97, 0.97, 0.97, 0.97], index=index)

    result = apply_policies(signals, prices)

    assert result.adjusted_signals.tolist() == [1, 1, 1, 0, 1]
    assert result.halted_days == 1
