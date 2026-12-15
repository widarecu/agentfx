from __future__ import annotations

import glob
import logging
import math
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import pandas as pd

from agentfx.adapters.storage.sqlite import Registry
from agentfx.core.dsl.compiler import CompiledDSLStrategy
from agentfx.core.metrics import compute_returns, summarize
from agentfx.core.policy import (
    PolicyConfig,
    PolicyResult,
    PolicyWalk,
    apply_policies,
    day_end_flags,
)
from agentfx.core.position_sizing import DEFAULT_LEVERAGE, max_leveraged_units
from agentfx.core.protective_stops import compute_catastrophic_sl_pips
from agentfx.core.strategy import (
    DonchianBreakout,
    MACrossover,
    RSIMeanReversion,
    Strategy,
)
from agentfx.services.paper_sizing import compute_failsafe_sl_pips

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from agentfx.api.models import Candle

logger = logging.getLogger(__name__)
_DEFAULT_ACCOUNT_BALANCE = 10_000.0

# OANDA AU (the broker we trade through) charges financing at 07:00 AEST,
# which is 21:00 UTC. The schedule is one charge per weekday-UTC; the
# 21:00 UTC marks that fall on Saturday or Sunday (= Sun/Mon morning AEST)
# are skipped. There is NO 3× Wednesday multiplier — verified against the
# user's OANDA platform transaction screenshots over a ~2 week open trade
# where no triple charge was ever observed.
#
# Weekly schedule (5 charges per 7 calendar days):
#     Mon UTC : 1×   Thu UTC : 1×
#     Tue UTC : 1×   Fri UTC : 1×
#     Wed UTC : 1×   Sat UTC : 0× (skipped — Sun morning AEST)
#                    Sun UTC : 0× (skipped — Mon morning AEST)
_ROLLOVER_HOUR_UTC = 21  # 21:00 UTC = 07:00 AEST (next day)


class VerifiedGap(NamedTuple):
    instrument: str
    timeframe: str
    start: datetime
    end: datetime


def _data_dir(root: str, pair: str, granularity: str = "M1") -> str:
    return os.path.join(root, pair, granularity)


def load_price_df(
    data_root: str,
    pair: str,
    granularity: str = "M1",
    start: datetime | None = None,
    end: datetime | None = None,
) -> pd.DataFrame:
    base = _data_dir(data_root, pair, granularity)
    if not os.path.isdir(base):
        raise FileNotFoundError(f"No data for {pair} at {base}")
    files = sorted(glob.glob(os.path.join(base, "*", "*.csv")))
    if not files:
        raise FileNotFoundError(f"No CSV data files found for {pair} at {base}")
    parts = []
    for f in files:
        df = pd.read_csv(f)
        if df.empty:
            continue
        df["time"] = pd.to_datetime(df["time"], utc=True)
        parts.append(df)
    if not parts:
        raise FileNotFoundError(f"All CSV files empty for {pair}")
    df = pd.concat(parts, ignore_index=True).sort_values("time")

    def _to_utc(ts: datetime) -> pd.Timestamp:
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            return t.tz_localize("UTC")
        return t.tz_convert("UTC")

    original_len = len(df)
    if start is not None:
        df = df[df["time"] >= _to_utc(start)]
    if end is not None:
        df = df[df["time"] <= _to_utc(end)]
    # Fallback: if windowing produced empty result but there was data, use full dataset
    if original_len > 0 and len(df) == 0:
        df = pd.concat(parts, ignore_index=True).sort_values("time")
    df = df.set_index("time").loc[:, ["open", "high", "low", "close", "volume"]]
    return df


def load_price_df_from_db(
    instrument: str,
    granularity: str = "M1",
    start: datetime | None = None,
    end: datetime | None = None,
    exchange: str = "oanda",
    *,
    require_full_window: bool = False,
    require_complete_coverage: bool = False,
    on_verified_gap: Callable[[VerifiedGap], None] | None = None,
) -> pd.DataFrame:
    """Load price data from PostgreSQL candles table.

    Args:
        instrument: Instrument symbol (e.g., EUR_USD, GBP_USD)
        granularity: Candle timeframe (M1, M5, H1, etc.)
        start: Start datetime (UTC). If None, fetch all available data.
        end: End datetime (UTC). If None, fetch up to now.
        exchange: Exchange identifier (default: oanda)
        require_complete_coverage: Verify replay gaps without adding synthetic candles.
        on_verified_gap: Opt in to provider-confirmed gaps and report each gap used.

    Returns:
        DataFrame with columns [open, high, low, close, volume] indexed by time

    Raises:
        FileNotFoundError: If no data is found for the given parameters
    """
    from agentfx.api.core.database import SessionLocal
    from agentfx.api.services.market_data import MarketDataService

    if require_complete_coverage and (start is None or end is None):
        raise ValueError("complete candle coverage requires explicit window bounds")

    db = SessionLocal()
    try:
        # Get candles from database (large limit to get all data)
        candle_instrument = instrument.upper().replace("/", "_")
        candle_granularity = granularity.upper()
        candles, _ = MarketDataService.get_candles(
            db=db,
            exchange=exchange,
            instrument=candle_instrument,
            timeframe=candle_granularity,
            from_time=start,
            to_time=end,
            limit=None
            if require_full_window or require_complete_coverage
            else 1_000_000,
        )

        if not candles:
            raise FileNotFoundError(
                f"No data for {instrument}:{granularity} in database. "
                f"Run backfill to populate data."
            )

        # Convert to DataFrame
        data = []
        for candle in candles:
            data.append(
                {
                    "time": candle.timestamp,
                    "open": float(candle.open),
                    "high": float(candle.high),
                    "low": float(candle.low),
                    "close": float(candle.close),
                    "volume": float(candle.volume) if candle.volume else 0.0,
                }
            )

        df = pd.DataFrame(data)
        df["time"] = pd.to_datetime(df["time"], utc=True)
        df = df.sort_values("time")
        df = df.set_index("time").loc[:, ["open", "high", "low", "close", "volume"]]

        if require_complete_coverage and start is not None and end is not None:
            _check_candle_coverage(
                df.index,
                candle_granularity,
                start,
                end,
                exchange=exchange,
                prove_quiet=_quiet_candle_proof(
                    db,
                    exchange,
                    candle_instrument,
                    candle_granularity,
                    start,
                    end,
                    candles,
                ),
                prove_verified_gap=(
                    _verified_gap_proof(
                        db,
                        exchange,
                        candle_instrument,
                        candle_granularity,
                        on_verified_gap,
                    )
                    if exchange == "oanda" and on_verified_gap is not None
                    else None
                ),
            )
        return df
    finally:
        db.close()


def _count_rollovers(prev_ts: pd.Timestamp, ts: pd.Timestamp) -> int:
    """Count the OANDA AU financing rollovers in (prev_ts, ts].

    A rollover fires at 21:00 UTC (= 07:00 AEST) every day EXCEPT when
    21:00 UTC falls on Saturday or Sunday — those marks correspond to
    Sun/Mon morning AEST, which OANDA AU does not charge (the broker
    closes financing on the weekend and does not back-charge Monday).

    There is NO 3× Wednesday multiplier — every charge is 1×. This
    departs from older NY-based OANDA documentation; the user verified
    the AU schedule against actual transaction history on a multi-day
    open trade.

    Both timestamps must be tz-aware (UTC).
    """
    prev_utc = prev_ts.tz_convert("UTC") if prev_ts.tzinfo else prev_ts
    ts_utc = ts.tz_convert("UTC") if ts.tzinfo else ts

    candidate = prev_utc.normalize() + pd.Timedelta(hours=_ROLLOVER_HOUR_UTC)
    if candidate <= prev_utc:
        candidate = candidate + pd.Timedelta(days=1)

    total = 0
    while candidate <= ts_utc:
        wd = candidate.weekday()  # Mon=0..Sun=6
        if wd not in (5, 6):  # skip Sat & Sun in UTC
            total += 1
        candidate = candidate + pd.Timedelta(days=1)
    return total


def compute_swap_returns(
    df: pd.DataFrame,
    signals: pd.Series,
    long_rate: float | None,
    short_rate: float | None,
) -> pd.Series:
    """Per-bar overnight financing return aligned to df.index.

    For each bar whose interval (prev_close, this_close] crosses one or more
    OANDA AU rollovers (21:00 UTC = 07:00 AEST, skipping Sat/Sun UTC) and
    where a position is held during the bar, return
    ``rate / 365 * multiplier`` where rate is ``long_rate`` for longs and
    ``short_rate`` for shorts.

    Sign convention matches OANDA's ``/v3/instruments`` payload: positive
    rate = position receives credit, negative rate = position pays. The
    returned series is added directly to the strategy returns.

    If either rate is ``None`` (financing not refreshed yet for this pair),
    the helper returns a zero series so existing backtests continue to run.
    """
    if long_rate is None or short_rate is None or len(df) < 2:
        return pd.Series(0.0, index=df.index)

    swap_ret = pd.Series(0.0, index=df.index)
    timestamps = df.index
    sig_values = signals.to_numpy()

    for i in range(1, len(timestamps)):
        swap = _bar_swap_return(
            timestamps[i - 1], timestamps[i], sig_values[i], long_rate, short_rate
        )
        if swap:
            swap_ret.iloc[i] = swap

    return swap_ret


