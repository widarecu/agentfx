"""Unit tests for the v0.6.1 signal-tick + alignment helpers (US-024).

Locks the pieces that took Wilson's UAT run from monitoring-only to
actually trading:

- `align_to_granularity` — DST-safe rounding to the next M1/M5/M15/H1/D
  boundary.
- `pip_size_for_pair` + `granularity_to_seconds` — pure lookups.
- `_signal_tick` — one boundary tick end-to-end with mocked
  OandaClient + injected candle DataFrame:
   * long signal on flat position places order and persists Trade row.
   * flat signal on open position closes position and updates Trade
     row with exit_timestamp / pnl.
   * hold signal on matching position is a no-op.
   * stale candles skip signal evaluation + write
     USER_SIGNAL_SKIPPED_STALE.
- `_execute_loop` in signal-enabled mode fires the tick once per
  boundary and never on non-boundary iterations.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from agentfx.services.paper_runner import (
    DEFAULT_LOOKBACK_BARS,
    JUST_CLOSED_BAR_MAX_WAIT_SECONDS,
    _bar_wait_cap_seconds,
    _execute_loop,
    _signal_tick,
    align_to_granularity,
    granularity_to_seconds,
    pip_size_for_pair,
)


pytestmark = pytest.mark.unit


# ─────────────────────────────────────────────────────────────────────
# align_to_granularity
# ─────────────────────────────────────────────────────────────────────


class TestAlignToGranularity:
    def test_between_boundaries_rounds_up(self):
        # 12:00:15 → next M1 boundary is 12:01:00
        # (60s granularity, remainder 15, add 45)
        now = 43_215.0  # 12:00:15 in epoch modular arithmetic
        assert align_to_granularity(now, 60) == 43_260.0

    def test_on_boundary_advances_to_next(self):
        # Exactly on a boundary must NOT return the same instant —
        # otherwise the signal tick would fire twice.
        now = 60.0
        assert align_to_granularity(now, 60) == 120.0

    def test_h1_boundary(self):
        # 01:23:45 → next hour is 02:00:00
        now = 5_025.0  # ~01:23:45
        aligned = align_to_granularity(now, 3600)
        assert aligned == 7_200.0

    def test_d_boundary(self):
        # Halfway through a day → aligns to next midnight
        now = 43_200.0
        aligned = align_to_granularity(now, 86_400)
        assert aligned == 86_400.0

    def test_zero_granularity_returns_now(self):
        # Defensive — a misconfigured granularity of 0 shouldn't
        # divide-by-zero.
        assert align_to_granularity(100.0, 0) == 100.0


class TestGranularityToSeconds:
    @pytest.mark.parametrize(
        ("granularity", "expected"),
        [
            ("M1", 60),
            ("M5", 300),
            ("M15", 900),
            ("H1", 3600),
            ("H4", 14_400),
            ("D", 86_400),
            ("UNKNOWN", 60),  # Fallback
        ],
    )
    def test_lookup(self, granularity, expected):
        assert granularity_to_seconds(granularity) == expected


class TestPipSize:
    def test_major_returns_0_0001(self):
        assert pip_size_for_pair("EUR_USD") == 0.0001

    def test_jpy_returns_0_01(self):
        assert pip_size_for_pair("USD_JPY") == 0.01

    def test_jpy_prefix_returns_0_01(self):
        assert pip_size_for_pair("EUR_JPY") == 0.01


# ─────────────────────────────────────────────────────────────────────
# _signal_tick
# ─────────────────────────────────────────────────────────────────────


def _make_run(user_id: int = 42) -> SimpleNamespace:
    from agentfx.api.models import RunStatus

    return SimpleNamespace(
        id="run_test_signal",
        pair="EUR_USD",
        user_id=user_id,
        status=RunStatus.RUNNING,
        stop_reason=None,
        completed_at=None,
        snapshot_balance=10_000.0,
        current_balance=10_000.0,
        pnl=0.0,
        kill_requested_at=None,
        last_transaction_id=None,
        parameters={},
        risk_config={
            "max_position_size_units": 10_000,
            "loss_cap_pct": 2.0,
            "kill_switch_dd_pct": 5.0,
        },
    )


def _make_strategy(
    signals: list[int],
    entry_long_ind: str = "sma",
    *,
    stop_pips: int = 20,
    target_pips: int = 50,
    max_hold_bars: int = 600,
    min_hold_bars: int = 0,
    opposite_signal: bool = True,
    risk_pct: float = 0.005,
    eval_mode: str = "close",
) -> SimpleNamespace:
    """A stand-in for `CompiledDSLStrategy`.

    - `generate_signals` and `raw_entry_signals` both return the
      pre-baked series (the runner uses `raw_entry_signals` after the
      v0.6.1 refactor; the older method is kept for compatibility with
      tests that pre-date the rewrite and for backtest callers).
    - `spec.entry.long.lhs.ind` shape matches `_signal_reason`.
    - `spec.exit` mirrors the DSL exit block so the runner can consult
      max_hold_bars, opposite_signal, and DSL-native SL/TP fallbacks.
    """
    series = pd.Series(signals, dtype=int)

    def _generate(_df):
        # Wilson UAT 2026-08-02 Fix D: return with the DataFrame's
        # DatetimeIndex so the runner's per-bar watermark logic can
        # read `.index[-1]`. Production `raw_entry_signals` always
        # returns a DatetimeIndex-indexed Series.
        if hasattr(_df, "index") and len(_df.index) == len(series):
            return pd.Series(signals, index=_df.index, dtype=int)
        return series

    lhs = SimpleNamespace(ind=entry_long_ind, args=[20])
    rhs = SimpleNamespace(ind="sma", args=[50])
    long_cond = SimpleNamespace(lhs=lhs, cmp=">", rhs=rhs)
    entry = SimpleNamespace(long=long_cond, short=None)
    exit_rules = SimpleNamespace(
        stop_pips=stop_pips,
        target_pips=target_pips,
        max_hold_bars=max_hold_bars,
        min_hold_bars=min_hold_bars,
        opposite_signal=opposite_signal,
        eval_mode=eval_mode,
    )
    size_rules = SimpleNamespace(risk_pct=risk_pct)
    spec = SimpleNamespace(entry=entry, exit=exit_rules, size=size_rules)
    return SimpleNamespace(
        generate_signals=_generate,
        raw_entry_signals=_generate,
        spec=spec,
    )


def _set_open_trade(db: MagicMock, trade: object | None) -> None:
    """Wire the DB mock so `db.query(Trade).filter(...).order_by(...).first()`
    returns `trade` (or None to signal no open trade). The runner's
    max_hold + broker-reconcile paths run this chain on every tick,
    so tests must set it explicitly. Called automatically by
    `_make_db()` — use directly only to override the None default.
    """
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = trade


def _make_db() -> MagicMock:
    """MagicMock() + default `_set_open_trade(None)` so the runner's
    time-based-exit query doesn't fetch a Mock instead of a Trade row.
    """
    db = MagicMock()
    _set_open_trade(db, None)
    return db


def _mk_candles_df(bars: int, latest_ts: datetime) -> pd.DataFrame:
    """Return `bars` M1 candles ending at `latest_ts`."""
    index = pd.DatetimeIndex(
        [latest_ts - timedelta(minutes=(bars - 1 - i)) for i in range(bars)], tz="UTC"
    )
    return pd.DataFrame(
        {
            "open": [1.10 + 0.0001 * i for i in range(bars)],
            "high": [1.1005 + 0.0001 * i for i in range(bars)],
            "low": [1.0995 + 0.0001 * i for i in range(bars)],
            "close": [1.10 + 0.0001 * i for i in range(bars)],
            "volume": [100.0] * bars,
        },
        index=index,
    )


class TestSignalTick:
    """The signal tick is the whole point of US-024 — placement, close,
    and skip paths get direct coverage here so `_execute_loop` only
    needs to wire them together."""

    def test_bar_watermark_backfill_catches_missed_cross_event(self):
        """Wilson UAT 2026-08-02 Fix D regression.

        Setup mirrors the exact bug from the 2026-07-29 audit: bar T
        fires a LONG cross event, but its `complete=True` marker lands
        in the DB AFTER the tick corresponding to T fires. The next
        tick, without Fix D, would read `raw_entries.iloc[-1]` which
        by then is bar T+1's value (say 0 or opposite), silently
        skipping the T event.

        Fix D: the runner walks EVERY bar since the last-evaluated
        watermark and acts on the earliest nonzero raw_entry. Cross
        events that lag one tick get caught on the next tick instead
        of being permanently lost.

        Scenario: run has `last_evaluated_bar_ts = 12:00`. Fresh tick
        fires with a candle df ending at 12:03. `raw_entries` at bars
        12:01, 12:02, 12:03 = [1, 0, 0] — LONG cross fired at 12:01
        (the bar that got ingested late). Fix D should enter LONG.
        Without Fix D, `iloc[-1] = 0` would silently no-op.
        """
        base = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        # Signal series: bar 12:01 fires +1 (LONG), 12:02 and 12:03
        # are 0. Under iloc[-1] the runner would see 0 → skip.
        strategy = _make_strategy(signals=[1, 0, 0])
        # Candles [12:01, 12:02, 12:03] — first bar is what we want
        # the watermark walk to catch.
        candles_df = _mk_candles_df(3, base + timedelta(minutes=3))
        # candles_df's index is [12:01, 12:02, 12:03] since
        # _mk_candles_df ends at `latest_ts` and steps back N-1 mins.
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_broker_watermark",
            "fill_price": 1.1005,
            "units": 25_000,
        }
        db = _make_db()
        run = _make_run()
        # Watermark set to 12:00 — BEFORE the first candle in df.
        # Fix D should treat all three bars as "new" and act on the
        # first nonzero one (12:01 LONG).
        run.parameters["last_evaluated_bar_ts"] = base.isoformat()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=base + timedelta(minutes=3, seconds=5),
        )

        # LONG order placed despite iloc[-1] being 0.
        client.place_market_order.assert_called_once()
        args, kwargs = client.place_market_order.call_args
        assert args[1] > 0, f"expected LONG (positive units), got {args[1]}"

        # Watermark advanced to the LATEST bar (12:03), not just 12:01.
        # So the next tick won't re-fire on 12:01.
        assert (
            run.parameters["last_evaluated_bar_ts"]
            == (base + timedelta(minutes=3)).isoformat()
        )

    def test_watermark_first_tick_uses_only_latest_bar(self):
        """When the run is fresh (no watermark yet), Fix D takes only
        the latest bar's raw_entry — not the whole history. Prevents
        the runner from "backfilling" a trade against a cross that
        fired 20 bars ago (before we were watching)."""
        base = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        # Series [1, 0, 0, 0, 0] — cross fired 4 bars ago. Latest bar
        # is 0. Without watermark, Fix D should NOT catch the stale
        # cross → no order.
        strategy = _make_strategy(signals=[1, 0, 0, 0, 0])
        candles_df = _mk_candles_df(5, base + timedelta(minutes=5))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        db = _make_db()
        run = _make_run()
        # No watermark on run.parameters — first tick.

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=base + timedelta(minutes=5, seconds=5),
        )

        client.place_market_order.assert_not_called()
        # But watermark IS set so subsequent ticks scan from here forward.
        assert (
            run.parameters["last_evaluated_bar_ts"]
            == (base + timedelta(minutes=5)).isoformat()
        )

    def test_long_signal_from_flat_places_order_and_persists_trade(self):
        # Signal series ends with +1 → long entry from flat.
        strategy = _make_strategy(signals=[0, 0, 1])
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        # v0.6.1 dynamic sizing (Wilson UAT 2026-07-15): balance $10k,
        # risk_pct 0.005, stop 20 pips, EUR/USD pip $0.0001 →
        # desired_units = 10000 * 0.005 / (20 * 0.0001) = 25000
        client.place_market_order.return_value = {
            "trade_id": "trade_broker_123",
            "fill_price": 1.1005,
            "units": 25_000,
        }
        db = _make_db()
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        # Broker order carries only a wide fail-safe SL and NO
        # broker-side TP. Strategy's own SL/TP is enforced walk-side on
        # bar close. AFX-104: fail-safe = max(100, 3 × 20-pip DSL stop).
        client.place_market_order.assert_called_once_with(
            "EUR_USD",
            25_000,
            stop_loss_pips=100,
            take_profit_pips=None,
        )
        # A Trade row got added.
        added = [c.args[0] for c in db.add.call_args_list]
        trade_rows = [r for r in added if type(r).__name__ == "Trade"]
        assert len(trade_rows) == 1
        trade = trade_rows[0]
        assert trade.side == "buy"
        assert trade.quantity == 25_000
        assert trade.entry_price == 1.1005
        assert trade.origin == "live"
        # v0.6.1 UAT enrichment (2026-07-13): signal_reason now includes
        # indicator args + trigger-bar timestamp so Wilson can verify
        # what the runner saw on the chart. Mock is duck-typed so
        # value evaluation is skipped, but labels + timestamp render.
        assert trade.signal_reason.startswith("sma[20] > sma[50]")
        assert " @ " in trade.signal_reason
        # A USER_ORDER_PLACED decision log too.
        decisions = [r for r in added if type(r).__name__ == "DecisionLog"]
        assert any(d.action == "USER_ORDER_PLACED" for d in decisions)

    @pytest.mark.parametrize(
        ("parameters", "units"),
        [({}, 267_857), ({"leverage": 50}, 267_857), ({"leverage": 20}, 178_571)],
    )
    def test_entry_uses_snapshotted_leverage(self, parameters, units):
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        candles = _mk_candles_df(3, now)
        candles.loc[:, "close"] = 1.12
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {"balance": 10_000, "currency": "USD"}
        client.place_market_order.return_value = {
            "trade_id": "broker_leverage",
            "fill_price": 1.12,
            "units": units,
        }
        run = _make_run()
        run.parameters = parameters

        _signal_tick(
            db=_make_db(),
            run=run,
            client=client,
            strategy=_make_strategy(signals=[0, 0, 1], risk_pct=0.02, stop_pips=5),
            candle_fetch_fn=MagicMock(return_value=candles),
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        client.place_market_order.assert_called_once_with(
            "EUR_USD", units, stop_loss_pips=100, take_profit_pips=None
        )

    def test_no_entry_event_from_flat_is_silent_noop(self):
        # Under the v0.6.1 raw-entry-signal model, `raw_entries.iloc[-1] == 0`
        # means "no fresh cross at the latest bar." With OANDA flat and
        # no entry event, the runner does nothing (silent, no decision
        # log). This replaces the old USER_ENTRY_MISSED path — the raw-
        # entry model has no projected held state to "miss."
        strategy = _make_strategy(signals=[0, 0, 0])
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        db = _make_db()
        _set_open_trade(db, None)
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        client.place_market_order.assert_not_called()
        client.close_all_positions.assert_not_called()
        added = [c.args[0] for c in db.add.call_args_list]
        assert not any(type(r).__name__ == "Trade" for r in added)
        assert not any(type(r).__name__ == "DecisionLog" for r in added)

    def test_hold_signal_matches_position_is_noop(self):
        # Fresh long-entry event AND we're already long on OANDA → hold
        # silently (same-direction). Would happen if a prior cross opened
        # us and another same-direction cross fires before an exit.
        strategy = _make_strategy(signals=[0, 0, 1])
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        db = _make_db()
        # No open Trade row → max_hold check is a no-op.
        _set_open_trade(db, None)
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        client.place_market_order.assert_not_called()
        client.close_all_positions.assert_not_called()
        added = [c.args[0] for c in db.add.call_args_list]
        assert not any(type(r).__name__ == "Trade" for r in added)
        assert not any(type(r).__name__ == "DecisionLog" for r in added)

    def test_max_hold_forces_close_of_open_trade(self):
        # OANDA has no concept of a bar-count-based exit — the runner
        # enforces `spec.exit.max_hold_bars` itself. When the count of
        # candles since entry (bars_held) reaches max_hold_bars,
        # force-close.
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        entry_ts = now - timedelta(seconds=400)
        strategy = _make_strategy(signals=[0, 0, 0], max_hold_bars=5)
        candles_df = _mk_candles_df(3, now)
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        client.close_all_positions.return_value = {
            "long_realized_pnl": 3.30,
            "short_realized_pnl": 0.0,
        }
        open_trade = SimpleNamespace(
            id="tr_open",
            run_id="run_test",
            entry_price=1.10,
            quantity=10_000,
            entry_timestamp=entry_ts,
            exit_timestamp=None,
            pnl=None,
            pnl_pct=None,
            exit_price=None,
        )
        db = _make_db()
        _set_open_trade(db, open_trade)
        # bars_held = 6 (>= max_hold=5) — DB says 6 completed candles
        # have landed since entry. Wilson UAT 2026-07-17: replaced the
        # earlier wall-clock check with a DB row count so weekend gaps
        # (Fri entry → Sat force-close in wall-clock) don't fire.
        db.query.return_value.filter.return_value.count.return_value = 6
        # _close_position_and_persist re-queries open trades — reuse
        # the same row via .all().
        db.query.return_value.filter.return_value.all.return_value = [open_trade]
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        client.close_all_positions.assert_called_once_with("EUR_USD")
        added = [c.args[0] for c in db.add.call_args_list]
        decisions = [r for r in added if type(r).__name__ == "DecisionLog"]
        closed = [d for d in decisions if d.action == "USER_POSITION_CLOSED"]
        assert closed
        # v0.7.0: walk() emits "walk-driven exit at bar TS: max_hold" —
        # the reason substring still identifies the max-hold cause; the
        # test's intent (max_hold triggered the close) is preserved.
        assert "max_hold" in closed[0].reasoning_text

    def test_runner_close_stamps_broker_close_transaction_id(self):
        """Wilson UAT 2026-07-26: `_close_position_and_persist` must
        stamp the OANDA fill txn id onto the Trade row so the
        reconciler's idempotency guard recognises this close as
        already-authoritatively-reconciled and doesn't overwrite
        the runner's pnl with what would be the same value from a
        subsequent /transactions/sinceid poll.
        """
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        entry_ts = now - timedelta(seconds=400)
        strategy = _make_strategy(signals=[0, 0, 0], max_hold_bars=5)
        candles_df = _mk_candles_df(3, now)
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        client.close_all_positions.return_value = {
            "long_realized_pnl": 3.30,
            "short_realized_pnl": 0.0,
            "long_fill_transaction_id": "12345",
            "short_fill_transaction_id": None,
        }
        open_trade = SimpleNamespace(
            id="tr_open",
            run_id="run_test",
            entry_price=1.10,
            quantity=10_000,
            entry_timestamp=entry_ts,
            exit_timestamp=None,
            pnl=None,
            pnl_pct=None,
            exit_price=None,
            broker_close_transaction_id=None,
        )
        db = _make_db()
        _set_open_trade(db, open_trade)
        db.query.return_value.filter.return_value.count.return_value = 6
        db.query.return_value.filter.return_value.all.return_value = [open_trade]
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        assert open_trade.broker_close_transaction_id == "12345"

    def test_max_hold_does_not_fire_across_weekend_gap(self):
        """Wilson UAT 2026-07-17 audit: the old wall-clock max_hold
        check would force-close a Friday-evening entry at Saturday
        11:15 UTC (13.25h wall-clock elapsed) even though no trading
        bars had ticked. Backtest counts bars in the OHLCV series so
        the counter freezes during weekend gaps. The bar-count version
        matches: if only 3 bars have landed in the DB since entry,
        max_hold=795 is far from tripped."""
        now = datetime(2026, 7, 12, 11, 15, tzinfo=UTC)  # Saturday
        entry_ts = datetime(2026, 7, 11, 22, 0, tzinfo=UTC)  # Fri evening
        strategy = _make_strategy(signals=[0, 0, 0], max_hold_bars=795)
        candles_df = _mk_candles_df(3, now)
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        open_trade = SimpleNamespace(
            id="tr_weekend",
            run_id="run_test",
            entry_price=1.10,
            quantity=10_000,
            entry_timestamp=entry_ts,
            exit_timestamp=None,
            pnl=None,
            pnl_pct=None,
            exit_price=None,
        )
        db = _make_db()
        _set_open_trade(db, open_trade)
        # Only 3 M1 bars closed after Fri 22:00 (weekend market close).
        # Wall-clock would have said ~48,300s elapsed (~13.4h × granularity)
        # — old logic would have force-closed. Bar count = 3 → hold.
        db.query.return_value.filter.return_value.count.return_value = 3
        db.query.return_value.filter.return_value.all.return_value = [open_trade]
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        # Must NOT force-close — no bars ticked over the weekend.
        client.close_all_positions.assert_not_called()

    def test_opposite_signal_false_holds_through_opposite_cross(self):
        # DSL with `opposite_signal: false` (Wilson's genome 019_028
        # config) — an opposite cross while holding is ignored, position
        # keeps riding until stop/target/max_hold fires. Verifies the
        # runner mirrors backtest's opposite_signal behavior.
        strategy = _make_strategy(signals=[0, 0, -1], opposite_signal=False)
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        db = _make_db()
        _set_open_trade(db, None)
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        # Opposite cross ignored — no order, no close.
        client.place_market_order.assert_not_called()
        client.close_all_positions.assert_not_called()
        added = [c.args[0] for c in db.add.call_args_list]
        assert not any(type(r).__name__ == "DecisionLog" for r in added)

    def test_stale_candles_skip_signal_and_log(self):
        # Latest bar 5 minutes old (300s) — beyond the current threshold
        # granularity + INGEST_LAG_TOLERANCE = 60 + 150 = 210s. This is
        # the "ingester actually stopped" case we want the guard to
        # catch; normal 3-minute lag is now under the threshold.
        strategy = _make_strategy(signals=[0, 0, 1])
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        stale_df = _mk_candles_df(3, now - timedelta(minutes=5))
        fetch = MagicMock(return_value=stale_df)

        client = MagicMock()
        db = _make_db()
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        # No broker traffic — signal skipped entirely.
        client.get_position.assert_not_called()
        client.place_market_order.assert_not_called()
        # Skip decision written on FIRST stale tick.
        added = [c.args[0] for c in db.add.call_args_list]
        decisions = [r for r in added if type(r).__name__ == "DecisionLog"]
        assert any(d.action == "USER_SIGNAL_SKIPPED_STALE" for d in decisions)
        # `stale_active` flag now set on run.parameters so subsequent
        # stale ticks stay silent.
        assert run.parameters.get("stale_active") is True

    def test_stale_transitions_dont_spam_decision_log(self):
        """Wilson UAT 2026-07-19: over a 60h weekend the decision log
        accumulated ~3600 identical STALE entries (one per M1 tick),
        burying every meaningful event. Now log only on state
        transitions — enter-stale once, exit-stale once."""
        strategy = _make_strategy(signals=[0, 0, 0])
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        stale_df = _mk_candles_df(3, now - timedelta(minutes=5))
        # Fresh tick fires 10 min later — fresh_df's latest bar must be
        # recent relative to THAT clock, not `now`.
        fresh_now = now + timedelta(minutes=10)
        fresh_df = _mk_candles_df(3, fresh_now - timedelta(seconds=30))
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        db = _make_db()
        run = _make_run()

        # Three consecutive stale ticks — only the first should log.
        for i in range(3):
            _signal_tick(
                db=db,
                run=run,
                client=client,
                strategy=strategy,
                candle_fetch_fn=MagicMock(return_value=stale_df),
                instrument="EUR_USD",
                granularity_seconds=60,
                now_utc=now + timedelta(minutes=i),
            )
        added = [c.args[0] for c in db.add.call_args_list]
        stale_logs = [
            r
            for r in added
            if type(r).__name__ == "DecisionLog"
            and r.action == "USER_SIGNAL_SKIPPED_STALE"
        ]
        assert len(stale_logs) == 1, (
            f"expected exactly 1 STALE log across 3 stale ticks, got {len(stale_logs)}"
        )
        assert run.parameters.get("stale_active") is True

        # Fresh candle arrives → RESUMED log fires, flag clears.
        db2 = _make_db()  # fresh db to isolate the resume log
        _signal_tick(
            db=db2,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=MagicMock(return_value=fresh_df),
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=fresh_now,
        )
        resumed = [
            c.args[0]
            for c in db2.add.call_args_list
            if type(c.args[0]).__name__ == "DecisionLog"
            and c.args[0].action == "USER_SIGNAL_RESUMED"
        ]
        assert len(resumed) == 1
        assert run.parameters.get("stale_active") is False

    def test_normal_ingest_lag_does_not_trip_stale_guard(self):
        # Real UAT pattern (Wilson 2026-07-14): the ingester UPDATEs
        # bar T to `complete=true` only on the poll AFTER bar close.
        # With an ~80s poll cadence, the newest `complete=true` bar at
        # wall-clock T is typically `T - 2*g` and can be `T - 3*g` in
        # the tail. This test locks in that a 180s-old bar (worst-case
        # tail of normal operation) does NOT trip the current g + 150s
        # = 210s threshold. The old 2*g = 120s threshold trip-flapped
        # on this pattern; g + 90s = 150s tripped on the tail.
        strategy = _make_strategy(signals=[0, 0, 0])
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        # _mk_candles_df places `latest_ts` on df.index[-1].
        fresh_df = _mk_candles_df(3, now - timedelta(seconds=180))
        fetch = MagicMock(return_value=fresh_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        db = _make_db()
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        # Stale guard MUST NOT fire — 100s < 150s threshold.
        added = [c.args[0] for c in db.add.call_args_list]
        decisions = [r for r in added if type(r).__name__ == "DecisionLog"]
        assert not any(d.action == "USER_SIGNAL_SKIPPED_STALE" for d in decisions)

    def test_empty_candles_skip(self):
        # Ingestion gap: fetch returns 0 rows.
        strategy = _make_strategy(signals=[1])
        empty_df = pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"]
        ).astype(float)
        fetch = MagicMock(return_value=empty_df)

        client = MagicMock()
        db = _make_db()
        run = _make_run()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        client.get_position.assert_not_called()
        added = [c.args[0] for c in db.add.call_args_list]
        decisions = [r for r in added if type(r).__name__ == "DecisionLog"]
        assert any(d.action == "USER_SIGNAL_SKIPPED_STALE" for d in decisions)

    def test_atomic_flip_closes_and_opens_same_tick(self):
        """Wilson UAT 2026-07-17 audit: backtest's `_apply_exits`
        atomically flips in one bar (close + open opposite in the same
        `raw_pos` step). The earlier paper runner did a two-step
        "close now, reopen next tick" which silently dropped the reopen
        for crossover-style entry rules (`crosses_above` /
        `crosses_below` fire on ONE bar only). Threshold-style
        entries (`obv < 0`) stayed true across bars so those reopened
        on tick T+1; crossover entries didn't.

        Now: existing LONG +10k, short signal fires with
        opposite_signal=True → close AND place SHORT order in the
        same _signal_tick call.
        """
        strategy = _make_strategy(signals=[0, 0, -1])
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        client.close_all_positions.return_value = {
            "long_realized_pnl": 5.0,
            "short_realized_pnl": 0.0,
        }
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_after_flip",
            "fill_price": 1.1020,
            "units": -25_000,
        }
        db = _make_db()
        _set_open_trade(db, None)
        db.query.return_value.filter.return_value.all.return_value = []

        run = _make_run()
        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        client.close_all_positions.assert_called_once_with("EUR_USD")
        # Atomic flip: the SHORT order MUST be placed in the same tick.
        # `signed_units < 0` since we're flipping into a short.
        client.place_market_order.assert_called_once()
        signed_units = client.place_market_order.call_args.args[1]
        assert signed_units < 0

    def test_min_hold_bars_blocks_opposite_flip_within_window(self):
        """Regression, Wilson UAT 2026-07-17: paper runner didn't
        enforce `min_hold_bars` at all. Backtest's `_apply_exits` gates
        every exit path (stop / target / max_hold / opposite_flip) on
        `bars_held < min_hold_bars`. Genome
        genome_gen_evorun_20260712_30f6bc87_017_019 was tested with
        min_hold=60; paper ran it without the gate and hit 13
        consecutive losses in 22h (backtest max was 11 over 510
        trades) — most trades closed in 7-25 min on the first noisy
        MACD flip signal.

        SHORT open at 12:00, tick at 12:30 (30 min held) with an
        opposite (LONG) entry event → runner must HOLD (no
        close_all_positions), matching backtest.
        """
        strategy = _make_strategy(
            signals=[0, 0, 1],  # LONG entry event vs open SHORT = opposite
            min_hold_bars=60,
            opposite_signal=True,
        )
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 30, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {
            "long_units": 0,
            "short_units": -10_000,
            "unrealized_pnl": 5.0,
        }
        db = _make_db()
        # Trade opened 30 min ago at 12:00 — still inside min_hold=60m.
        trade = SimpleNamespace(
            id="trade_within_min_hold",
            entry_timestamp=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
            entry_price=1.1000,
            exit_timestamp=None,
            exit_price=None,
            pnl=None,
            exit_reason=None,
        )
        _set_open_trade(db, trade)
        db.query.return_value.filter.return_value.all.return_value = [trade]
        # 30 bars in DB since entry — inside min_hold=60.
        db.query.return_value.filter.return_value.count.return_value = 30

        run = _make_run()
        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 30, tzinfo=UTC),
        )

        client.close_all_positions.assert_not_called()
        client.place_market_order.assert_not_called()

    def test_min_hold_bars_allows_flip_after_window(self):
        """Mirror of the block-test: same setup but at 90 bars held
        (past min_hold=60) — flip MUST fire."""
        strategy = _make_strategy(
            signals=[0, 0, 1],
            min_hold_bars=60,
            opposite_signal=True,
        )
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 13, 30, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {
            "long_units": 0,
            "short_units": -10_000,
            "unrealized_pnl": 5.0,
        }
        client.close_all_positions.return_value = {
            "long_realized_pnl": 0.0,
            "short_realized_pnl": 5.0,
        }
        db = _make_db()
        trade = SimpleNamespace(
            id="trade_past_min_hold",
            entry_timestamp=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
            entry_price=1.1000,
            quantity=10_000,
            exit_timestamp=None,
            exit_price=None,
            pnl=None,
            exit_reason=None,
            financing=None,
            commission=None,
        )
        _set_open_trade(db, trade)
        db.query.return_value.filter.return_value.all.return_value = [trade]
        # 90 bars in DB since entry — past min_hold=60.
        db.query.return_value.filter.return_value.count.return_value = 90

        run = _make_run()
        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 13, 30, tzinfo=UTC),
        )

        client.close_all_positions.assert_called_once_with("EUR_USD")

    def test_broker_failsafe_sl_replaces_dsl_sl_tp(self):
        # Wilson 2026-08-15: legacy `risk_config.stop_loss_pips` /
        # `take_profit_pips` are no longer forwarded to the broker.
        # Broker always gets a WIDE fail-safe SL and NO broker-side TP.
        # The DSL's own SL/TP is enforced walk-side on bar close.
        #
        # Sizing (unchanged): balance $10k × 0.005 / (20pip × $0.0001)
        # = 25,000 units. AFX-104 fail-safe SL: max(100, 3 × 20) = 100
        # pips, independent of the legacy `kill_switch_dd_pct`.
        strategy = _make_strategy(signals=[0, 0, 1])
        candles_df = _mk_candles_df(3, datetime(2026, 7, 10, 12, 0, tzinfo=UTC))
        fetch = MagicMock(return_value=candles_df)

        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_sl_tp",
            "fill_price": 1.1010,
            "units": 25_000,
        }
        db = _make_db()
        run = _make_run()
        run.risk_config = {
            "loss_cap_pct": 2.0,
            "kill_switch_dd_pct": 5.0,
            "stop_loss_pips": 20.0,  # legacy override — now IGNORED at broker
            "take_profit_pips": 40.0,  # legacy override — now IGNORED at broker
        }

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        )

        client.place_market_order.assert_called_once_with(
            "EUR_USD",
            25_000,
            stop_loss_pips=100,
            take_profit_pips=None,
        )

    def test_zero_min_hold_uses_three_times_stop_when_wider_than_100_pips(self):
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_no_hold",
            "fill_price": 1.1002,
            "units": 1250,
        }
        _signal_tick(
            db=_make_db(),
            run=_make_run(),
            client=client,
            strategy=_make_strategy([0, 0, 1], min_hold_bars=0, stop_pips=400),
            candle_fetch_fn=MagicMock(return_value=_mk_candles_df(3, now)),
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )
        client.place_market_order.assert_called_once_with(
            "EUR_USD", 1250, stop_loss_pips=1200, take_profit_pips=None
        )


class TestMinHoldBrokerStop:
    @pytest.mark.parametrize("gap_open", [False, True], ids=["touch", "gap"])
    def test_worst_loss_matches_backtest_on_same_candles(self, monkeypatch, gap_open):
        from agentfx.api.core.config import settings
        from agentfx.core.dsl.grammar import (
            Comparison,
            EntryConditions,
            ExitRules,
            IndicatorCall,
            SizeRules,
            StrategySpec,
        )
        from agentfx.services import backtest

        monkeypatch.setattr(settings, "PAPER_CATASTROPHIC_STOP_ACCOUNT_PCT", 0.04)
        instrument, entry, balance, units = "USD_JPY", 150.0, 10_000.0, 10_000
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        candles = _mk_candles_df(3, now)
        candles[["open", "high", "low", "close"]] = entry
        # Only the penultimate close produces an entry on the final bar.
        candles.loc[candles.index[-2], ["high", "close"]] = 151.0
        spec = StrategySpec(
            entry=EntryConditions(
                long=Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=150.5)
            ),
            exit=ExitRules(
                stop_pips=20, target_pips=50, min_hold_bars=3, max_hold_bars=8
            ),
            size=SizeRules(risk_pct=0.005),
        )
        strategy = backtest.make_strategy("dsl", spec=spec, pip_size=0.01)
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": balance,
            "currency": "USD",
        }
        client.get_pricing.side_effect = [[], [{"bid": 149.99, "ask": 150.01}]]
        client.place_market_order.return_value = {
            "trade_id": "trade_min_hold",
            "fill_price": entry,
            "units": units,
        }
        run = _make_run()
        run.pair = instrument
        run.parameters = {"leverage": 1}
        _signal_tick(
            db=_make_db(),
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=MagicMock(return_value=candles),
            instrument=instrument,
            granularity_seconds=60,
            now_utc=now,
        )
        order = client.place_market_order.call_args
        assert order.args == (instrument, units)
        assert order.kwargs["stop_loss_pips"] == 600
        assert order.kwargs["take_profit_pips"] is None

        # Simulate the already-resting broker order on the next closed candle.
        stop = entry - order.kwargs["stop_loss_pips"] * 0.01
        shock_ts = candles.index[-1] + timedelta(minutes=1)
        opening = stop - 1 if gap_open else entry
        candles.loc[shock_ts] = {
            "open": opening,
            "low": stop - 2,
            "high": entry,
            "close": entry,
            "volume": 1,
        }
        paper_fill = min(stop, opening)
        paper_loss = (entry - paper_fill) * units / entry
        monkeypatch.setattr(backtest, "load_price_df_from_db", lambda **_: candles)
        monkeypatch.setattr(backtest, "_lookup_financing_rates", lambda _: (None, None))
        result = backtest.run_backtest_from_db(
            instrument=instrument,
            strategy_name="dsl",
            strategy_params={"spec": spec},
            spread_pips=0.0,
            leverage=1,
            capture_signals=True,
        )
        (trade,) = result["trades"]
        assert trade["exit_timestamp"] == shock_ts.isoformat()
        assert trade["exit_price"] == pytest.approx(paper_fill)
        assert trade["gross_pnl_dollars"] == pytest.approx(-paper_loss)
        assert trade["position_size"] == units

    @pytest.mark.parametrize(
        (
            "instrument",
            "risk_pct",
            "cap",
            "leverage",
            "expected_units",
            "expected_pips",
        ),
        [
            ("EUR_USD", 0.005, 12_000, 30, 12_000, 417),
            ("USD_JPY", 0.005, None, 1, 10_000, 750),
            ("EUR_USD", 0.02, None, 30, 100_000, 60),
        ],
        ids=["safety-cap", "jpy-leverage-cap", "three-times-stop-floor"],
    )
    def test_stop_is_based_on_unchanged_capped_units(
        self, instrument, risk_pct, cap, leverage, expected_units, expected_pips
    ):
        balance = 10_000.0
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        candles = _mk_candles_df(3, now)
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": balance,
            "currency": "USD",
        }
        pip_value_account = 0.0001
        if instrument == "USD_JPY":
            candles[["open", "high", "low", "close"]] *= 150 / 1.1002
            # Only the inverse of JPY -> USD is quoted.
            client.get_pricing.side_effect = [
                [],
                [{"bid": 149.99, "ask": 150.01}],
            ]
            pip_value_account = 0.01 / 150
        client.place_market_order.return_value = {
            "trade_id": "trade_min_hold",
            "fill_price": candles["close"].iloc[-1],
            "units": expected_units,
        }
        run = _make_run()
        run.pair = instrument
        run.parameters = {"leverage": leverage}
        if cap is not None:
            run.risk_config["max_position_size_units"] = cap
        db = _make_db()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=_make_strategy([0, 0, 1], min_hold_bars=3, risk_pct=risk_pct),
            candle_fetch_fn=MagicMock(return_value=candles),
            instrument=instrument,
            granularity_seconds=60,
            now_utc=now,
        )

        client.place_market_order.assert_called_once_with(
            instrument,
            expected_units,
            stop_loss_pips=expected_pips,
            take_profit_pips=None,
        )
        client.set_trade_exit_orders.assert_not_called()
        loss_per_pip = expected_units * pip_value_account
        if expected_pips == 60:
            assert 0.05 * balance / loss_per_pip < 3 * 20
            assert expected_pips == 3 * 20
        else:
            assert expected_pips * loss_per_pip == pytest.approx(
                0.05 * balance, abs=loss_per_pip / 2
            )
        (entry,) = [
            call.args[0]
            for call in db.add.call_args_list
            if getattr(call.args[0], "action", None) == "USER_ORDER_PLACED"
        ]
        assert entry.outputs_json["catastrophic_sl_pips"] == expected_pips
        assert entry.outputs_json["catastrophic_sl_account_pct"] == 0.05
        assert entry.outputs_json["catastrophic_sl_capped"] is False

    @pytest.mark.parametrize(
        ("direction", "price", "expected_pips", "capped"),
        [
            (1, 0.65, 3250, True),
            (-1, 0.65, 3250, True),
            (1, 0.20, 1200, False),
            (1, 0.10, 500, False),
        ],
        ids=["long", "short", "floor-exceeds-cap", "legacy-stop-would-be-invalid"],
    )
    def test_distance_cap_and_fallback(self, direction, price, expected_pips, capped):
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        candles = _mk_candles_df(3, now)
        candles["open"] = candles["close"] = price
        candles["low"], candles["high"] = price - 0.0002, price + 0.0002
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_min_hold",
            "fill_price": price,
            "units": direction * 625,
        }
        run = _make_run()
        run.pair = "AUD_USD"
        db = _make_db()

        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=_make_strategy(
                [0, 0, direction], min_hold_bars=3, stop_pips=400, risk_pct=0.0025
            ),
            candle_fetch_fn=MagicMock(return_value=candles),
            instrument="AUD_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        client.place_market_order.assert_called_once_with(
            "AUD_USD",
            direction * 625,
            stop_loss_pips=expected_pips,
            take_profit_pips=None,
        )
        assert price - direction * expected_pips * 0.0001 > 0
        (entry,) = [
            call.args[0]
            for call in db.add.call_args_list
            if getattr(call.args[0], "action", None) == "USER_ORDER_PLACED"
        ]
        assert entry.outputs_json["catastrophic_sl_capped"] is capped
        if capped:
            assert entry.outputs_json["catastrophic_sl_effective_account_pct"] == (
                pytest.approx(0.0203125)
            )
            assert "capped at half the entry price" in entry.reasoning_text
        else:
            assert entry.outputs_json["catastrophic_sl_pips"] is None

    def test_missing_broker_balance_keeps_legacy_stop_and_sizing(self):
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        client = MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {"currency": "USD"}
        client.place_market_order.return_value = {
            "trade_id": "trade_min_hold",
            "fill_price": 1.1002,
            "units": 25_000,
        }
        db = _make_db()
        _signal_tick(
            db=db,
            run=_make_run(),
            client=client,
            strategy=_make_strategy([0, 0, 1], min_hold_bars=3),
            candle_fetch_fn=MagicMock(return_value=_mk_candles_df(3, now)),
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        client.place_market_order.assert_called_once_with(
            "EUR_USD", 25_000, stop_loss_pips=100, take_profit_pips=None
        )


class TestWickBrokerExitOrders:
    """AFX-106: wick-mode genomes rest the DSL's exact SL / TP at OANDA
    once min_hold_bars has elapsed, so paper fills on a touch the way
    the backtest assumes. Close-mode genomes keep the wide fail-safe."""

    NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    def _tick(
        self,
        *,
        entry_price: float = 1.10,
        entry_timestamp: datetime | None = None,
        bars_since_entry: int = 2,
        min_hold_bars: int = 3,
        eval_mode: str = "wick",
        run_parameters: dict | None = None,
        signals: list[int] | None = None,
        broker_units: int = 10_000,
        bid: float | None = 1.1002,
        client: MagicMock | None = None,
    ):
        strategy = _make_strategy(
            signals=signals or [0, 0, 0],
            stop_pips=20,
            target_pips=50,
            min_hold_bars=min_hold_bars,
            eval_mode=eval_mode,
        )
        # Closes 1.1000 / 1.1001 / 1.1002; lows never below 1.0995.
        fetch = MagicMock(return_value=_mk_candles_df(3, self.NOW))
        client = client or MagicMock()
        client.get_position.return_value = {
            "long_units": broker_units,
            "short_units": 0,
        }
        client.get_pricing.return_value = (
            [{"bid": bid, "ask": bid + 0.0001}] if bid is not None else []
        )
        client.close_all_positions.return_value = {
            "long_realized_pnl": -5.0,
            "short_realized_pnl": 0.0,
            "long_fill_price": bid,
            "long_fill_time": "2026-07-10T12:00:01.500000000Z",
        }
        client.set_trade_exit_orders.return_value = {
            "stop_loss_order_id": "201",
            "take_profit_order_id": "202",
            "filled": False,
        }
        trade = SimpleNamespace(
            id="tr_open",
            run_id="run_test_signal",
            side="buy",
            entry_price=entry_price,
            quantity=10_000,
            entry_timestamp=entry_timestamp or (self.NOW - timedelta(minutes=2)),
            exit_timestamp=None,
            exit_price=None,
            exit_reason=None,
            pnl=None,
            pnl_pct=None,
            broker_trade_id="T1",
            broker_close_transaction_id=None,
        )
        db = _make_db()
        _set_open_trade(db, trade)
        db.query.return_value.filter.return_value.count.return_value = bars_since_entry
        db.query.return_value.filter.return_value.all.return_value = [trade]
        run = _make_run()
        run.parameters = dict(run_parameters or {})
        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=self.NOW,
        )
        decisions = [
            c.args[0].action
            for c in db.add.call_args_list
            if type(c.args[0]).__name__ == "DecisionLog"
        ]
        return client, run, trade, decisions

    def test_attaches_exact_levels_when_min_hold_ends(self):
        # Trade has held min_hold - 1 candles: the NEXT candle is the
        # first one the backtest checks, so the orders go on now.
        client, run, _trade, decisions = self._tick(bars_since_entry=2)
        client.set_trade_exit_orders.assert_called_once()
        call = client.set_trade_exit_orders.call_args
        assert call.args == ("T1", "EUR_USD")
        assert call.kwargs["stop_loss_price"] == pytest.approx(1.0980)
        assert call.kwargs["take_profit_price"] == pytest.approx(1.1050)
        assert run.parameters["broker_exit_orders_trade_id"] == "T1"
        assert "USER_EXIT_ORDERS_PLACED" in decisions
        client.close_all_positions.assert_not_called()

    def test_not_attached_during_min_hold(self):
        client, run, _trade, _ = self._tick(bars_since_entry=1)
        client.set_trade_exit_orders.assert_not_called()
        assert "broker_exit_orders_trade_id" not in run.parameters
        client.place_market_order.assert_not_called()
        client.close_all_positions.assert_not_called()
        assert _trade.quantity == 10_000

    def test_trade_opened_this_tick_counts_zero_bars(self):
        # Catch-up walk: the walk projects an entry several candles
        # back, but the broker order was placed now. The candle count
        # must come from the real entry (this tick → 0 bars held).
        client, _run, _trade, _ = self._tick(
            entry_timestamp=self.NOW, bars_since_entry=5
        )
        client.set_trade_exit_orders.assert_not_called()

    def test_not_reattached_for_same_trade(self):
        client, _run, _trade, _ = self._tick(
            bars_since_entry=5,
            run_parameters={"broker_exit_orders_trade_id": "T1"},
        )
        client.set_trade_exit_orders.assert_not_called()

    def test_close_mode_never_attaches(self):
        client, _run, _trade, _ = self._tick(bars_since_entry=5, eval_mode="close")
        client.set_trade_exit_orders.assert_not_called()

    def test_bid_already_past_stop_closes_at_market(self):
        # SL 1.0980. Candles never touch it, but the live bid is
        # 1.0975 when the hold ends. Backtest fills at the next bar's
        # open (~here); paper closes at market rather than resting an
        # order on the wrong side of the market.
        client, _run, trade, _ = self._tick(bars_since_entry=2, bid=1.0975)
        client.set_trade_exit_orders.assert_not_called()
        client.close_all_positions.assert_called_once_with("EUR_USD")
        assert trade.exit_reason == "stop"
        assert trade.exit_price == pytest.approx(1.0975)
        assert trade.exit_timestamp > self.NOW
        # Re-entry cutoff recorded at the broker fill time; the
        # reconciler will skip this already-stamped fill.
        assert _run.parameters["last_broker_exit_at"] == (
            "2026-07-10T12:00:01.500000+00:00"
        )

    def test_fresh_entry_uses_live_quote_not_prior_candle(self):
        # Entry filled at 1.1007 with a 20-pip stop (1.0987). The
        # prior candle closed at 1.1002 but the bid is 1.1006: attach,
        # don't close.
        client, _run, _trade, _ = self._tick(
            entry_price=1.1007,
            entry_timestamp=self.NOW,
            min_hold_bars=0,
            bid=1.1006,
        )
        client.close_all_positions.assert_not_called()
        client.set_trade_exit_orders.assert_called_once()

    def test_no_quote_defers_to_next_tick(self):
        client, run, _trade, _ = self._tick(bars_since_entry=2, bid=None)
        client.set_trade_exit_orders.assert_not_called()
        client.close_all_positions.assert_not_called()
        assert "broker_exit_orders_trade_id" not in run.parameters

    def test_rejected_orders_are_logged_and_retried(self):
        from agentfx.adapters.oanda import OandaOrderRejected

        client = MagicMock()
        client.set_trade_exit_orders.side_effect = OandaOrderRejected(
            "TRADE_DOESNT_EXIST", transaction_id="9", order_type="STOP_LOSS"
        )
        _client, run, _trade, decisions = self._tick(bars_since_entry=2, client=client)
        assert "USER_EXIT_ORDERS_REJECTED" in decisions
        assert "broker_exit_orders_trade_id" not in run.parameters


class TestBrokerExitReentryBlock:
    """AFX-106: backtest never re-enters on the candle its stop/target
    fired. Paper blocks entry on the candle the broker fill landed in,
    whichever path recorded the fill first, and only that candle."""

    NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    def _tick(self, *, signals, run_parameters, open_trade=None, client=None):
        strategy = _make_strategy(signals=signals, eval_mode="wick")
        fetch = MagicMock(return_value=_mk_candles_df(3, self.NOW))
        client = client or MagicMock()
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "T2",
            "fill_price": 1.1003,
            "units": 25_000,
        }
        db = _make_db()
        if open_trade is not None:
            _set_open_trade(db, open_trade)
        run = _make_run()
        run.parameters = dict(run_parameters)
        _signal_tick(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=self.NOW,
        )
        return client, run

    def test_runner_detected_fill_blocks_entry_on_fill_candle(self):
        # Broker flat, Trade row still open: the runner reconciles it,
        # taking OANDA's close time (inside the latest candle).
        trade = SimpleNamespace(
            id="tr_open",
            run_id="run_test_signal",
            side="buy",
            entry_price=1.10,
            quantity=10_000,
            entry_timestamp=self.NOW - timedelta(minutes=10),
            exit_timestamp=None,
            exit_price=None,
            exit_reason=None,
            broker_trade_id="T1",
        )
        client = MagicMock()
        client.get_trade.return_value = {
            "state": "CLOSED",
            "close_time": "2026-07-10T12:00:20.000000Z",
            "average_close_price": 1.0980,
        }
        client, run = self._tick(
            signals=[0, 0, 1],
            run_parameters={},
            open_trade=trade,
            client=client,
        )
        client.place_market_order.assert_not_called()
        assert trade.exit_price == pytest.approx(1.0980)
        assert run.parameters["last_broker_exit_at"].startswith("2026-07-10T12:00:20")

    def test_fill_after_latest_candle_blocks_pre_fill_signal(self):
        # The 12:00 candle closed with a long signal while the trade
        # was still open; the stop filled at 12:01:05, after that
        # candle, before this delayed tick. The backtest was holding
        # through 12:00, so that signal must not open a new trade.
        client, _run = self._tick(
            signals=[0, 0, 1],
            run_parameters={"last_broker_exit_at": "2026-07-10T12:01:05+00:00"},
        )
        client.place_market_order.assert_not_called()

    def test_market_exit_cutoff_blocks_next_tick_entry_on_exit_candle(self):
        # Tick 1 closed at market (hold-ending quote past the stop) at
        # 12:00:01 and recorded the cutoff. Tick 2 walks the 12:00
        # exit candle, which carries a long signal: no entry.
        client, _run = self._tick(
            signals=[0, 0, 1],
            run_parameters={
                "last_broker_exit_at": "2026-07-10T12:00:01.500000+00:00",
                "last_evaluated_bar_ts": "2026-07-10T11:59:00+00:00",
            },
        )
        client.place_market_order.assert_not_called()

    def test_reconciler_recorded_fill_blocks_entry_on_fill_candle(self):
        # Health-loop reconciler already closed the Trade row and
        # recorded the fill time; no open trade is left for the tick.
        client, _run = self._tick(
            signals=[0, 0, 1],
            run_parameters={"last_broker_exit_at": "2026-07-10T12:00:20+00:00"},
        )
        client.place_market_order.assert_not_called()

    def test_entry_on_later_candle_in_catch_up_still_fires(self):
        # Fill landed in the 11:58 candle; a catch-up tick walks
        # 11:58..12:00. Entry on 11:58 is blocked, entry on 12:00
        # trades normally.
        client, _run = self._tick(
            signals=[1, 0, 1],
            run_parameters={
                "last_broker_exit_at": "2026-07-10T11:58:30+00:00",
                "last_evaluated_bar_ts": "2026-07-10T11:57:00+00:00",
            },
        )
        client.place_market_order.assert_called_once()


class TestRunnerCloseExitPrice:
    def test_exit_price_is_broker_fill_not_pnl_derived(self):
        """AFX-106: on an AUD account, pnl/units overstated the price
        move ~1.5x. The close fill price is authoritative."""
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        strategy = _make_strategy(signals=[0, 0, 0], max_hold_bars=5)
        fetch = MagicMock(return_value=_mk_candles_df(3, now))
        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        client.close_all_positions.return_value = {
            "long_realized_pnl": -30.0,
            "short_realized_pnl": 0.0,
            "long_fill_price": 1.0980,
        }
        trade = SimpleNamespace(
            id="tr_open",
            run_id="run_test",
            entry_price=1.10,
            quantity=10_000,
            entry_timestamp=now - timedelta(seconds=400),
            exit_timestamp=None,
            pnl=None,
            pnl_pct=None,
            exit_price=None,
        )
        db = _make_db()
        _set_open_trade(db, trade)
        db.query.return_value.filter.return_value.count.return_value = 6
        db.query.return_value.filter.return_value.all.return_value = [trade]

        _signal_tick(
            db=db,
            run=_make_run(),
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_utc=now,
        )

        assert trade.exit_price == pytest.approx(1.0980)


# ─────────────────────────────────────────────────────────────────────
# _execute_loop with strategy enabled
# ─────────────────────────────────────────────────────────────────────


class TestExecuteLoopSignalIntegration:
    """One boundary-crossing tick fires the signal path; the second
    iteration is still on the previous boundary so it doesn't."""

    def test_signal_tick_fires_once_at_boundary(self):
        from agentfx.api.models import RunStatus

        run = SimpleNamespace(
            id="run_test",
            pair="EUR_USD",
            user_id=1,
            snapshot_balance=10_000.0,
            current_balance=10_000.0,
            pnl=0.0,
            kill_requested_at=None,
            last_transaction_id=None,
            risk_config={
                "max_position_size_units": 10_000,
                "loss_cap_pct": 2.0,
                "kill_switch_dd_pct": 5.0,
            },
            parameters={},
            status=RunStatus.RUNNING,
            stop_reason=None,
            completed_at=None,
        )
        client = MagicMock()
        client.get_account_balance.return_value = {"balance": 10_000.0}
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.place_market_order.return_value = {
            "trade_id": "trade_1",
            "fill_price": 1.10,
            "units": 10_000,
        }
        db = _make_db()
        strategy = _make_strategy(signals=[0, 0, 1])

        # Feed a clock that starts BEFORE a boundary and advances past
        # it on the first iteration. `align_to_granularity` will set
        # `next_signal_at` initially to +60s from t=100; the tick fires
        # once we cross it.
        clock = iter(
            [
                100.0,  # initial align_to_granularity call
                180.0,  # first "now" inside the loop (past boundary at 120)
                180.0,  # sleep_seconds calculation
                180.0,  # second iteration "now" (still before next 240 boundary)
                180.0,  # second sleep calculation
            ]
        )

        def now_fn() -> float:
            return next(clock)

        candles_df = _mk_candles_df(3, datetime.now(UTC))
        fetch = MagicMock(return_value=candles_df)

        _execute_loop(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_fn=now_fn,
            sleep_fn=MagicMock(),
            max_iterations=2,
        )

        # Only one broker order placement across the two iterations.
        assert client.place_market_order.call_count == 1

    def test_signal_tick_advances_to_next_boundary_not_two_ahead(self):
        """Regression for the 2-minute-cadence bug (Wilson UAT 2026-07-15).

        The scheduler previously computed `next_signal_at =
        align_to_granularity(now + granularity_seconds, granularity_seconds)`
        which, when a tick fired a few ms past the boundary (typical:
        ~230ms of processing latency), overshot by a full bar. Every
        M1 tick would then fire every OTHER minute, skipping half the
        signals. This test locks in that the scheduler advances by
        exactly one granularity even when the tick's actual firing
        time is slightly past the previous boundary.
        """
        from agentfx.api.models import RunStatus

        run = SimpleNamespace(
            id="run_test",
            pair="EUR_USD",
            user_id=1,
            snapshot_balance=10_000.0,
            current_balance=10_000.0,
            pnl=0.0,
            kill_requested_at=None,
            last_transaction_id=None,
            risk_config={
                "loss_cap_pct": 2.0,
                "kill_switch_dd_pct": 5.0,
            },
            parameters={},
            status=RunStatus.RUNNING,
            stop_reason=None,
            completed_at=None,
        )
        client = MagicMock()
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.place_market_order.return_value = {
            "trade_id": "t",
            "fill_price": 1.10,
            "units": 5_000,
        }
        db = _make_db()
        strategy = _make_strategy(signals=[0, 0, 0])
        candles_df = _mk_candles_df(3, datetime.now(UTC))
        fetch = MagicMock(return_value=candles_df)

        # Clock updated for Wilson UAT 2026-08-02: signal ticks now
        # fire at (boundary + SIGNAL_TICK_OFFSET_SECONDS=10), so with
        # granularity=60 they land at 130, 190, 250, ...
        # Original test intent preserved: fires at TWO consecutive
        # boundaries with slight jitter. Under the old advance-by-two
        # bug, the second tick at 190 would have been skipped.
        # Initial align(110, 60) = 120; +10 offset = 130.
        clock = iter(
            [
                110.0,  # initial align_to_granularity call → 130
                130.230,  # iter 1 "now" (past 130 with 230ms jitter, fires)
                130.230,  # iter 1 sleep calc
                190.0,  # iter 2 "now" (exactly on 190 = 180+10, should fire)
                190.0,  # iter 2 sleep calc
            ]
        )

        def now_fn() -> float:
            return next(clock)

        _execute_loop(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_fn=now_fn,
            sleep_fn=MagicMock(),
            max_iterations=2,
        )

        # Signal tick evaluates on BOTH iterations (nothing placed
        # because signals=[0,0,0] but the tick fires). We verify this
        # via equity-snapshot writes: my code snapshots equity on
        # every silent no-op tick.
        added = [c.args[0] for c in db.add.call_args_list]
        snapshots = [r for r in added if type(r).__name__ == "PaperEquitySnapshot"]
        assert len(snapshots) == 2, (
            f"expected 2 signal ticks (130 + 190), got {len(snapshots)} — "
            "the 2-minute-cadence bug is back"
        )

    def test_signal_tick_fires_at_boundary_plus_configured_offset(self):
        """Wilson UAT 2026-08-02: tick must fire at
        (bar_boundary + SIGNAL_TICK_OFFSET_SECONDS), NOT at the raw
        boundary. Otherwise the runner races the ingester and misses
        the just-closed bar every minute.
        """
        from agentfx.api.models import RunStatus

        run = SimpleNamespace(
            id="run_test",
            pair="EUR_USD",
            user_id=1,
            snapshot_balance=10_000.0,
            current_balance=10_000.0,
            pnl=0.0,
            kill_requested_at=None,
            last_transaction_id=None,
            risk_config={"loss_cap_pct": 2.0, "kill_switch_dd_pct": 5.0},
            parameters={},
            status=RunStatus.RUNNING,
            stop_reason=None,
            completed_at=None,
        )
        client = MagicMock()
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        db = _make_db()
        strategy = _make_strategy(signals=[0, 0, 0])
        candles_df = _mk_candles_df(3, datetime.now(UTC))
        fetch = MagicMock(return_value=candles_df)

        # Iter 1 now=120.5 — PAST the raw :00 boundary by 500ms.
        # Under the pre-offset code, tick would have fired here.
        # Under the offset code (default offset=10), next_signal_at=130
        # → 120.5 < 130 → tick does NOT fire. Good.
        clock = iter([100.0, 120.5, 120.5, 120.5, 120.5])

        def now_fn() -> float:
            return next(clock)

        _execute_loop(
            db=db,
            run=run,
            client=client,
            strategy=strategy,
            candle_fetch_fn=fetch,
            instrument="EUR_USD",
            granularity_seconds=60,
            now_fn=now_fn,
            sleep_fn=MagicMock(),
            max_iterations=2,
        )

        # NO tick fired — 120.5 is past raw boundary but not past
        # boundary + offset.
        added = [c.args[0] for c in db.add.call_args_list]
        snapshots = [r for r in added if type(r).__name__ == "PaperEquitySnapshot"]
        assert len(snapshots) == 0, (
            f"expected 0 ticks fired (offset guards :00-:10 window), "
            f"got {len(snapshots)} — runner is racing the ingester"
        )


