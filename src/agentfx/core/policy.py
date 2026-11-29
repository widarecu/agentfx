from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import pandas as pd


@dataclass
class PolicyConfig:
    # Maximum absolute exposure in units of signal magnitude (for now signals are -1..1)
    max_abs_position: int = 1
    # Maximum number of trades (position changes) per hour
    max_trades_per_hour: int = 60
    # Daily max drawdown threshold as fractional loss (e.g., 0.02 for -2%) to trigger halt to flat for the rest of day
    daily_loss_threshold: float = 0.02


@dataclass
class PolicyResult:
    adjusted_signals: pd.Series
    # Simple counters/flags for observability
    trades_blocked_rate: int
    halted_days: int


class PolicyWalk:
    """Apply position policies one bar at a time, before executing fills."""

    def __init__(self, cfg: PolicyConfig) -> None:
        self.cfg = cfg
        self.trades_blocked_rate = 0
        self.halted_days = 0
        self._accepted_trade_times: deque[pd.Timestamp] = deque()
        self._hour = pd.Timedelta(hours=1)
        self._position = 0.0
        self._day = None
        self._equity = 1.0
        self._peak: float | None = None
        self._halted = False

    def step(
        self,
        ts: pd.Timestamp,
        desired: float,
        price_return: float,
        *,
        end_of_day: bool,
        broker_stop_return: float | None = None,
    ) -> float:
        broker_stop = broker_stop_return is not None
        desired = (
            0.0
            if broker_stop
            else min(
                self.cfg.max_abs_position, max(-self.cfg.max_abs_position, desired)
            )
        )
        if desired != self._position:
            cutoff = ts - self._hour
            while (
                self._accepted_trade_times and self._accepted_trade_times[0] <= cutoff
            ):
                self._accepted_trade_times.popleft()
            if (
                not broker_stop
                and len(self._accepted_trade_times) >= self.cfg.max_trades_per_hour
            ):
                self.trades_blocked_rate += 1
            else:
                self._accepted_trade_times.append(ts)
                self._position = float(desired)

        day = ts.date()
        if day != self._day:
            self._day = day
            self._equity = 1.0
            self._peak = None
            self._halted = False
        if not self._halted:
            bar_return = (
                broker_stop_return if broker_stop else price_return * self._position
            )
            self._equity *= 1.0 + bar_return
            self._peak = (
                self._equity if self._peak is None else max(self._peak, self._equity)
            )
            threshold = self.cfg.daily_loss_threshold
            if (self._peak != 0 and 1.0 - self._equity / self._peak >= threshold) or (
                (broker_stop or end_of_day) and 1.0 - self._equity >= threshold
            ):
                self._halted = True
                self.halted_days += 1
        return 0.0 if self._halted else self._position

    def result(self, signals: pd.Series) -> PolicyResult:
        return PolicyResult(signals, self.trades_blocked_rate, self.halted_days)


def day_end_flags(index: pd.DatetimeIndex) -> list[bool]:
    dates = index.date
    if not len(dates):
        return []
    return [*(dates[:-1] != dates[1:]), True]


def apply_policies(
    signals: pd.Series,
    prices: pd.Series,
    cfg: PolicyConfig | None = None,
) -> PolicyResult:
    """Apply simple policy rules to an input signal series.

    Rules:
    - Enforce max_abs_position by clipping signals to [-max_abs_position, max_abs_position].
    - Enforce max_trades_per_hour by throttling position changes if more than N in a rolling 60m window.
    - Enforce daily_loss_threshold: compute intraday equity relative to open; if loss exceeds threshold, flat for rest of day.
    """
    s = signals.copy().fillna(0).astype(float)
    walk = PolicyWalk(cfg or PolicyConfig())
    returns = prices.pct_change().reindex(s.index).fillna(0.0)
    adjusted = [
        walk.step(ts, float(position), float(ret), end_of_day=day_end)
        for (ts, position), ret, day_end in zip(
            s.items(), returns, day_end_flags(s.index)
        )
    ]
    return walk.result(pd.Series(adjusted, index=s.index, dtype=float))