def _bar_swap_return(
    previous: pd.Timestamp,
    current: pd.Timestamp,
    position: float,
    long_rate: float | None,
    short_rate: float | None,
) -> float:
    if not position or long_rate is None or short_rate is None:
        return 0.0
    multiplier = _count_rollovers(previous, current)
    if not multiplier:
        return 0.0
    rate = long_rate if position > 0 else short_rate
    return rate / 365.0 * multiplier


def _pip_value_usd(instrument: str, close: float) -> float:
    """USD value of 1 pip per 1 unit of position at the given close.

    For USD-quoted majors (EUR/USD, GBP/USD, AUD/USD) the pip is already
    in USD and the close price is irrelevant: it's just `pip_size`.

    For USD-base majors (USD/JPY, USD/CHF, USD/CAD) the pip is in the
    quote currency and converts to USD by dividing by the current close.

    Cross pairs (no USD leg) are not supported in v0.3.0 — they would
    need a triangulation via a base/USD rate that the v0.3.0 catalogue
    doesn't expose.
    """
    parts = instrument.upper().replace("/", "_").split("_")
    if len(parts) != 2:
        raise ValueError(f"unsupported instrument symbol: {instrument}")
    base, quote = parts
    pip_in_quote = 0.01 if quote == "JPY" else 0.0001
    if quote == "USD":
        return pip_in_quote
    if base == "USD":
        if close <= 0:
            raise ValueError(
                f"cannot compute pip value for {instrument} at close={close}"
            )
        return pip_in_quote / close
    raise ValueError(
        f"pip value not supported for cross pair (no USD leg): {instrument}"
    )


def _notional_usd_per_unit(instrument: str, close: float) -> float:
    """USD notional per 1 unit of position at the given close.

    USD-base pairs (USD/JPY, USD/CHF, USD/CAD): 1 unit = $1.
    USD-quote pairs (EUR/USD, GBP/USD, AUD/USD): 1 unit = `close` USD
    (you hold 1 unit of the base ccy worth `close` USD).
    """
    base, _ = instrument.upper().replace("/", "_").split("_")
    return 1.0 if base == "USD" else float(close)


def _dsl_position_size(
    strat: Strategy,
    instrument: str,
    entry_close: float,
    account_balance: float,
    leverage: int,
    *,
    require_whole_unit: bool = False,
) -> tuple[int, bool]:
    """Compute the per-trade position size for a DSL strategy.

    Sizing rule (account-currency = USD):
        risk_usd       = account_balance × spec.size.risk_pct
        desired_units  = risk_usd / (stop_pips × pip_value_usd_at_entry)
        notional       = desired_units × notional_usd_per_unit_at_entry
        if notional > account_balance × leverage:
            clamp desired_units so notional == leverage cap (with warning)

    ``account_balance`` is the running balance at the moment the trade is
    opened, not the static starting capital — the caller (the trade loop
    in ``run_backtest_from_db``) compounds it by adding each closed
    trade's net P&L. That keeps the per-trade dollar ledger consistent
    with the rets-based equity curve, which already compounds via
    ``cumprod``.

    Returns (position_units, was_capped), or zero units when the minimum-hold
    execution gate requires a whole unit and the balance cannot fund it.
    For non-DSL strategies the
    caller should not invoke this — they keep their static
    `position_size` argument.
    """
    if not isinstance(strat, CompiledDSLStrategy):
        raise TypeError(
            f"_dsl_position_size called for non-DSL strategy {type(strat).__name__}"
        )
    spec = strat.spec
    risk_pct = float(spec.size.risk_pct)
    stop_pips = int(spec.exit.stop_pips)
    pip_value = _pip_value_usd(instrument, entry_close)
    notional_per_unit = _notional_usd_per_unit(instrument, entry_close)

    risk_usd = account_balance * risk_pct
    desired_units = risk_usd / (stop_pips * pip_value)
    notional = desired_units * notional_per_unit
    max_notional = account_balance * leverage

    was_capped = False
    if notional > max_notional:
        desired_units = max_leveraged_units(
            account_balance, notional_per_unit, leverage
        )
        was_capped = True
        logger.warning(
            "Leverage cap hit on %s @ close=%.5f: notional $%.0f clamped "
            "to $%.0f (leverage=%d:1, account=$%.0f)",
            instrument,
            entry_close,
            notional,
            max_notional,
            leverage,
            account_balance,
        )
    units = (
        0 if require_whole_unit and desired_units < 1 else max(1, round(desired_units))
    )
    return units, was_capped


def _realized_pips(
    entry: float,
    fill: float,
    direction: float,
    pip_size: float,
    spread_pips: float,
    slippage_pips: float,
    swap_return: float,
) -> tuple[float, float, float]:
    pips = direction * (fill - entry) / pip_size
    swap_cost_pips = -swap_return * entry / pip_size
    return pips, swap_cost_pips, pips - spread_pips - slippage_pips - swap_cost_pips


@dataclass
class _OpenTrade:
    bar: int
    direction: float
    price: float
    units: int | None
    pip_value: float | None
    was_capped: bool
    stop_price: float | None
    swap_return: float = 0.0


class _MinimumHoldExecution:
    """Track policy-adjusted trades so broker stops use entry-time sizing."""

    def __init__(
        self,
        df: pd.DataFrame,
        strategy: CompiledDSLStrategy,
        instrument: str,
        policy: PolicyConfig,
        balance: float,
        leverage: int,
        spread_pips: float,
        slippage_pips: float,
        financing: tuple[float | None, float | None],
    ) -> None:
        from agentfx.api.core.config import settings

        self.strategy = strategy
        pair = instrument.upper().replace("/", "_")
        if len(pair) == 6 and pair.isalpha():
            pair = f"{pair[:3]}_{pair[3:]}"
        base, _, quote = pair.partition("_")
        self.usd_pair = pair if "USD" in (base, quote) else None
        self.balance = float(balance)
        self.leverage = leverage
        self.spread_pips = spread_pips
        self.slippage_pips = slippage_pips
        self.long_rate, self.short_rate = financing
        self.account_pct = settings.PAPER_CATASTROPHIC_STOP_ACCOUNT_PCT
        self.index = df.index
        self.close = df["close"].to_numpy()
        self.open = df["open"].to_numpy() if "open" in df else None
        self.high = df.get("high", df["close"]).to_numpy()
        self.low = df.get("low", df["close"]).to_numpy()
        self.price_returns = compute_returns(df["close"]).to_numpy()
        self.day_ends = day_end_flags(df.index)
        self.policy = PolicyWalk(policy)
        self.trade: _OpenTrade | None = None
        self.swaps: list[float] = []
        self.protective_fills: dict[int, float] = {}
        self.protective_returns: dict[int, float] = {}
        self.closed: dict[int, _OpenTrade] = {}

    def _size_entry(
        self, bar: int, price: float, direction: float, balance: float
    ) -> _OpenTrade | None:
        if self.usd_pair is None:
            # Without a USD conversion rate, keep the legacy distance.
            pip_value, units, was_capped = None, None, False
        else:
            pip_value = _pip_value_usd(self.usd_pair, price)
            units, was_capped = _dsl_position_size(
                self.strategy,
                self.usd_pair,
                price,
                max(balance, 0.0),
                self.leverage,
                require_whole_unit=True,
            )
            if units == 0:
                return None
        return _OpenTrade(bar, direction, price, units, pip_value, was_capped, None)

    def _stop_price(self, trade: _OpenTrade) -> float | None:
        pip_size = self.strategy.pip_size
        stop_pips = self.strategy.spec.exit.stop_pips
        stop = compute_catastrophic_sl_pips(
            stop_pips=stop_pips,
            balance=self.balance,
            units=trade.units,
            pip_value_account=trade.pip_value,
            account_pct=self.account_pct,
            entry_price=trade.price,
            pip_size=pip_size,
        )
        if stop is not None:
            distance = stop.distance_pips
        else:
            distance = compute_failsafe_sl_pips(stop_pips=stop_pips)
            if distance * pip_size >= trade.price:
                distance = math.floor(trade.price * 0.5 / pip_size)
        return (
            trade.price - trade.direction * distance * pip_size
            if distance > 0
            else None
        )

    def _protective_fill(self, bar: int, trade: _OpenTrade) -> float | None:
        # Paper replaces the broker protection only for wick trades,
        # after min_hold - 1 held bars, before the first DSL wick check.
        exit_rules = self.strategy.spec.exit
        if trade.stop_price is None or (
            exit_rules.eval_mode == "wick"
            and bar - trade.bar >= exit_rules.min_hold_bars
        ):
            return None
        side = trade.direction
        # Candles are mid prices; a long stop is triggered on bid and a
        # short stop on ask, just like the ordinary wick-mode stop.
        trigger = trade.stop_price + side * self.strategy.wick_half_spread
        if self.open is not None and side * (self.open[bar] - trigger) <= 0:
            return float(self.open[bar])
        extreme = self.low[bar] if side > 0 else self.high[bar]
        return trade.stop_price if side * (extreme - trigger) <= 0 else None

    def _swap_at(self, bar: int, direction: float) -> float:
        if bar == 0:
            return 0.0
        return _bar_swap_return(
            self.index[bar - 1],
            self.index[bar],
            direction,
            self.long_rate,
            self.short_rate,
        )

    def _exit_balance(self, trade: _OpenTrade, fill: float, swap: float) -> float:
        if trade.pip_value is None or trade.units is None:
            return self.balance
        _, _, net_pips = _realized_pips(
            trade.price,
            fill,
            trade.direction,
            self.strategy.pip_size,
            self.spread_pips,
            self.slippage_pips,
            trade.swap_return + swap,
        )
        return self.balance + net_pips * trade.pip_value * trade.units

    def step(
        self, bar: int, desired: int, signal_fill: float | None
    ) -> tuple[int, float | None]:
        trade = self.trade
        broker_fill = self._protective_fill(bar, trade) if trade is not None else None
        broker_return = None
        if trade is not None and broker_fill is not None:
            broker_return = (broker_fill / self.close[bar - 1] - 1) * trade.direction
            self.protective_fills[bar] = broker_fill
            self.protective_returns[bar] = broker_return
        close = float(self.close[bar])
        exit_fill = broker_fill if broker_fill is not None else signal_fill
        exit_fill = close if exit_fill is None else exit_fill
        candidate = None
        if (
            broker_fill is None
            and desired
            and (trade is None or desired != trade.direction)
        ):
            # A flip pays for its new leg from the balance after closing the old one.
            balance = (
                self._exit_balance(trade, exit_fill, self._swap_at(bar, desired))
                if trade is not None
                else self.balance
            )
            candidate = self._size_entry(bar, close, desired, balance)
            if candidate is None:
                desired = 0

        position = self.policy.step(
            self.index[bar],
            desired,
            self.price_returns[bar],
            end_of_day=self.day_ends[bar],
            broker_stop_return=broker_return,
        )
        # A stopped trade held exposure into the fill bar even though
        # the closing signal is flat.
        financed_position = (
            trade.direction
            if trade is not None and broker_fill is not None
            else position
        )
        swap = self._swap_at(bar, financed_position)
        self.swaps.append(swap)
        if trade is not None:
            if position != trade.direction:
                self.balance = self._exit_balance(trade, exit_fill, swap)
                self.closed[bar] = trade
                self.trade = None
            trade.swap_return += swap
        if self.trade is None and position and candidate is not None:
            candidate.stop_price = self._stop_price(candidate)
            self.trade = candidate
        return int(position), broker_fill