class TestSignalTickFailureVisibility:
    """AFX-48: a run whose every tick raised looked identical to a run
    with no signals — the exception only reached Railway logs."""

    def _loop_run(self):
        from agentfx.api.models import RunStatus

        return SimpleNamespace(
            id="run_test",
            pair="EUR_USD",
            user_id=1,
            snapshot_balance=10_000.0,
            current_balance=10_000.0,
            pnl=0.0,
            kill_requested_at=None,
            last_transaction_id=None,
            risk_config={"loss_cap_pct": 2.0, "kill_switch_dd_pct": 5.0},
            parameters={},
            status=RunStatus.RUNNING,
            stop_reason=None,
            completed_at=None,
        )

    def _run_loop(self, *, run, client, db, ticks: int):
        clock_values = [110.0]
        for i in range(ticks):
            t = 130.0 + 60.0 * i
            clock_values += [t, t]
        clock = iter(clock_values)
        _execute_loop(
            db=db,
            run=run,
            client=client,
            strategy=_make_strategy(signals=[0, 0, 0]),
            candle_fetch_fn=MagicMock(
                return_value=_mk_candles_df(3, datetime.now(UTC))
            ),
            instrument="EUR_USD",
            granularity_seconds=60,
            now_fn=lambda: next(clock),
            sleep_fn=MagicMock(),
            max_iterations=ticks,
        )

    @staticmethod
    def _decisions(db, action):
        return [
            c.args[0]
            for c in db.add.call_args_list
            if type(c.args[0]).__name__ == "DecisionLog" and c.args[0].action == action
        ]

    def test_failing_ticks_write_one_deduped_decision(self):
        from agentfx.adapters.oanda import OandaError

        run = self._loop_run()
        client = MagicMock()
        client.get_account_balance.return_value = {"balance": 10_000.0}
        client.get_position.side_effect = OandaError("400 bad things")
        db = _make_db()

        self._run_loop(run=run, client=client, db=db, ticks=3)

        failed = self._decisions(db, "USER_SIGNAL_TICK_FAILED")
        assert len(failed) == 1
        assert failed[0].outputs_json["exc_type"] == "OandaError"
        assert "400 bad things" in failed[0].reasoning_text
        assert "OandaError" in failed[0].outputs_json["traceback_tail"]
        assert run.parameters["tick_failure_sig"] == "OandaError: 400 bad things"

    def test_successful_tick_rearms_failure_logging(self):
        from agentfx.adapters.oanda import OandaError

        run = self._loop_run()
        client = MagicMock()
        client.get_account_balance.return_value = {"balance": 10_000.0}
        flat = {"long_units": 0, "short_units": 0}
        client.get_position.side_effect = [
            OandaError("400 bad things"),
            flat,
            OandaError("400 bad things"),
        ]
        db = _make_db()

        self._run_loop(run=run, client=client, db=db, ticks=3)

        assert len(self._decisions(db, "USER_SIGNAL_TICK_FAILED")) == 2

    def test_entry_diagnostic_runs_before_broker_calls(self, monkeypatch):
        from agentfx.adapters.oanda import OandaError
        from agentfx.services import paper_runner

        diag = MagicMock()
        monkeypatch.setattr(paper_runner, "_run_entry_diagnostic", diag)
        client = MagicMock()
        client.get_position.side_effect = OandaError("400 bad things")
        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

        with pytest.raises(OandaError):
            _signal_tick(
                db=_make_db(),
                run=_make_run(),
                client=client,
                strategy=_make_strategy(signals=[0, 0, 1]),
                candle_fetch_fn=MagicMock(
                    return_value=_mk_candles_df(3, now - timedelta(seconds=30))
                ),
                instrument="EUR_USD",
                granularity_seconds=60,
                now_utc=now,
            )

        diag.assert_called_once()

    def test_stale_skip_is_logged_every_tick(self, caplog):
        import logging

        now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
        run = _make_run()
        run.parameters = {"stale_active": True}
        with caplog.at_level(logging.INFO, logger="agentfx.services.paper_runner"):
            _signal_tick(
                db=_make_db(),
                run=run,
                client=MagicMock(),
                strategy=_make_strategy(signals=[0, 0, 0]),
                candle_fetch_fn=MagicMock(
                    return_value=_mk_candles_df(3, now - timedelta(minutes=5))
                ),
                instrument="EUR_USD",
                granularity_seconds=60,
                now_utc=now,
            )
        assert "signal tick skipped: stale candles" in caplog.text


# ─────────────────────────────────────────────────────────────────────
# AFX-87: signal tick waits for the just-closed bar
# ─────────────────────────────────────────────────────────────────────


def _mk_bars(bars: int, latest_ts: datetime, granularity_seconds: int) -> pd.DataFrame:
    """`bars` candles spaced `granularity_seconds` apart ending at `latest_ts`."""
    step = timedelta(seconds=granularity_seconds)
    index = pd.DatetimeIndex(
        [latest_ts - step * (bars - 1 - i) for i in range(bars)], tz="UTC"
    )
    return pd.DataFrame(
        {
            "open": [1.10] * bars,
            "high": [1.1005] * bars,
            "low": [1.0995] * bars,
            "close": [1.10] * bars,
            "volume": [100.0] * bars,
        },
        index=index,
    )


class TestJustClosedBarWait:
    """AFX-87: on late-polled pairs the ingester marks the just-closed
    bar complete AFTER the +10s signal tick. The tick used to reject the
    one-bar-old data as stale and wait a full period, so M30 runs stayed
    stale indefinitely. It now re-checks every 5s for the specific bar
    (`boundary - g`) before doing anything else."""

    # 2026-11-13 10:30:00 UTC — an M30/M5/M1 boundary.
    BOUNDARY = datetime(2026, 11, 13, 10, 30, tzinfo=UTC).timestamp()

    def _run(self):
        from agentfx.api.models import RunStatus

        return SimpleNamespace(
            id="run_test",
            pair="EUR_USD",
            user_id=1,
            snapshot_balance=10_000.0,
            current_balance=10_000.0,
            pnl=0.0,
            kill_requested_at=None,
            last_transaction_id=None,
            risk_config={"loss_cap_pct": 2.0, "kill_switch_dd_pct": 5.0},
            parameters={},
            status=RunStatus.RUNNING,
            stop_reason=None,
            completed_at=None,
        )

    def _client(self):
        client = MagicMock()
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.get_position.return_value = {"long_units": 0, "short_units": 0}
        client.place_market_order.return_value = {
            "trade_id": "t1",
            "fill_price": 1.10,
            "units": 5_000,
        }
        return client

    def _drive(
        self,
        *,
        granularity_seconds: int,
        latest_bar_at,
        until: float,
        signals=(0, 0, 0),
        start: float | None = None,
        stall: tuple[float, float] | None = None,
    ):
        """Run `_execute_loop` on a fake clock that `sleep_fn` advances.

        `latest_bar_at(t)` returns the newest COMPLETE bar's open time
        the DB would hold at wall-clock `t`.
        """
        clock = {"t": self.BOUNDARY - 100.0 if start is None else start}
        fetch_times: list[float] = []

        def fetch(_instrument, _granularity, *_args, **_kwargs):
            fetch_times.append(clock["t"])
            return _mk_bars(3, latest_bar_at(clock["t"]), granularity_seconds)

        class _Done(Exception):
            pass

        def sleep(seconds: float) -> None:
            clock["t"] += seconds
            if stall is not None and stall[0] <= clock["t"] < stall[1]:
                clock["t"] = stall[1]
            if clock["t"] >= until:
                raise _Done

        db = _make_db()
        run = self._run()
        client = self._client()

        with pytest.raises(_Done):
            _execute_loop(
                db=db,
                run=run,
                client=client,
                strategy=_make_strategy(signals=list(signals)),
                candle_fetch_fn=fetch,
                instrument="EUR_USD",
                granularity_seconds=granularity_seconds,
                now_fn=lambda: clock["t"],
                sleep_fn=sleep,
            )
        added = [c.args[0] for c in db.add.call_args_list]
        return SimpleNamespace(
            run=run,
            client=client,
            snapshots=[r for r in added if type(r).__name__ == "PaperEquitySnapshot"],
            stale=[
                r
                for r in added
                if type(r).__name__ == "DecisionLog"
                and r.action == "USER_SIGNAL_SKIPPED_STALE"
            ],
            fetch_times=fetch_times,
            clock=clock,
        )

    def test_m30_bar_landing_after_tick_is_evaluated_once(self):
        # Staging pattern: tick at +10s, ingester marks the 10:00 M30
        # bar complete at +13s. Pre-fix the tick saw only the 09:30 bar,
        # tripped the 1800+150s stale guard and slept a full 30 minutes.
        g = 1800
        boundary = self.BOUNDARY
        just_closed = datetime.fromtimestamp(boundary - g, tz=UTC)

        def latest_bar_at(t: float) -> datetime:
            if t >= boundary + 13:
                return just_closed
            return just_closed - timedelta(seconds=g)

        r = self._drive(
            granularity_seconds=g,
            latest_bar_at=latest_bar_at,
            until=boundary + 600,
            signals=(0, 0, 1),
        )

        assert r.stale == []
        assert len(r.snapshots) == 1
        assert r.client.place_market_order.call_count == 1
        assert r.run.parameters["last_evaluated_bar_ts"] == just_closed.isoformat()
        # Evaluated on the first re-check after the bar landed (+15s),
        # not at the next boundary.
        assert max(r.fetch_times) < boundary + 20

    def test_bar_never_arrives_writes_one_stale_row_after_cap(self):
        g = 1800
        boundary = self.BOUNDARY
        stuck = datetime.fromtimestamp(boundary - 2 * g, tz=UTC)

        r = self._drive(
            granularity_seconds=g,
            latest_bar_at=lambda _t: stuck,
            until=boundary + 900,
            signals=(0, 0, 1),
        )

        assert len(r.stale) == 1
        assert r.snapshots == []
        assert r.client.place_market_order.call_count == 0
        assert "last_evaluated_bar_ts" not in r.run.parameters
        # Gave up no earlier than the 300s cap, and stopped probing.
        offset = 10
        assert (
            max(r.fetch_times) >= boundary + offset + JUST_CLOSED_BAR_MAX_WAIT_SECONDS
        )
        assert (
            max(r.fetch_times)
            < boundary + offset + JUST_CLOSED_BAR_MAX_WAIT_SECONDS + 5
        )

    def test_stalled_loop_drops_old_wait_instead_of_trading_stale_data(self):
        # The tick starts waiting for the 10:00 bar, then the loop stalls
        # (e.g. balance retries) for an hour while ingestion also stops
        # after that bar. Resuming must not treat the hour-old bar as the
        # fresh just-closed bar: the stale guard applies to the current
        # boundary instead.
        g = 1800
        boundary = self.BOUNDARY
        just_closed = datetime.fromtimestamp(boundary - g, tz=UTC)

        def latest_bar_at(t: float) -> datetime:
            if t >= boundary + 20:
                return just_closed
            return just_closed - timedelta(seconds=g)

        r = self._drive(
            granularity_seconds=g,
            latest_bar_at=latest_bar_at,
            until=boundary + 3800,
            signals=(0, 0, 1),
            stall=(boundary + 11, boundary + 3700),
        )

        assert len(r.stale) == 1
        assert r.snapshots == []
        assert r.client.place_market_order.call_count == 0
        assert "last_evaluated_bar_ts" not in r.run.parameters

    def test_bar_landing_late_in_wait_window_is_not_stale(self):
        # Bar lands at +250s: past the generic g+150s threshold measured
        # from its open time, but it IS the bar the tick waited for.
        g = 1800
        boundary = self.BOUNDARY
        just_closed = datetime.fromtimestamp(boundary - g, tz=UTC)

        def latest_bar_at(t: float) -> datetime:
            if t >= boundary + 250:
                return just_closed
            return just_closed - timedelta(seconds=g)

        r = self._drive(
            granularity_seconds=g, latest_bar_at=latest_bar_at, until=boundary + 600
        )

        assert r.stale == []
        assert len(r.snapshots) == 1
        assert r.run.parameters["last_evaluated_bar_ts"] == just_closed.isoformat()

    def test_m1_wait_never_skips_next_boundary(self):
        # M1 cap is g - offset = 50s, so a missing bar gives up at the
        # next boundary and that boundary's own tick still fires at +10.
        g = 60
        boundary = self.BOUNDARY
        stuck = datetime.fromtimestamp(boundary - 2 * g, tz=UTC)

        r = self._drive(
            granularity_seconds=g,
            latest_bar_at=lambda _t: stuck,
            start=boundary - 40,
            until=boundary + g + 10 + 1,
        )

        # Tick 1 gives up at boundary+60 and evaluates the 1-bar-old
        # data (within M1's 210s threshold, as before). Tick 2 at +70
        # sees a 2-bar gap — not a one-bar race — so it doesn't wait.
        assert len(r.snapshots) == 2
        assert r.stale == []

    def test_multi_bar_gap_does_not_wait(self):
        # Weekend / outage: newest bar is many bars behind. The stale
        # guard fires on the first tick, exactly as before AFX-87.
        g = 1800
        boundary = self.BOUNDARY
        old = datetime.fromtimestamp(boundary - 10 * g, tz=UTC)

        r = self._drive(
            granularity_seconds=g, latest_bar_at=lambda _t: old, until=boundary + 60
        )

        assert len(r.stale) == 1
        assert min(t for t in r.fetch_times if t >= boundary) < boundary + 11
        assert len([t for t in r.fetch_times if t >= boundary]) == 2  # probe + tick

    def test_bar_already_present_evaluates_on_first_tick(self):
        g = 1800
        boundary = self.BOUNDARY
        just_closed = datetime.fromtimestamp(boundary - g, tz=UTC)

        r = self._drive(
            granularity_seconds=g,
            latest_bar_at=lambda _t: just_closed,
            until=boundary + 60,
        )

        assert len(r.snapshots) == 1
        assert all(t < boundary + 11 for t in r.fetch_times)

    @pytest.mark.parametrize(
        "granularity_seconds, expected",
        [
            (60, 50.0),
            (300, 290.0),
            (1800, 300.0),
            (3600, 300.0),
            # H4/D: scheduler grid doesn't match OANDA's 17:00 NY bars
            # (AFX-88), so don't wait there.
            (14_400, 0.0),
            (86_400, 0.0),
        ],
    )
    def test_wait_cap(self, granularity_seconds, expected):
        assert _bar_wait_cap_seconds(granularity_seconds, 10.0) == expected

    def test_signal_tick_accepts_expected_bar_past_lag_threshold(self):
        g = 1800
        expected = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
        now = expected + timedelta(seconds=g + 250)
        db = _make_db()
        client = self._client()

        _signal_tick(
            db=db,
            run=self._run(),
            client=client,
            strategy=_make_strategy(signals=[0, 0, 0]),
            candle_fetch_fn=MagicMock(return_value=_mk_bars(3, expected, g)),
            instrument="EUR_USD",
            granularity_seconds=g,
            now_utc=now,
            expected_bar_ts=expected,
        )

        added = [c.args[0] for c in db.add.call_args_list]
        assert not any(
            type(r).__name__ == "DecisionLog"
            and r.action == "USER_SIGNAL_SKIPPED_STALE"
            for r in added
        )