def _simulate_signals(
    strategy: Strategy,
    df: pd.DataFrame,
    instrument: str,
    policy: PolicyConfig,
    balance: float,
    leverage: int,
    spread_pips: float,
    slippage_pips: float,
    *,
    catastrophic_min_hold: bool = True,
    wick_gap_fills: bool = True,
) -> tuple[PolicyResult, pd.Series, pd.Series, _MinimumHoldExecution | None]:
    if not wick_gap_fills and not isinstance(strategy, CompiledDSLStrategy):
        raise ValueError("wick_gap_fills=False applies only to DSL strategies")
    financing = _lookup_financing_rates(instrument)
    execution = None
    if (
        catastrophic_min_hold
        and isinstance(strategy, CompiledDSLStrategy)
        and strategy.spec.exit.min_hold_bars
    ):
        execution = _MinimumHoldExecution(
            df,
            strategy,
            instrument,
            policy,
            balance,
            leverage,
            spread_pips,
            slippage_pips,
            financing,
        )
        signals = strategy.generate_signals(
            df,
            execute_bar=execution.step,
            **({"wick_gap_fills": False} if not wick_gap_fills else {}),
        ).astype(float)
        result = execution.policy.result(signals)
        swap_ret = pd.Series(execution.swaps, index=df.index, dtype=float)
    else:
        signals = (
            strategy.generate_signals(df, wick_gap_fills=wick_gap_fills)
            if not wick_gap_fills
            else strategy.generate_signals(df)
        )
        result = apply_policies(signals, df["close"], policy)
        signals = result.adjusted_signals
        swap_ret = compute_swap_returns(df, signals, *financing)

    rets = compute_returns(df["close"]) * signals
    if execution is not None:
        # A resting stop flattens the signal on this bar, but the fill
        # still realizes the move from the previous bar's mark.
        for bar, stop_return in execution.protective_returns.items():
            rets.iloc[bar] = stop_return
    return result, rets, swap_ret, execution


def _stop_adjusted_close(
    close: pd.Series, execution: _MinimumHoldExecution | None
) -> pd.Series:
    if execution is None or not execution.protective_fills:
        return close
    close = close.copy()
    for bar, fill in execution.protective_fills.items():
        close.iloc[bar] = fill
    return close


def _lookup_financing_rates(instrument: str) -> tuple[float | None, float | None]:
    """Read cached OANDA financing rates for an instrument from the DB.

    Returns ``(long_rate, short_rate)`` or ``(None, None)`` if the row is
    missing, the rates have not been seeded, or the database is unreachable
    (e.g. unit tests run without a DB). A None result causes the backtest
    to apply zero swap, preserving prior behaviour rather than crashing.
    """
    try:
        from agentfx.api.core.database import SessionLocal
        from agentfx.api.models.instrument import Instrument
    except Exception as e:  # pragma: no cover - import guard
        logger.debug("Cannot import DB layer for financing lookup: %s", e)
        return None, None

    try:
        db = SessionLocal()
    except Exception as e:
        logger.debug("Could not open DB session for financing lookup: %s", e)
        return None, None

    try:
        row = db.query(Instrument).filter(Instrument.symbol == instrument).first()
        if row is None:
            logger.warning(
                "No instrument row for %s — swap costs will be zero in backtest.",
                instrument,
            )
            return None, None
        if row.financing_long_rate is None or row.financing_short_rate is None:
            logger.warning(
                "Financing rates not refreshed for %s — swap costs will be zero. "
                "Run scripts/seed_instruments.py --refresh-financing to populate.",
                instrument,
            )
            return None, None
        return float(row.financing_long_rate), float(row.financing_short_rate)
    except Exception as e:
        # DB unreachable, table missing, etc. — degrade to zero swap.
        logger.debug("Financing lookup failed for %s: %s", instrument, e)
        return None, None
    finally:
        try:
            db.close()
        except Exception:  # pragma: no cover - defensive
            pass


def _lookup_typical_spreads(instruments: list[str]) -> dict[str, float]:
    """Read the per-pair typical spread (pips) for many instruments in
    one query. Returns ``{symbol: spread_pips}`` for every instrument
    whose row has a populated ``typical_spread_pips``. Missing rows /
    null spreads are simply absent from the returned dict — the caller
    decides how to handle them (default value, warning, raise).

    This is the v0.4.0 entry point for the per-pair cost model. Today
    the orchestrator calls it with a single-element list (one pair per
    run); v0.5.0+ multi-symbol runs will pass the full instrument set
    so each pair gets its own pinned spread. The function shape is the
    upgrade — no migration needed when more pairs start coming in.
    """
    if not instruments:
        return {}
    try:
        from agentfx.api.core.database import SessionLocal
        from agentfx.api.models.instrument import Instrument
    except Exception as e:  # pragma: no cover - import guard
        logger.debug("Cannot import DB layer for spread lookup: %s", e)
        return {}

    try:
        db = SessionLocal()
    except Exception as e:
        logger.debug("Could not open DB session for spread lookup: %s", e)
        return {}

    try:
        rows = (
            db.query(Instrument.symbol, Instrument.typical_spread_pips)
            .filter(Instrument.symbol.in_(instruments))
            .all()
        )
        return {symbol: float(spread) for symbol, spread in rows if spread is not None}
    except Exception as e:
        logger.debug("Per-pair spread lookup failed for %s: %s", instruments, e)
        return {}
    finally:
        try:
            db.close()
        except Exception:  # pragma: no cover - defensive
            pass


def _lookup_typical_spread(instrument: str) -> float | None:
    """Single-pair wrapper around :func:`_lookup_typical_spreads` kept
    for back-compat with the v0.3.0 call sites in this module. New
    callers (and v0.4.0+ orchestrator code) should prefer the bulk
    helper so multi-pair upgrades stay zero-touch.
    """
    found = _lookup_typical_spreads([instrument])
    return found.get(instrument)


_candle_cache: ContextVar[dict[tuple, pd.DataFrame] | None] = ContextVar(
    "agentfx_candle_cache", default=None
)


class IncompleteCandleWindow(FileNotFoundError):
    pass