# ─────────────────────────────────────────────────────────────────────
# AFX-50: one signal fire → at most one order, even with two runners
# ─────────────────────────────────────────────────────────────────────


class _SharedOrdersTable:
    """Stands in for the `orders` primary key shared by every runner
    process: the second commit of the same order id raises
    IntegrityError, as Postgres does."""

    def __init__(self) -> None:
        self.ids: set[str] = set()

    def db(self) -> MagicMock:
        from sqlalchemy.exc import IntegrityError

        db = _make_db()
        pending: list = []

        def _add(obj):
            if type(obj).__name__ == "Order":
                pending.append(obj)

        def _commit():
            while pending:
                order = pending.pop()
                if order.id in self.ids:
                    pending.clear()
                    raise IntegrityError("INSERT INTO orders", {}, Exception("dup"))
                self.ids.add(order.id)

        db.add.side_effect = _add
        db.commit.side_effect = _commit
        return db


def _flat_client() -> MagicMock:
    client = MagicMock()
    client.get_position.return_value = {"long_units": 0, "short_units": 0}
    client.get_account_balance.return_value = {"balance": 10_000.0, "currency": "USD"}
    client.place_market_order.return_value = {
        "trade_id": "trade_broker_123",
        "fill_price": 1.1005,
        "units": 25_000,
    }
    return client


def _tick(db, run, client, strategy, candles_df, now_utc) -> None:
    _signal_tick(
        db=db,
        run=run,
        client=client,
        strategy=strategy,
        candle_fetch_fn=MagicMock(return_value=candles_df),
        instrument="EUR_USD",
        granularity_seconds=60,
        now_utc=now_utc,
    )


def _decisions(db) -> list:
    return [
        c.args[0]
        for c in db.add.call_args_list
        if type(c.args[0]).__name__ == "DecisionLog"
    ]


class TestDuplicateOrderSuppression:
    NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    def test_two_runners_same_run_same_bar_place_one_order(self):
        """Two runner processes for one run (deploy overlap, double
        schedule) both see the account flat on the same bar. Before
        AFX-50 both sent the order."""
        orders = _SharedOrdersTable()
        client = _flat_client()
        strategy = _make_strategy(signals=[0, 0, 1])
        df = _mk_candles_df(3, self.NOW)
        db_a, db_b = orders.db(), orders.db()

        _tick(db_a, _make_run(), client, strategy, df, self.NOW)
        _tick(db_b, _make_run(), client, strategy, df, self.NOW)

        assert client.place_market_order.call_count == 1
        assert any(d.action == "USER_ORDER_PLACED" for d in _decisions(db_a))
        skipped = [
            d for d in _decisions(db_b) if d.action == "USER_ORDER_DUPLICATE_SKIPPED"
        ]
        assert len(skipped) == 1
        assert not any(
            type(c.args[0]).__name__ == "Trade" for c in db_b.add.call_args_list
        )
        db_b.rollback.assert_called()

    def test_next_bar_still_trades(self):
        orders = _SharedOrdersTable()
        client = _flat_client()
        strategy = _make_strategy(signals=[0, 0, 1])
        later = self.NOW + timedelta(minutes=1)

        _tick(
            orders.db(),
            _make_run(),
            client,
            strategy,
            _mk_candles_df(3, self.NOW),
            self.NOW,
        )
        _tick(
            orders.db(), _make_run(), client, strategy, _mk_candles_df(3, later), later
        )

        assert client.place_market_order.call_count == 2

    def test_claim_records_fill_and_links_trade(self):
        db = _make_db()
        client = _flat_client()
        _tick(
            db,
            _make_run(),
            client,
            _make_strategy([0, 0, 1]),
            _mk_candles_df(3, self.NOW),
            self.NOW,
        )

        added = [c.args[0] for c in db.add.call_args_list]
        order = next(r for r in added if type(r).__name__ == "Order")
        trade = next(r for r in added if type(r).__name__ == "Trade")
        assert order.id == f"paper:run_test_signal:{self.NOW.isoformat()}:buy"
        assert order.status == "filled"
        assert order.filled_quantity == 25_000
        assert order.trade_id == trade.id

    def test_broker_reject_keeps_claim_marked_rejected(self):
        from agentfx.adapters.oanda import OandaOrderRejected

        db = _make_db()
        client = _flat_client()
        client.place_market_order.side_effect = OandaOrderRejected(
            "INSUFFICIENT_MARGIN", transaction_id="t1", order_type="MARKET"
        )
        _tick(
            db,
            _make_run(),
            client,
            _make_strategy([0, 0, 1]),
            _mk_candles_df(3, self.NOW),
            self.NOW,
        )

        order = next(
            c.args[0]
            for c in db.add.call_args_list
            if type(c.args[0]).__name__ == "Order"
        )
        assert order.status == "rejected"