def _candle_starts(
    granularity: str, start: datetime, end: datetime
) -> pd.DatetimeIndex:
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS
    from agentfx.api.workers.market_calendar import (
        FX_ROLLOVER_NY,
        NEW_YORK,
    )

    granularity = granularity.upper()
    seconds = GRANULARITY_SECONDS.get(granularity)
    if seconds is None:
        raise IncompleteCandleWindow(f"cannot verify candle coverage for {granularity}")
    start_utc, end_utc = pd.to_datetime([start, end], utc=True)
    if seconds <= 3600:
        step = pd.Timedelta(seconds=seconds)
        expected = pd.date_range(start_utc.ceil(step), end_utc, freq=step)
    else:
        # OANDA's default daily alignment is 17:00 New York. Generate the
        # grid in wall time before localizing so the DST shift is not a gap.
        rollover = pd.Timedelta(hours=FX_ROLLOVER_NY.hour)
        local_start, local_end = (
            t.tz_convert(NEW_YORK).tz_localize(None) - rollover
            for t in (start_utc, end_utc)
        )
        if granularity in ("W", "M"):
            # Default weekly alignment is Friday; monthly starts on day 1.
            freq = "W-FRI" if granularity == "W" else "MS"
            aligned = pd.date_range(local_start.normalize(), local_end, freq=freq)
        else:
            step = pd.Timedelta(seconds=seconds)
            aligned = pd.date_range(local_start.ceil(step), local_end, freq=step)
        expected = (
            (aligned[aligned >= local_start] + rollover)
            .tz_localize(NEW_YORK, ambiguous="NaT", nonexistent="NaT")
            .dropna()
            .tz_convert("UTC")
        )

    return expected


def _check_candle_coverage(
    timestamps: pd.DatetimeIndex,
    granularity: str,
    start: datetime,
    end: datetime,
    *,
    exchange: str = "oanda",
    prove_quiet: Callable[[pd.Timestamp], bool] | None = None,
    prove_verified_gap: Callable[[pd.Timestamp, pd.Timestamp], bool] | None = None,
) -> None:
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    granularity = granularity.upper()
    if timestamps.empty:
        raise IncompleteCandleWindow("window contains no candles")
    expected = _candle_starts(granularity, start, end)
    seconds = GRANULARITY_SECONDS[granularity]
    for missing in expected.difference(timestamps):
        stop = None
        if exchange == "oanda" and granularity not in ("W", "M"):
            stop = _next_candle_start(granularity, missing, seconds)
            if _within_fx_closure(missing, stop - timedelta(microseconds=1)):
                continue
        if prove_quiet is not None and prove_quiet(missing):
            continue
        if prove_verified_gap is not None:
            if stop is None:
                stop = _next_candle_start(granularity, missing, seconds)
            if prove_verified_gap(missing, stop):
                continue
        raise IncompleteCandleWindow(f"missing {granularity} candle at {missing}")


def _verified_gap_proof(
    db: Session,
    exchange: str,
    instrument: str,
    timeframe: str,
    on_verified_gap: Callable[[VerifiedGap], None],
) -> Callable[[pd.Timestamp, pd.Timestamp], bool]:
    from sqlalchemy.exc import SQLAlchemyError

    from agentfx.api.services.verified_gap import VerifiedGapService

    gaps: list[VerifiedGap] | None = None

    def prove(start: pd.Timestamp, stop: pd.Timestamp) -> bool:
        nonlocal gaps
        if gaps is None:
            try:
                recorded = VerifiedGapService.get_verified_gaps(
                    db, exchange, instrument, timeframe
                )
            except SQLAlchemyError as exc:
                raise IncompleteCandleWindow(
                    "could not read verified empty gaps"
                ) from exc
            gaps = []
            for left, right in recorded:
                if not isinstance(left, datetime) or not isinstance(right, datetime):
                    continue
                try:
                    if left.utcoffset() is None or right.utcoffset() is None:
                        continue
                    left, right = left.astimezone(UTC), right.astimezone(UTC)
                except (OverflowError, ValueError):
                    continue
                if left < right:
                    gaps.append(VerifiedGap(instrument, timeframe, left, right))
            gaps.sort()
        for gap in gaps:
            if gap.start > start:
                break
            if stop <= gap.end:
                on_verified_gap(gap)
                return True
        return False

    return prove


def _within_fx_closure(start: pd.Timestamp, last: pd.Timestamp) -> bool:
    from agentfx.api.workers.market_calendar import (
        NEW_YORK,
        holiday_closures,
        market_closure_at,
    )

    closure = market_closure_at(start)
    if closure[0] and market_closure_at(last) == closure:
        return True
    local_start, local_last = (ts.tz_convert(NEW_YORK) for ts in (start, last))
    # OANDA's FX session has a 16:59–17:05 New York rollover break.
    # A documented holiday reopen takes precedence over the usual break.
    return (
        local_start.date() == local_last.date()
        and local_start.hour * 60 + local_start.minute >= 16 * 60 + 59
        and local_last.hour * 60 + local_last.minute < 17 * 60 + 5
        and not any(
            end.date() == last.tz_convert(UTC).date() and end <= last
            for _, end in holiday_closures()
        )
    )


def _next_candle_start(
    granularity: str, start: pd.Timestamp, seconds: int
) -> pd.Timestamp:
    if seconds <= 3600:
        return start + timedelta(seconds=seconds)
    return _candle_starts(granularity, start, start + timedelta(seconds=2 * seconds))[1]


def _volume_parents(granularity: str) -> tuple[str, ...]:
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    child_seconds = GRANULARITY_SECONDS.get(granularity)
    if child_seconds is None or granularity in ("W", "M"):
        return ()
    return tuple(
        name
        for name, seconds in sorted(
            GRANULARITY_SECONDS.items(), key=lambda item: item[1]
        )
        if name != "M" and seconds > child_seconds and seconds % child_seconds == 0
    )


def _intermediate_bars_consistent(
    series,
    intermediate: list[str],
    left: pd.Timestamp,
    right: pd.Timestamp,
    child_seconds: int,
    child_volumes: pd.Series,
    volume: Callable[[object], int | None],
) -> bool:
    from agentfx.api.models import Candle
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    max_tf_seconds = max(GRANULARITY_SECONDS[tf] for tf in intermediate)
    rows = (
        series.with_entities(
            Candle.timeframe, Candle.timestamp, Candle.volume, Candle.complete
        )
        .filter(
            Candle.timeframe.in_(intermediate),
            Candle.timestamp >= left - timedelta(seconds=max_tf_seconds),
            Candle.timestamp < right,
        )
        .all()
    )
    if not rows:
        return True

    grids: dict[str, pd.DatetimeIndex] = {}
    seen: set[tuple[str, pd.Timestamp]] = set()
    child_step = timedelta(seconds=child_seconds)
    for row in rows:
        tf = row.timeframe
        tf_seconds = GRANULARITY_SECONDS[tf]
        ts = pd.to_datetime(row.timestamp, utc=True)
        sub_end = _next_candle_start(tf, ts, tf_seconds)
        if sub_end <= left:
            continue
        sub_vol = volume(row)
        if sub_vol is None:
            return False
        if (tf, ts) in seen:
            return False
        seen.add((tf, ts))
        grid = grids.get(tf)
        if grid is None:
            grid = _candle_starts(
                tf,
                left - timedelta(seconds=tf_seconds),
                right - timedelta(microseconds=1),
            )
            grids[tf] = grid
        if ts not in grid:
            return False
        if ts < left or sub_end > right:
            overlap_start = max(ts, left)
            overlap_end = min(sub_end, right)
            if overlap_end - overlap_start >= child_step:
                contained = child_volumes.iloc[
                    child_volumes.index.searchsorted(
                        overlap_start
                    ) : child_volumes.index.searchsorted(
                        overlap_end - child_step, side="right"
                    )
                ]
                if not contained.empty and sum(contained) > sub_vol:
                    return False
            continue
        if tf_seconds % child_seconds == 0:
            sub_observed = child_volumes.iloc[
                child_volumes.index.searchsorted(ts) : child_volumes.index.searchsorted(
                    sub_end
                )
            ]
            if sub_observed.empty or sum(sub_observed) != sub_vol:
                return False
        else:
            overlap = child_volumes.iloc[
                child_volumes.index.searchsorted(
                    ts - child_step, side="right"
                ) : child_volumes.index.searchsorted(sub_end)
            ]
            if overlap.empty or sum(overlap) < sub_vol:
                return False
            if sub_end - ts >= child_step:
                contained = child_volumes.iloc[
                    child_volumes.index.searchsorted(
                        ts
                    ) : child_volumes.index.searchsorted(
                        sub_end - child_step, side="right"
                    )
                ]
                if not contained.empty and sum(contained) > sub_vol:
                    return False
    return True