class TestClaimRunner:
    @pytest.mark.parametrize(("rows", "expected"), [(1, True), (0, False)])
    def test_only_approved_run_is_claimed(self, rows, expected):
        from agentfx.services.paper_runner import _claim_runner

        db = MagicMock()
        db.query.return_value.filter.return_value.update.return_value = rows
        run = SimpleNamespace(id="run_x")

        assert _claim_runner(db, run) is expected
        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(run)


class TestDuplicateFlipSuppression:
    """Review on PR #140: a slower runner flipping the same position
    must not close the faster runner's replacement position."""

    NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)

    def _flip_client(self) -> MagicMock:
        client = MagicMock()
        client.get_position.return_value = {"long_units": 10_000, "short_units": 0}
        client.close_all_positions.return_value = {
            "long_realized_pnl": 5.0,
            "short_realized_pnl": 0.0,
        }
        client.get_account_balance.return_value = {
            "balance": 10_000.0,
            "currency": "USD",
        }
        client.place_market_order.return_value = {
            "trade_id": "trade_after_flip",
            "fill_price": 1.1020,
            "units": -25_000,
            "fill_time": "2026-07-10T12:00:02.000000000Z",
        }
        return client

    def _db(self, orders: _SharedOrdersTable) -> MagicMock:
        db = orders.db()
        _set_open_trade(db, None)
        db.query.return_value.filter.return_value.all.return_value = []
        return db

    def test_second_runner_flip_neither_closes_nor_opens(self):
        orders = _SharedOrdersTable()
        client = self._flip_client()
        strategy = _make_strategy(signals=[0, 0, -1])
        df = _mk_candles_df(3, self.NOW)
        db_a, db_b = self._db(orders), self._db(orders)

        # Runner B decides on the same stale "long open" snapshot but
        # only runs after A's reversal has completed.
        _tick(db_a, _make_run(), client, strategy, df, self.NOW)
        _tick(db_b, _make_run(), client, strategy, df, self.NOW)

        client.close_all_positions.assert_called_once_with("EUR_USD")
        client.place_market_order.assert_called_once()
        assert any(d.action == "USER_ORDER_DUPLICATE_SKIPPED" for d in _decisions(db_b))

        order = next(
            c.args[0]
            for c in db_a.add.call_args_list
            if type(c.args[0]).__name__ == "Order"
        )
        assert order.side == "sell"
        assert order.status == "filled"
        assert order.quantity == 25_000
        assert order.filled_at == datetime(2026, 7, 10, 12, 0, 2, tzinfo=UTC)

    def test_rejected_flip_close_cancels_claim_without_opening(self):
        from agentfx.adapters.oanda import OandaOrderRejected

        orders = _SharedOrdersTable()
        client = self._flip_client()
        client.close_all_positions.side_effect = OandaOrderRejected(
            "MARKET_HALTED", transaction_id="t9", order_type="MARKET"
        )
        db = self._db(orders)
        _tick(
            db,
            _make_run(),
            client,
            _make_strategy([0, 0, -1]),
            _mk_candles_df(3, self.NOW),
            self.NOW,
        )

        client.place_market_order.assert_not_called()
        order = next(
            c.args[0]
            for c in db.add.call_args_list
            if type(c.args[0]).__name__ == "Order"
        )
        assert order.status == "canceled"
        assert order.filled_at is None


def test_duplicate_skip_is_in_paper_timeline_allowlist():
    from agentfx.api.services.paper import _PAPER_DECISION_ACTIONS

    assert "USER_ORDER_DUPLICATE_SKIPPED" in _PAPER_DECISION_ACTIONS


def test_order_schema_reads_orm_metadata_column():
    from agentfx.api.models import Order
    from agentfx.api.schemas.run import Order as OrderSchema

    row = Order(
        id="paper:run_x:2026-07-10T12:00:00+00:00:buy",
        run_id="run_x",
        order_type="market",
        side="buy",
        quantity=1000.0,
        status="filled",
        filled_quantity=1000.0,
        metadata_={"signal_bar_ts": "2026-07-10T12:00:00+00:00"},
        created_at=datetime(2026, 7, 10, 12, 0, 1, tzinfo=UTC),
    )
    out = OrderSchema.model_validate(row).model_dump()
    assert out["metadata"] == {"signal_bar_ts": "2026-07-10T12:00:00+00:00"}