def _quiet_candle_proof(
    db: Session,
    exchange: str,
    instrument: str,
    granularity: str,
    start: datetime,
    end: datetime,
    candles: list[Candle],
) -> Callable[[pd.Timestamp], bool]:
    from agentfx.api.models import Candle
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    parent_candidates = _volume_parents(granularity) if exchange == "oanda" else ()
    if not parent_candidates:
        return lambda _: False

    child_seconds = GRANULARITY_SECONDS[granularity]
    finer = [
        name for name, seconds in GRANULARITY_SECONDS.items() if seconds < child_seconds
    ]
    start_utc, end_utc = pd.to_datetime([start, end], utc=True)
    available_parents: tuple[str, ...] | None = None
    parent_grids: dict[str, pd.DatetimeIndex] = {}
    child_volumes = pd.Series(dtype=object)
    accounted: dict[tuple[str, pd.Timestamp], str] = {}
    wider_consistent: dict[tuple[str, pd.Timestamp], bool] = {}
    series = db.query(Candle).filter(
        Candle.exchange == exchange, Candle.instrument == instrument
    )

    def volume(candle) -> int | None:
        value = candle.volume
        if (
            candle.complete is True
            and value is not None
            and 0 < value <= 2**53
            and float(value).is_integer()
        ):
            return int(value)
        return None

    def parent_bounds(
        parent: str, missing: pd.Timestamp
    ) -> tuple[pd.Timestamp, pd.Timestamp] | None:
        parent_seconds = GRANULARITY_SECONDS[parent]
        parents = parent_grids.get(parent)
        if parents is None:
            parent_step = timedelta(seconds=parent_seconds)
            parents = _candle_starts(
                parent, start_utc - 2 * parent_step, end_utc + 2 * parent_step
            )
            parent_grids[parent] = parents
        position = parents.searchsorted(missing, side="right") - 1
        if position < 0 or position + 1 >= len(parents):
            return None
        return parents[position], parents[position + 1]

    def wider_parents_consistent(parent_index: int, missing: pd.Timestamp) -> bool:
        assert available_parents is not None
        for wider in available_parents[parent_index + 1 :]:
            bounds = parent_bounds(wider, missing)
            if bounds is None:
                continue
            w_left, w_right = bounds
            key = (wider, w_left)
            cached = wider_consistent.get(key)
            if cached is not None:
                if not cached:
                    return False
                continue
            wider_rows = (
                series.with_entities(Candle.volume, Candle.complete)
                .filter(Candle.timeframe == wider, Candle.timestamp == w_left)
                .limit(2)
                .all()
            )
            if not wider_rows:
                wider_consistent[key] = True
                continue
            if len(wider_rows) != 1:
                wider_consistent[key] = False
                return False
            if wider_rows[0].complete is not True:
                wider_consistent[key] = True
                continue
            wider_vol = volume(wider_rows[0])
            if wider_vol is None:
                wider_consistent[key] = False
                return False
            complete_observed = child_volumes.iloc[
                child_volumes.index.searchsorted(
                    w_left
                ) : child_volumes.index.searchsorted(w_right)
            ].dropna()
            if not complete_observed.empty and sum(complete_observed) > wider_vol:
                wider_consistent[key] = False
                return False
            wider_consistent[key] = True
        return True

    def evaluate_parent(parent: str, missing: pd.Timestamp) -> str:
        parent_seconds = GRANULARITY_SECONDS[parent]
        bounds = parent_bounds(parent, missing)
        if bounds is None:
            return "inconclusive"
        left, right = bounds
        key = (parent, left)
        if key in accounted:
            return accounted[key]

        child_starts = _candle_starts(
            granularity, left, right - timedelta(microseconds=1)
        )
        # A partial or misaligned parent cannot prove a quiet interval.
        if (
            child_starts.empty
            or child_starts[0] != left
            or _next_candle_start(granularity, child_starts[-1], child_seconds) != right
            or child_starts[0] < start_utc
            or child_starts[-1] > end_utc
        ):
            accounted[key] = "inconclusive"
            return "inconclusive"

        parent_rows = (
            series.with_entities(Candle.volume, Candle.complete)
            .filter(Candle.timeframe == parent, Candle.timestamp == left)
            .limit(2)
            .all()
        )
        if not parent_rows:
            accounted[key] = "absent"
            return "absent"
        if len(parent_rows) != 1:
            accounted[key] = "contradicted"
            return "contradicted"

        parent_vol = volume(parent_rows[0])
        observed = child_volumes.iloc[
            child_volumes.index.searchsorted(left) : child_volumes.index.searchsorted(
                right
            )
        ]
        if (
            parent_vol is None
            or observed.empty
            or not observed.index.is_unique
            or not observed.index.isin(child_starts).all()
            or not observed.notna().all()
            or sum(observed) != parent_vol
        ):
            accounted[key] = "contradicted"
            return "contradicted"

        intermediate = [
            name
            for name, seconds in GRANULARITY_SECONDS.items()
            if child_seconds < seconds < parent_seconds
        ]
        if intermediate and not _intermediate_bars_consistent(
            series,
            intermediate,
            left,
            right,
            child_seconds,
            child_volumes,
            volume,
        ):
            accounted[key] = "contradicted"
            return "contradicted"

        accounted[key] = "proved"
        return "proved"

    def prove(missing: pd.Timestamp) -> bool:
        nonlocal available_parents, child_volumes
        if available_parents is None:
            present = {
                tf
                for (tf,) in series.with_entities(Candle.timeframe)
                .filter(Candle.timeframe.in_(parent_candidates))
                .distinct()
                .all()
            }
            available_parents = tuple(p for p in parent_candidates if p in present)
            child_volumes = pd.Series(
                [volume(row) for row in candles],
                index=pd.to_datetime([row.timestamp for row in candles], utc=True),
                dtype=object,
            ).sort_index()
        if not available_parents:
            return False
        if finer:
            # A matching parent is not proof if another stored series saw ticks.
            stop = _next_candle_start(granularity, missing, child_seconds)
            if (
                series.with_entities(Candle.timestamp)
                .filter(
                    Candle.timeframe.in_(finer),
                    Candle.timestamp >= missing,
                    Candle.timestamp < stop,
                )
                .first()
                is not None
            ):
                return False
        for idx, parent in enumerate(available_parents):
            outcome = evaluate_parent(parent, missing)
            if outcome == "proved":
                return wider_parents_consistent(idx, missing)
            if outcome == "contradicted":
                return False
        return False

    return prove


@contextmanager
def reuse_candles() -> Iterator[None]:
    """Within this block, ``run_backtest_from_db`` loads each candle
    window from the database once. Used by the ±10% robustness check
    (AFX-153), which backtests many variants of one strategy on the same
    OOS folds."""
    token = _candle_cache.set({})
    try:
        yield
    finally:
        _candle_cache.reset(token)


def run_backtest_from_db(
    instrument: str,
    granularity: str = "M1",
    start: datetime | None = None,
    end: datetime | None = None,
    strategy_name: str = "ma",
    strategy_params: dict | None = None,
    spread_pips: float | None = None,
    slippage_pips_per_side: float = 0.0,
    max_abs_position: int = 1,
    max_trades_per_hour: int = 60,
    daily_loss_threshold: float = 0.02,
    capture_signals: bool = False,
    account_balance: float = _DEFAULT_ACCOUNT_BALANCE,
    position_size: int = 10000,
    leverage: int = DEFAULT_LEVERAGE,
    require_full_window: bool = False,
    require_complete_coverage: bool = False,
    *,
    on_verified_gap: Callable[[VerifiedGap], None] | None = None,
    catastrophic_min_hold: bool = True,
    wick_gap_fills: bool = True,
    wick_spread_triggers: bool = True,
) -> dict[str, Any]:
    """Run backtest using candle data from PostgreSQL database.

    This function reads candle data from the database (populated by the
    candle ingestion worker) and runs a backtest with the specified strategy.

    Args:
        instrument: Currency pair (e.g., EUR_USD)
        granularity: Candle timeframe (M1, M5, H1, etc.)
        start: Start datetime for backtest
        end: End datetime for backtest
        strategy_name: Strategy to use (ma, rsi, donchian)
        strategy_params: Strategy parameters (e.g., {fast: 10, slow: 50})
        spread_pips: Spread cost in pips
        slippage_pips_per_side: Slippage per side in pips
        max_abs_position: Maximum position size
        max_trades_per_hour: Rate limit for trades
        daily_loss_threshold: Daily loss threshold for halting
        capture_signals: If True, capture trade signals for visualization
        account_balance: Starting account balance in dollars
        position_size: Position size in units (10000 = 0.1 lot)
        require_complete_coverage: Refuse windows with unexplained OANDA candle gaps.
        on_verified_gap: Opt in to provider-confirmed gaps and report each gap used.
        catastrophic_min_hold, wick_gap_fills, wick_spread_triggers:
            Disable only for read-only replay of the pre-change execution model.

    Returns:
        dict with backtest results including:
            - pair: Instrument
            - start/end: Data range
            - n: Number of candles
            - metrics: Performance metrics (sharpe, max_drawdown, etc.)
            - policy: Policy application results
            - params: Strategy parameters
            - signals: Trade signals (if capture_signals=True)
            - trades: Individual trades (if capture_signals=True)
    """
    strategy_params = strategy_params or {}

    # Resolve per-pair typical spread when caller didn't pin a value.
    # OANDA's actual cost varies by pair (EUR_USD ~0.6 pips, USD_CAD ~1.5
    # pips); seeded by scripts/seed_instruments.py from live pricing.
    if spread_pips is None:
        looked_up = _lookup_typical_spread(instrument)
        if looked_up is None:
            logger.warning(
                "No typical_spread_pips on instruments row for %s — "
                "defaulting to 0.5 pips. Run scripts/seed_instruments.py "
                "--refresh-spreads to populate.",
                instrument,
            )
            spread_pips = 0.5
        else:
            spread_pips = looked_up

    # Load data from database (once per window inside `reuse_candles`)
    cache = _candle_cache.get()
    require_full_window |= require_complete_coverage
    cache_key = (
        instrument,
        granularity,
        start,
        end,
        require_full_window,
        require_complete_coverage,
        on_verified_gap,
    )
    if cache is not None and cache_key in cache:
        df = cache[cache_key]
    else:
        df = load_price_df_from_db(
            instrument=instrument,
            granularity=granularity,
            start=start,
            end=end,
            **({"require_full_window": True} if require_full_window else {}),
            **(
                {"require_complete_coverage": True} if require_complete_coverage else {}
            ),
            **(
                {"on_verified_gap": on_verified_gap}
                if on_verified_gap is not None
                else {}
            ),
        )
        if cache is not None:
            cache[cache_key] = df

    # Pip size for the instrument — needed for both cost application and
    # DSL strategies (their stop/target are in pips).
    def pip_size_for_pair(p: str) -> float:
        return 0.01 if p.upper().endswith("JPY") or "_JPY" in p.upper() else 0.0001

    pip_size = pip_size_for_pair(instrument)

    # Create strategy and generate signals — DSL strategies need pip_size
    # for the stop/target/max_hold exit walker; classic ones ignore it.
    strat = make_strategy(
        strategy_name,
        pip_size=pip_size,
        wick_half_spread=spread_pips * pip_size / 2 if wick_spread_triggers else 0.0,
        **strategy_params,
    )
    pconf = PolicyConfig(
        max_abs_position=max_abs_position,
        max_trades_per_hour=max_trades_per_hour,
        daily_loss_threshold=daily_loss_threshold,
    )
    presult, rets, swap_ret, execution = _simulate_signals(
        strat,
        df,
        instrument,
        pconf,
        account_balance,
        leverage,
        spread_pips,
        2.0 * slippage_pips_per_side,
        **({"catastrophic_min_hold": False} if not catastrophic_min_hold else {}),
        **({"wick_gap_fills": False} if not wick_gap_fills else {}),
    )
    signals = presult.adjusted_signals
    # DSL strategies expose `exit_reasons_by_ts` populated during
    # generate_signals — bar timestamp → 'stop'/'target'/'max_hold'/
    # 'opposite_flip'/'catastrophic_stop'. Classic (MA/RSI/Donchian) strategies don't have
    # exit walkers and produce no reasons. The chart marker UI shows
    # the reason on each exit so users can tell "max_hold expired,
    # re-entered" from "stop hit, re-entered" without re-deriving from
    # prices (UAT 2026-06-17 OBV-seed confusion).
    exit_reasons_by_ts: dict = getattr(strat, "exit_reasons_by_ts", {}) or {}
    # Resting stops and wick-mode SL/TP can fill away from the bar close.
    exit_prices_by_ts: dict = getattr(strat, "exit_prices_by_ts", {}) or {}

    total_pips = spread_pips + 2.0 * slippage_pips_per_side
    if total_pips > 0:
        trade_points = signals.diff().fillna(0).ne(0)
        cost_ret = (-total_pips * pip_size) / df["close"]
        cost_ret = cost_ret.where(trade_points, other=0.0)
        rets = rets + cost_ret

    rets = rets + swap_ret

    metrics = summarize(
        rets, signals, close=_stop_adjusted_close(df["close"], execution)
    )

    result: dict[str, Any] = {
        "pair": instrument,
        "start": df.index.min().isoformat() if len(df) else None,
        "end": df.index.max().isoformat() if len(df) else None,
        "n": int(len(df)),
        "metrics": metrics,
        "policy": {
            "trades_blocked": presult.trades_blocked_rate,
            "halted_days": presult.halted_days,
            "config": {
                "max_abs_position": max_abs_position,
                "max_trades_per_hour": max_trades_per_hour,
                "daily_loss_threshold": daily_loss_threshold,
            },
        },
        "params": {
            "strategy_name": strategy_name,
            "strategy_params": strategy_params,
            "costs": {
                "spread_pips": spread_pips,
                "slippage_pips_per_side": slippage_pips_per_side,
            },
            "account_balance": account_balance,
            "position_size": position_size,
        },
    }

    # Capture signals and trades for visualization
    if capture_signals:
        signal_list = []
        trade_list = []
        trade_id = 0
        leverage_cap_hits = 0
        is_dsl = isinstance(strat, CompiledDSLStrategy)

        # Compounded sizing: position size on each new DSL trade is computed
        # against the running balance (starting balance + sum of realised
        # net P&L from prior closed trades), not the static starting capital.
        # Matches what a real OANDA account does — profits grow the next
        # trade's risk capital, losses shrink it. The rets-based equity
        # curve already compounds; this keeps the per-trade dollar ledger
        # consistent with that assumption.
        current_balance = float(account_balance)
        peak_balance = current_balance

        # Get indicator values based on strategy
        indicator_df = _get_indicator_values(strat, df, strategy_name, strategy_params)

        # Iterate through signals to capture entries/exits
        prev_signal = 0
        entry_time = None
        entry_price = None
        entry_signal = 0

        for i, (timestamp, signal_val) in enumerate(signals.items()):
            signal_val = int(signal_val)

            if signal_val != prev_signal:
                # Get indicator values at the SIGNAL bar (previous bar),
                # not the entry bar. The signal is shifted by 1 bar to
                # prevent lookahead, so the indicator that triggered the
                # trade is from the bar before.
                indicator_values = {}
                if indicator_df is not None:
                    ts_idx = (
                        indicator_df.index.get_loc(timestamp)
                        if timestamp in indicator_df.index
                        else -1
                    )
                    signal_bar_idx = ts_idx - 1 if ts_idx > 0 else ts_idx
                    if signal_bar_idx >= 0:
                        signal_bar_ts = indicator_df.index[signal_bar_idx]
                        for col in indicator_df.columns:
                            val = indicator_df.loc[signal_bar_ts, col]
                            if pd.notna(val):
                                indicator_values[col] = float(val)

                # Determine signal type
                exit_reason = (
                    None  # Reset per iteration; only meaningful on exit signals
                )
                if prev_signal == 0 and signal_val != 0:
                    # Entry
                    signal_type = "entry_long" if signal_val > 0 else "entry_short"
                    entry_time = timestamp
                    entry_price = float(df.loc[timestamp, "close"])
                    entry_signal = signal_val
                elif prev_signal != 0 and (
                    signal_val == 0 or signal_val != prev_signal
                ):
                    # Exit (or flip — close current position first)
                    signal_type = "exit_long" if prev_signal > 0 else "exit_short"
                    # Wick-mode SL/TP fills at the order level or gap open;
                    # every other exit fills at the bar close.
                    exit_price_override = exit_prices_by_ts.get(timestamp)
                    if exit_price_override is not None:
                        exit_price = float(exit_price_override)
                    else:
                        exit_price = float(df.loc[timestamp, "close"])
                    # Look up the structural reason the compiler emitted
                    # for this exit so we can annotate both the signal
                    # and trade rows. Missing key (e.g. policy-driven
                    # exit emitted post-compiler by apply_policies) just
                    # leaves it absent.
                    exit_reason = exit_reasons_by_ts.get(timestamp)

                    # Calculate trade P&L
                    if entry_time is not None and entry_price is not None:
                        direction = "long" if entry_signal > 0 else "short"

                        # Per-trade position sizing:
                        #   - DSL strategies: risk_pct × account_balance, with
                        #     a leverage cap (clamps notional to leverage × balance).
                        #   - Classic strategies: fixed `position_size` arg.
                        # Pip→USD conversion uses the entry close so a 1-pip
                        # move on USD/JPY at 150 correctly worth less in USD
                        # than on EUR/USD at 1.10.
                        executed = (
                            execution.closed.get(i) if execution is not None else None
                        )
                        if executed is not None and executed.units is not None:
                            trade_units = executed.units
                            leverage_cap_hits += int(executed.was_capped)
                        elif is_dsl:
                            # Pass the *running* balance, not the starting
                            # one — this is what makes sizing compound with
                            # realised P&L. Floor at 0 to keep the helper's
                            # arithmetic well-defined on a busted account;
                            # _dsl_position_size already enforces units >= 1.
                            sizing_balance = max(current_balance, 0.0)
                            trade_units, was_capped = _dsl_position_size(
                                strat,
                                instrument,
                                entry_price,
                                sizing_balance,
                                leverage,
                            )
                            if was_capped:
                                leverage_cap_hits += 1
                        else:
                            trade_units = int(position_size)
                        pip_value_usd = _pip_value_usd(instrument, entry_price)

                        # Spread, slippage and swap costs per round trip.
                        # The `rets` series above charges (spread_pips + 2 *
                        # slippage_pips_per_side) at each signal-change bar; to
                        # keep the per-trade ledger consistent with what Sharpe
                        # sees, we attribute the same total to each closed
                        # trade. Slippage is execution friction (entry + exit
                        # = 2 sides), spread is the OANDA fee paid once over
                        # the round trip.
                        # Swap is the sum of per-bar overnight financing
                        # returns inside the trade window (entry, exit],
                        # converted to pips using entry price as reference.
                        # Sign-flipped because swap_ret > 0 means the position
                        # gained, while *_cost_pips uses cost convention
                        # (positive = cost subtracted from net_pips).
                        spread_cost_pips = spread_pips
                        slippage_cost_pips = 2.0 * slippage_pips_per_side
                        trade_swap_ret = (
                            executed.swap_return
                            if executed is not None
                            else float(
                                swap_ret.loc[
                                    (swap_ret.index > entry_time)
                                    & (swap_ret.index <= timestamp)
                                ].sum()
                            )
                        )
                        pips, swap_cost_pips, net_pips = _realized_pips(
                            entry_price,
                            exit_price,
                            entry_signal,
                            pip_size,
                            spread_cost_pips,
                            slippage_cost_pips,
                            trade_swap_ret,
                        )

                        gross_pnl = pips * pip_value_usd * trade_units
                        net_pnl_dollars = net_pips * pip_value_usd * trade_units
                        trade_list.append(
                            {
                                "id": f"trade_{trade_id}",
                                "direction": direction,
                                "entry_timestamp": entry_time.isoformat(),
                                "exit_timestamp": timestamp.isoformat(),
                                "entry_price": entry_price,
                                "exit_price": exit_price,
                                "pips": pips,
                                "spread_cost_pips": spread_cost_pips,
                                "slippage_cost_pips": slippage_cost_pips,
                                "swap_cost_pips": swap_cost_pips,
                                "net_pips": net_pips,
                                "gross_pnl_dollars": gross_pnl,
                                "spread_cost_dollars": spread_cost_pips
                                * pip_value_usd
                                * trade_units,
                                "slippage_cost_dollars": slippage_cost_pips
                                * pip_value_usd
                                * trade_units,
                                "swap_cost_dollars": swap_cost_pips
                                * pip_value_usd
                                * trade_units,
                                "net_pnl_dollars": net_pnl_dollars,
                                "duration_minutes": (
                                    timestamp - entry_time
                                ).total_seconds()
                                / 60,
                                "position_size": trade_units,
                                "balance_after": current_balance + net_pnl_dollars,
                                "exit_reason": exit_reason,
                            }
                        )
                        current_balance += net_pnl_dollars
                        peak_balance = max(peak_balance, current_balance)
                        trade_id += 1

                    # If flipping to a new position, open the new entry
                    if signal_val != 0:
                        # Emit exit signal for closed position
                        signal_list.append(
                            {
                                "timestamp": timestamp.isoformat(),
                                "signal": 0,
                                "signal_type": signal_type,
                                "price": float(df.loc[timestamp, "close"]),
                                "indicator_values": indicator_values,
                                "exit_reason": exit_reason,
                            }
                        )
                        # Set up entry signal for the new position
                        entry_time = timestamp
                        entry_price = exit_price
                        entry_signal = signal_val
                        signal_type = "entry_long" if signal_val > 0 else "entry_short"
                    else:
                        entry_time = None
                        entry_price = None

                signal_list.append(
                    {
                        "timestamp": timestamp.isoformat(),
                        "signal": signal_val,
                        "signal_type": signal_type,
                        "price": (
                            exit_prices_by_ts[timestamp]
                            if exit_reason == "catastrophic_stop"
                            else float(df.loc[timestamp, "close"])
                        ),
                        "indicator_values": indicator_values,
                        # Only set on exit-shaped signals; entries leave
                        # it as None (the field is always present in the
                        # JSON so the frontend doesn't have to guard
                        # `?? null` everywhere).
                        "exit_reason": (
                            exit_reason if signal_type.startswith("exit_") else None
                        ),
                    }
                )

            prev_signal = signal_val

        result["signals"] = signal_list
        result["trades"] = trade_list
        # Sizing context for the UI — lets the page show "leverage cap
        # hit on N trades" and the leverage setting used.
        result["sizing"] = {
            "account_balance": account_balance,
            "starting_balance": float(account_balance),
            "ending_balance": current_balance,
            "peak_balance": peak_balance,
            "compounded": is_dsl,
            "account_currency": "USD",
            "leverage": leverage,
            "leverage_cap_hits": leverage_cap_hits,
            "is_dsl_risk_sized": is_dsl,
        }

        # ── Trade-ledger metrics (canonical) ──
        # Overwrite Sharpe / MaxDD / CAGR / HitRate / n_trades / total_return
        # with values derived from the *risk-sized, compounded* dollar
        # ledger. The previous bar-level computation assumed a fictional
        # always-100%-invested unit-position strategy and routinely
        # disagreed with the hero's realised account change. Trade-ledger
        # is the version every other surface in the platform (hero chip,
        # ending_balance, peak_balance, cost breakdown) is consistent
        # with — picking it as canonical means the hero, the tiles, and
        # the WF table (on new runs) all tell the same story.
        from agentfx.core.metrics import summarize_from_trade_ledger

        ledger = summarize_from_trade_ledger(
            trade_list,
            starting_balance=float(account_balance),
            window_start=df.index[0].to_pydatetime() if len(df) else start,
            window_end=df.index[-1].to_pydatetime() if len(df) else end,
        )
        # Drop balance fields out of the metrics dict — those already live
        # under result["sizing"] for the UI hero. Keeping them only on the
        # canonical surface avoids two competing copies that can drift.
        for k in (
            "sharpe",
            "mdd",
            "max_drawdown",
            "hit_rate",
            "cagr",
            "n_trades",
            "total_return",
        ):
            metrics[k] = ledger[k]

        # Compute additional metrics from closed trades
        if trade_list:
            pips_list = [t["pips"] for t in trade_list]
            wins = [p for p in pips_list if p > 0]
            losses = [p for p in pips_list if p < 0]

            # avg_win/avg_loss as decimal price returns (frontend multiplies by 10000 for pips display)
            metrics["avg_win"] = (sum(wins) / len(wins)) * pip_size if wins else 0.0
            metrics["avg_loss"] = (
                (sum(losses) / len(losses)) * pip_size if losses else 0.0
            )
            metrics["profit_factor"] = sum(wins) / abs(sum(losses)) if losses else 0.0

            # Max consecutive losses
            max_consec = 0
            current_consec = 0
            for p in pips_list:
                if p < 0:
                    current_consec += 1
                    max_consec = max(max_consec, current_consec)
                else:
                    current_consec = 0
            metrics["max_consecutive_losses"] = max_consec

            # Average trade duration
            durations = [t["duration_minutes"] for t in trade_list]
            metrics["avg_trade_duration"] = (
                sum(durations) / len(durations) / 60.0
            )  # in hours

            # Pips-based extended metrics
            total_pips_val = sum(t["pips"] for t in trade_list)
            total_spread = sum(t["spread_cost_pips"] for t in trade_list)
            total_slippage = sum(t["slippage_cost_pips"] for t in trade_list)
            total_swap = sum(t["swap_cost_pips"] for t in trade_list)
            metrics["total_pips"] = total_pips_val
            metrics["avg_pips_per_trade"] = total_pips_val / len(trade_list)
            metrics["total_spread_cost_pips"] = total_spread
            metrics["total_slippage_cost_pips"] = total_slippage
            metrics["total_swap_cost_pips"] = total_swap
            metrics["net_pips"] = (
                total_pips_val - total_spread - total_slippage - total_swap
            )

            # Dollar-based extended metrics
            metrics["gross_pnl_dollars"] = sum(
                t["gross_pnl_dollars"] for t in trade_list
            )
            metrics["total_spread_cost_dollars"] = sum(
                t["spread_cost_dollars"] for t in trade_list
            )
            metrics["total_slippage_cost_dollars"] = sum(
                t["slippage_cost_dollars"] for t in trade_list
            )
            metrics["total_swap_cost_dollars"] = sum(
                t["swap_cost_dollars"] for t in trade_list
            )
            metrics["net_pnl_dollars"] = sum(t["net_pnl_dollars"] for t in trade_list)

    return result


def _get_indicator_values(
    strat: Strategy,
    df: pd.DataFrame,
    strategy_name: str,
    strategy_params: dict,
) -> pd.DataFrame | None:
    """Calculate indicator values for visualization.

    Args:
        strat: Strategy instance
        df: Price DataFrame
        strategy_name: Name of strategy
        strategy_params: Strategy parameters

    Returns:
        DataFrame with indicator columns, or None if not applicable
    """
    strategy_name = strategy_name.lower()

    if strategy_name == "dsl":
        # Walk the spec's entry conditions, collect every unique
        # IndicatorCall, and evaluate each into its own column. This is
        # what lets the trade-marker UI show the value that actually
        # triggered the trade (`indicator_values` dict on each signal
        # row, captured at the signal bar one step before the trade
        # bar — see the `signal_bar_idx = ts_idx - 1` walk above).
        #
        # Without this branch, every DSL-strategy trade signal carries
        # an empty indicator_values dict, so the chart marker has
        # nothing to display — users cannot read off what RSI/OBV/MACD
        # was when the trade fired, and can't easily verify alignment
        # between trade markers and the indicator line. UAT 2026-06-17.
        try:
            from agentfx.core.dsl import StrategySpec
            from agentfx.core.dsl.grammar import (
                AndCondition,
                Comparison,
                IndicatorCall,
                OrCondition,
            )
            from agentfx.core.dsl.indicators import evaluate_indicator
        except ImportError:
            return None

        spec_data = strategy_params.get("spec")
        if spec_data is None:
            return None
        try:
            spec = (
                spec_data
                if isinstance(spec_data, StrategySpec)
                else StrategySpec.from_stored_genome(spec_data)
            )
        except Exception:
            return None

        # Deduplicate by (ind name, args tuple) so e.g. an spec that
        # uses sma(20) on both long and short branches yields one
        # `sma(20)` column instead of two.
        seen: dict[tuple[str, tuple[float, ...]], IndicatorCall] = {}

        def visit(node: object) -> None:
            if isinstance(node, IndicatorCall):
                key = (node.ind, tuple(node.args))
                seen.setdefault(key, node)
            elif isinstance(node, Comparison):
                visit(node.lhs)
                visit(node.rhs)
            elif isinstance(node, (AndCondition, OrCondition)):
                for sub in node.args:
                    visit(sub)

        if spec.entry.long is not None:
            visit(spec.entry.long)
        if spec.entry.short is not None:
            visit(spec.entry.short)
        if not seen:
            return None

        columns: dict[str, pd.Series] = {}
        for call in seen.values():
            # Column label mirrors the JS labelFor() in
            # portal/web/src/utils/dslIndicators.ts so the chart's
            # marker-text lookup (which match by indicator-name prefix)
            # finds these keys. Format float args as ints when whole-
            # numbered to match the JS Number.toString() behaviour.
            if not call.args:
                label = call.ind
            else:
                args_str = ", ".join(
                    str(int(a)) if a == int(a) else str(a) for a in call.args
                )
                label = f"{call.ind}({args_str})"
            try:
                columns[label] = evaluate_indicator(df, call.ind, list(call.args))
            except Exception:
                # Visualisation is best-effort — one bad indicator
                # column shouldn't drop the whole capture.
                continue
        if not columns:
            return None
        return pd.DataFrame(columns, index=df.index)

    if strategy_name in ("ma", "mac", "ma_crossover", "macrossover"):
        fast = int(strategy_params.get("fast", 20))
        slow = int(strategy_params.get("slow", 50))
        return pd.DataFrame(
            {
                "fast_ma": df["close"].rolling(fast).mean(),
                "slow_ma": df["close"].rolling(slow).mean(),
            },
            index=df.index,
        )

    elif strategy_name in ("rsi", "rsi_mr", "rsi_mean_reversion"):
        window = int(
            strategy_params.get(
                "period", strategy_params.get("window", strategy_params.get("fast", 14))
            )
        )
        delta = df["close"].diff()
        gain = delta.where(delta > 0, 0).rolling(window).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window).mean()
        rs = gain / loss
        rsi = 100 - (100 / (1 + rs))
        return pd.DataFrame(
            {
                "rsi": rsi,
            },
            index=df.index,
        )

    elif strategy_name in ("donchian", "breakout", "donchian_breakout"):
        window = int(strategy_params.get("window", strategy_params.get("fast", 20)))
        return pd.DataFrame(
            {
                "upper_band": df["high"].rolling(window).max(),
                "lower_band": df["low"].rolling(window).min(),
            },
            index=df.index,
        )

    return None


def make_strategy(name: str, *, wick_half_spread: float = 0.0, **kwargs) -> Strategy:
    n = name.lower()
    if n == "dsl":
        # DSL dispatch: compile a v0.3.0 StrategySpec into a Strategy.
        # `spec` may be a StrategySpec instance or its dict form (for callers
        # that round-trip through JSON, e.g. the optimizer storing genomes).
        from agentfx.core.dsl import StrategySpec, compile_spec

        spec_data = kwargs.get("spec")
        if spec_data is None:
            raise ValueError(
                "strategy 'dsl' requires a 'spec' kwarg with a StrategySpec or dict"
            )
        if isinstance(spec_data, StrategySpec):
            spec = spec_data
        elif isinstance(spec_data, dict):
            spec = StrategySpec.from_stored_genome(spec_data)
        else:
            raise ValueError(
                f"'spec' must be StrategySpec or dict, got {type(spec_data).__name__}"
            )
        # pip_size required for stop/target enforcement. Caller (the
        # backtest engine) passes the instrument-correct value;
        # default of 0.0001 covers majors when the caller hasn't
        # threaded it through.
        pip_size = float(kwargs.get("pip_size", 0.0001))
        return compile_spec(spec, pip_size=pip_size, wick_half_spread=wick_half_spread)
    if n in ("ma", "mac", "ma_crossover", "macrossover"):
        return MACrossover(
            fast=int(kwargs.get("fast", 20)), slow=int(kwargs.get("slow", 50))
        )
    if n in ("rsi", "rsi_mr", "rsi_mean_reversion"):
        window = int(kwargs.get("period", kwargs.get("window", kwargs.get("fast", 14))))
        lower = float(kwargs.get("oversold", kwargs.get("lower", 30.0)))
        upper = float(kwargs.get("overbought", kwargs.get("upper", 70.0)))
        return RSIMeanReversion(window=window, lower=lower, upper=upper)
    if n in ("donchian", "breakout", "donchian_breakout"):
        window = int(kwargs.get("window", kwargs.get("period", kwargs.get("fast", 20))))
        return DonchianBreakout(window=window)
    raise ValueError(f"Unknown strategy: {name}")


def run_backtest(
    data_root: str,
    pair: str,
    start_days: int | None = None,
    strategy_name: str = "ma",
    strategy_params: dict | None = None,
    spread_pips: float | None = None,
    slippage_pips_per_side: float = 0.0,
    max_abs_position: int = 1,
    max_trades_per_hour: int = 60,
    daily_loss_threshold: float = 0.02,
    persist: bool = False,
    db_path: str | None = None,
) -> dict:
    strategy_params = strategy_params or {}
    if spread_pips is None:
        looked_up = _lookup_typical_spread(pair)
        if looked_up is None:
            logger.warning(
                "No typical_spread_pips for %s — defaulting to 0.5 pips. "
                "Run scripts/seed_instruments.py --refresh-spreads to populate.",
                pair,
            )
            spread_pips = 0.5
        else:
            spread_pips = looked_up
    end = datetime.now(UTC).replace(second=0, microsecond=0)
    start = end - timedelta(days=start_days) if start_days else None
    df = load_price_df(data_root, pair, start=start, end=end)

    def pip_size_for_pair(p: str) -> float:
        return 0.01 if p.upper().endswith("JPY") else 0.0001

    pip_size = pip_size_for_pair(pair)

    strat = make_strategy(
        strategy_name,
        pip_size=pip_size,
        wick_half_spread=spread_pips * pip_size / 2,
        **strategy_params,
    )
    pconf = PolicyConfig(
        max_abs_position=max_abs_position,
        max_trades_per_hour=max_trades_per_hour,
        daily_loss_threshold=daily_loss_threshold,
    )
    presult, rets, swap_ret, execution = _simulate_signals(
        strat,
        df,
        pair,
        pconf,
        _DEFAULT_ACCOUNT_BALANCE,
        DEFAULT_LEVERAGE,
        spread_pips,
        2.0 * slippage_pips_per_side,
    )
    signals = presult.adjusted_signals

    # Apply transaction costs on signal changes (approximate):
    # total cost per execution in pips = spread + 2*slippage (enter or exit)
    # convert pips to fractional return by pip_size / price

    total_pips = spread_pips + 2.0 * slippage_pips_per_side
    if total_pips > 0:
        trade_points = signals.diff().fillna(0).ne(0)
        # Cost return at trade points
        cost_ret = (-total_pips * pip_size) / df["close"]
        cost_ret = cost_ret.where(trade_points, other=0.0)
        rets = rets + cost_ret

    rets = rets + swap_ret

    metrics = summarize(
        rets, signals, close=_stop_adjusted_close(df["close"], execution)
    )
    result = {
        "pair": pair,
        "start": df.index.min().isoformat() if len(df) else None,
        "end": df.index.max().isoformat() if len(df) else None,
        "n": int(len(df)),
        "metrics": metrics,
        "policy": {
            "trades_blocked": presult.trades_blocked_rate,
            "halted_days": presult.halted_days,
            "config": {
                "max_abs_position": max_abs_position,
                "max_trades_per_hour": max_trades_per_hour,
                "daily_loss_threshold": daily_loss_threshold,
            },
        },
        "params": {
            "strategy_name": strategy_name,
            "strategy_params": strategy_params,
            "costs": {
                "spread_pips": spread_pips,
                "slippage_pips_per_side": slippage_pips_per_side,
            },
        },
    }
    if persist and db_path:
        reg = Registry(db_path=db_path)
        reg.init()
        reg.record_backtest(
            pair=pair,
            start_ts=result["start"],
            end_ts=result["end"],
            n=result["n"],
            metrics=result["metrics"],
            policy=result["policy"],
            params=result["params"],
        )
    return result


def backtest_pairs(
    data_root: str,
    pairs: list[str],
    start_days: int | None = None,
    strategy_name: str = "ma",
    strategy_params: dict | None = None,
    spread_pips: float | None = None,
    slippage_pips_per_side: float = 0.0,
    max_abs_position: int = 1,
    max_trades_per_hour: int = 60,
    daily_loss_threshold: float = 0.02,
    persist: bool = False,
    db_path: str | None = None,
) -> list[dict]:
    out = []
    for p in pairs:
        try:
            out.append(
                run_backtest(
                    data_root,
                    p,
                    start_days,
                    strategy_name,
                    strategy_params,
                    spread_pips=spread_pips,
                    slippage_pips_per_side=slippage_pips_per_side,
                    max_abs_position=max_abs_position,
                    max_trades_per_hour=max_trades_per_hour,
                    daily_loss_threshold=daily_loss_threshold,
                    persist=persist,
                    db_path=db_path,
                )
            )
        except Exception as e:
            out.append({"pair": p, "error": str(e)})
    return out
