from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentfx.api.core import database
from agentfx.api.models import Candle
from agentfx.core.dsl.grammar import (
    Comparison,
    EntryConditions,
    ExitRules,
    IndicatorCall,
    SizeRules,
    StrategySpec,
)
from agentfx.core.policy import apply_policies
from agentfx.services import backtest as bt_module
from agentfx.services.backtest import run_backtest


@pytest.fixture
def candle_rows(monkeypatch):
    engine = create_engine("sqlite://")
    Candle.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)

    def store(timeframe, start, volumes, *, pair="EUR_USD", complete=True):
        from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

        with sessions.begin() as db:
            db.add_all(
                Candle(
                    exchange="oanda",
                    instrument=pair,
                    timeframe=timeframe,
                    timestamp=start
                    + timedelta(seconds=i * GRANULARITY_SECONDS[timeframe]),
                    open=1.0,
                    high=1.0,
                    low=1.0,
                    close=1.0,
                    volume=volume,
                    complete=complete,
                )
                for i, volume in enumerate(volumes)
                if volume is not None
            )

    yield store
    engine.dispose()


@pytest.mark.parametrize("missing_index", [0, 2, 4])
def test_complete_coverage_rejects_missing_open_market_candles(
    candle_rows, missing_index
):
    start = datetime(2025, 6, 16, tzinfo=UTC)
    volumes = [1] * 5
    volumes[missing_index] = None
    candle_rows("M1", start, volumes)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M1 candle"):
        bt_module.run_backtest_from_db(
            "EUR_USD",
            start=start,
            end=start + timedelta(minutes=4),
            spread_pips=0.5,
            require_complete_coverage=True,
        )


@pytest.mark.parametrize(
    ("start", "child", "parent", "volumes", "minutes"),
    [
        (datetime(2021, 11, 4, 21, 30, tzinfo=UTC), "M10", "M30", [5, None, 8], 10),
        (
            datetime(2024, 7, 1, 20, 20, tzinfo=UTC),
            "M1",
            "M5",
            [4, 2, None, 6, None],
            1,
        ),
    ],
)
def test_coverage_accepts_quiet_bars_without_synthesizing_rows(
    monkeypatch, candle_rows, start, child, parent, volumes, minutes
):
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))
    candle_rows(child, start, volumes)
    candle_rows(parent, start, [sum(v for v in volumes if v is not None)])

    result = bt_module.run_backtest_from_db(
        "EUR_USD",
        child,
        start,
        start + timedelta(minutes=minutes * (len(volumes) - 1)),
        spread_pips=0.5,
        require_complete_coverage=True,
    )
    assert result["n"] == sum(v is not None for v in volumes)


@pytest.mark.parametrize("parent_volume", [291, 11893])
def test_coverage_rejects_missing_m30_when_finer_bars_have_updates(
    candle_rows, parent_volume
):
    start = datetime(2022, 5, 4, 19, tzinfo=UTC)
    candle_rows("M30", start, [291, None, None, 1], pair="AUD_USD")
    candle_rows("H1", start, [parent_volume, 1], pair="AUD_USD")
    window_end = start + timedelta(minutes=90)
    if parent_volume == 291:
        assert bt_module.load_price_df_from_db(
            "AUD_USD", "M30", start, window_end, require_complete_coverage=True
        )["volume"].tolist() == [291, 1]
    candle_rows(
        "M1",
        start + timedelta(minutes=30),
        [386] * 29 + [408] + [104] * 29 + [120],
        pair="AUD_USD",
    )
    with pytest.raises(
        bt_module.IncompleteCandleWindow, match="missing M30 candle at 2022-05-04 19:30"
    ):
        bt_module.run_backtest_from_db(
            "AUD_USD",
            "M30",
            start,
            window_end,
            spread_pips=0.5,
            require_complete_coverage=True,
        )


@pytest.mark.parametrize(
    ("first_minute", "last_minute", "parent_volume", "complete"),
    [(1, 4, 4, True), (0, 3, 4, True), (0, 4, 5, True), (0, 4, 4, False)],
)
def test_coverage_rejects_partial_or_ambiguous_parent(
    candle_rows, first_minute, last_minute, parent_volume, complete
):
    start = datetime(2024, 7, 1, 20, 20, tzinfo=UTC)
    candle_rows("M1", start, [1, 1, None, 1, 1])
    candle_rows("M5", start, [parent_volume], complete=complete)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M1 candle"):
        bt_module.load_price_df_from_db(
            "EUR_USD",
            "M1",
            start + timedelta(minutes=first_minute),
            start + timedelta(minutes=last_minute),
            require_complete_coverage=True,
        )


_AUDITED_M1_FIVE_MINUTE_GAPS = [
    datetime(2024, 7, 28, 21, 15, tzinfo=UTC),
    datetime(2024, 8, 27, 21, 40, tzinfo=UTC),
    datetime(2024, 10, 15, 21, 35, tzinfo=UTC),
    datetime(2024, 11, 26, 22, 25, tzinfo=UTC),
    datetime(2024, 12, 29, 22, 25, tzinfo=UTC),
    datetime(2025, 2, 24, 22, 20, tzinfo=UTC),
    datetime(2025, 4, 7, 21, 5, tzinfo=UTC),
    datetime(2025, 4, 16, 21, 15, tzinfo=UTC),
    datetime(2025, 5, 14, 21, 25, tzinfo=UTC),
    datetime(2025, 5, 26, 19, 40, tzinfo=UTC),
    datetime(2025, 6, 9, 21, 20, tzinfo=UTC),
]

_AUDITED_JAN1_H4_CASES = [
    # (pair, child, total_slots, missing_slots, parent_volume, consistent_h1_vols)
    ("AUD_USD", "M30", 8, 2, 302, [100, 100, 102]),
    ("EUR_USD", "M10", 24, 6, 174, [58, 58, 58]),
    ("EUR_USD", "M30", 8, 2, 174, [58, 58, 58]),
    ("GBP_USD", "M30", 8, 2, 1310, [400, 450, 460]),
]


def test_audited_quiet_interval_fixtures_cover_all_67_intervals():
    m1_intervals = len(_AUDITED_M1_FIVE_MINUTE_GAPS) * 5
    jan1_intervals = sum(case[3] for case in _AUDITED_JAN1_H4_CASES)
    assert m1_intervals == 55
    assert jan1_intervals == 12
    assert m1_intervals + jan1_intervals == 67


@pytest.mark.parametrize("gap_start", _AUDITED_M1_FIVE_MINUTE_GAPS)
def test_quiet_proof_accepts_all_55_audited_eurusd_m1_intervals_via_m10(
    candle_rows, gap_start
):
    m10_start = gap_start.replace(minute=(gap_start.minute // 10) * 10)
    missing_first_half = gap_start == m10_start
    if gap_start == datetime(2024, 7, 28, 21, 15, tzinfo=UTC):
        # Ticket example: 21:10-21:20 M10 bar had 4 updates, all in stored M1 bars.
        active_half: list[int | None] = [1, 1, 1, 1, None]
        parent_volume = 4
    else:
        active_half = [1, 1, 1, 1, 1]
        parent_volume = 5

    if missing_first_half:
        volumes = [None] * 5 + active_half
        active_m5_start = m10_start + timedelta(minutes=5)
    else:
        volumes = active_half + [None] * 5
        active_m5_start = m10_start

    candle_rows("M1", m10_start, volumes, pair="EUR_USD")
    # Default M5 parent covering gap_start is absent; sibling M5 bar is consistent.
    candle_rows("M5", active_m5_start, [parent_volume], pair="EUR_USD")
    candle_rows("M10", m10_start, [parent_volume], pair="EUR_USD")

    df = bt_module.load_price_df_from_db(
        "EUR_USD",
        "M1",
        m10_start,
        m10_start + timedelta(minutes=9),
        require_complete_coverage=True,
    )
    assert len(df) == sum(v is not None for v in volumes)
    assert int(df["volume"].sum()) == parent_volume


@pytest.mark.parametrize(
    ("pair", "child", "total_slots", "missing_slots", "parent_volume", "h1_volumes"),
    _AUDITED_JAN1_H4_CASES,
)
def test_quiet_proof_accepts_all_12_audited_jan1_2023_intervals_via_h4(
    candle_rows, pair, child, total_slots, missing_slots, parent_volume, h1_volumes
):
    from agentfx.api.workers.candle_ingestion import GRANULARITY_SECONDS

    h4_start = datetime(2023, 1, 1, 22, 0, tzinfo=UTC)
    step = timedelta(seconds=GRANULARITY_SECONDS[child])
    active_slots = total_slots - missing_slots
    per_hour = active_slots // 3
    volumes: list[int | None] = [None] * missing_slots
    for hour_vol in h1_volumes:
        base, rem = divmod(hour_vol, per_hour)
        volumes.extend([base] * (per_hour - 1) + [base + rem])
    assert sum(v for v in volumes if v is not None) == parent_volume

    candle_rows(child, h4_start, volumes, pair=pair)
    # Default parent (H1 at 22:00 / M30 at 22:00,22:30) is absent; later H1 bars match.
    candle_rows("H1", h4_start + timedelta(hours=1), h1_volumes, pair=pair)
    candle_rows("H4", h4_start, [parent_volume], pair=pair)

    df = bt_module.load_price_df_from_db(
        pair,
        child,
        h4_start,
        h4_start + step * (total_slots - 1),
        require_complete_coverage=True,
    )
    assert len(df) == active_slots
    assert int(df["volume"].sum()) == parent_volume


def test_quiet_proof_falls_back_when_narrower_parent_is_window_clipped(candle_rows):
    start = datetime(2024, 7, 28, 21, 0, tzinfo=UTC)
    # Window is 21:00..21:14 (15m). M1 at 21:12 is missing; M5 at 21:10 is absent;
    # M10 at 21:10..21:20 is clipped by window end, while M15 at 21:00..21:15 is in-bounds.
    volumes = [1] * 12 + [None, 1, 1]
    candle_rows("M1", start, volumes, pair="EUR_USD")
    candle_rows("M10", start + timedelta(minutes=10), [99], pair="EUR_USD")
    candle_rows("M15", start, [14], pair="EUR_USD")

    df = bt_module.load_price_df_from_db(
        "EUR_USD",
        "M1",
        start,
        start + timedelta(minutes=14),
        require_complete_coverage=True,
    )
    assert len(df) == 14


@pytest.mark.parametrize("missing_indices", [[5], [6], [5, 6]])
def test_quiet_proof_rejects_may_4_2022_real_holes_even_with_matching_h4(
    candle_rows, missing_indices
):
    # 4 May 2022 is in EDT (UTC-4), so H4 starts at 17:00 UTC (13:00 NY) -> 21:00 UTC.
    # Slots 5 and 6 are 19:30 and 20:00 UTC.
    h4_start = datetime(2022, 5, 4, 17, 0, tzinfo=UTC)
    m30_volumes: list[int | None] = [100, 100, 100, 100, 291, 11602, 3136, 1]
    for idx in missing_indices:
        m30_volumes[idx] = None
    observed_sum = sum(v for v in m30_volumes if v is not None)

    candle_rows("M30", h4_start, m30_volumes, pair="AUD_USD")
    candle_rows("H4", h4_start, [observed_sum], pair="AUD_USD")
    # Real M1 activity in both 19:30 (11,602 updates) and 20:00 (3,136 updates).
    candle_rows(
        "M1",
        datetime(2022, 5, 4, 19, 30, tzinfo=UTC),
        [386] * 29 + [408] + [104] * 29 + [120],
        pair="AUD_USD",
    )

    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M30 candle"):
        bt_module.load_price_df_from_db(
            "AUD_USD",
            "M30",
            h4_start,
            h4_start + timedelta(minutes=30 * 7),
            require_complete_coverage=True,
        )


@pytest.mark.parametrize(
    ("h4_start", "missing_count"),
    [
        (datetime(2022, 6, 26, 21, 0, tzinfo=UTC), 2),  # 21:00-22:00 UTC (2 half-hours)
        (datetime(2022, 8, 28, 21, 0, tzinfo=UTC), 4),  # 21:00-23:00 UTC (4 half-hours)
    ],
)
@pytest.mark.parametrize(
    "case",
    [
        "incomplete_h4",
        "incomplete_child",
        "misaligned_h4",
        "contradictory_h1_over_gap",
        "incomplete_h1_over_gap",
        "contradictory_h1_elsewhere",
        "finer_bar_in_gap",
        "window_clipped_start",
        "window_clipped_end",
        "wrong_pair_h4",
        "zero_volume_h4",
        "fractional_volume_h4",
    ],
)
def test_quiet_proof_rejects_misleading_h4_volume_matches(
    candle_rows, h4_start, missing_count, case
):
    m30_volumes: list[int | None] = [None] * missing_count + [50] * (8 - missing_count)
    observed_sum = sum(v for v in m30_volumes if v is not None)
    win_start = h4_start
    win_end = h4_start + timedelta(minutes=30 * 7)

    if case == "incomplete_child":
        candle_rows("M30", h4_start, m30_volumes[:-1], pair="AUD_USD")
        candle_rows("M30", win_end, [m30_volumes[-1]], pair="AUD_USD", complete=False)
    else:
        candle_rows("M30", h4_start, m30_volumes, pair="AUD_USD")

    if case == "incomplete_h4":
        candle_rows("H4", h4_start, [observed_sum], pair="AUD_USD", complete=False)
    elif case == "misaligned_h4":
        # Stored at UTC 20:00 instead of 17:00 NY (21:00 UTC in EDT).
        candle_rows("H4", h4_start - timedelta(hours=1), [observed_sum], pair="AUD_USD")
    elif case == "wrong_pair_h4":
        candle_rows("H4", h4_start, [observed_sum], pair="EUR_USD")
    elif case == "zero_volume_h4":
        candle_rows("H4", h4_start, [0], pair="AUD_USD")
    elif case == "fractional_volume_h4":
        candle_rows("H4", h4_start, [observed_sum + 0.5], pair="AUD_USD")
    else:
        candle_rows("H4", h4_start, [observed_sum], pair="AUD_USD")

    if case == "contradictory_h1_over_gap":
        candle_rows("H1", h4_start, [25], pair="AUD_USD")
    elif case == "incomplete_h1_over_gap":
        candle_rows("H1", h4_start, [25], pair="AUD_USD", complete=False)
    elif case == "contradictory_h1_elsewhere":
        # H1 over active 00:00-01:00 disagrees with M30 sum (100 != 95), indicating error cancellation.
        candle_rows("H1", h4_start + timedelta(hours=3), [95], pair="AUD_USD")
    elif case == "finer_bar_in_gap":
        candle_rows("M5", h4_start, [1], pair="AUD_USD")
    elif case == "window_clipped_start":
        win_start = h4_start + timedelta(minutes=30)
    elif case == "window_clipped_end":
        win_end = h4_start + timedelta(minutes=30 * 6)

    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M30 candle"):
        bt_module.load_price_df_from_db(
            "AUD_USD",
            "M30",
            win_start,
            win_end,
            require_complete_coverage=True,
        )


def test_quiet_proof_rejects_non_dividing_intermediate_bar_inside_m10_gap(candle_rows):
    h4_start = datetime(2023, 1, 1, 22, 0, tzinfo=UTC)
    volumes: list[int | None] = [None] * 6 + [10] * 18
    candle_rows("M10", h4_start, volumes, pair="EUR_USD")
    candle_rows("H4", h4_start, [180], pair="EUR_USD")
    # M15 at 22:00 covers [22:00, 22:15) where zero M10 bars exist -> contradicts quiet gap.
    candle_rows("M15", h4_start, [3], pair="EUR_USD")

    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M10 candle"):
        bt_module.load_price_df_from_db(
            "EUR_USD",
            "M10",
            h4_start,
            h4_start + timedelta(minutes=10 * 23),
            require_complete_coverage=True,
        )


def test_quiet_proof_rejects_left_edge_intermediate_bar_conflict(candle_rows):
    h4_start = datetime(2023, 1, 3, 2, 0, tzinfo=UTC)
    h3_start = datetime(2023, 1, 3, 1, 0, tzinfo=UTC)
    # M30 bars inside H4 [02:00, 06:00): [02:00..04:00) sum to 80, [04:00, 05:00) missing.
    candle_rows("M30", h4_start, [20, 20, 20, 20, None, None, 10, 10], pair="AUD_USD")
    candle_rows("H4", h4_start, [100], pair="AUD_USD")
    # H3 [01:00, 04:00) starts before H4 and ends inside it; volume 50 < 80 observed in [02:00, 04:00).
    candle_rows("H3", h3_start, [50], pair="AUD_USD")

    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M30"):
        bt_module.load_price_df_from_db(
            "AUD_USD",
            "M30",
            h4_start,
            h4_start + timedelta(minutes=30 * 7),
            require_complete_coverage=True,
        )


@pytest.mark.parametrize(
    ("m15_vol", "expected_pass"),
    [(8, False), (3, False), (5, True)],
    ids=["exceeds-overlap", "below-contained", "consistent"],
)
def test_quiet_proof_checks_non_dividing_intermediate_bar_volume(
    candle_rows, m15_vol, expected_pass
):
    h1_start = datetime(2023, 1, 3, 2, 0, tzinfo=UTC)
    # M10 bars in H1 [02:00, 03:00): 02:00 has vol 5, 02:10 is missing, rest have vol 5.
    candle_rows("M10", h1_start, [5, None, 5, 5, 5, 5], pair="EUR_USD")
    candle_rows("H1", h1_start, [25], pair="EUR_USD")
    # M15 [02:00, 02:15) overlaps only observed M10@02:00 (vol 5) and missing M10@02:10.
    candle_rows("M15", h1_start, [m15_vol], pair="EUR_USD")

    if expected_pass:
        df = bt_module.load_price_df_from_db(
            "EUR_USD",
            "M10",
            h1_start,
            h1_start + timedelta(minutes=50),
            require_complete_coverage=True,
        )
        assert len(df) == 5
    else:
        with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M10"):
            bt_module.load_price_df_from_db(
                "EUR_USD",
                "M10",
                h1_start,
                h1_start + timedelta(minutes=50),
                require_complete_coverage=True,
            )


@pytest.mark.parametrize(
    ("h12_vol", "h12_complete", "add_incomplete_outside_h4", "expected_pass"),
    [
        (80, True, False, False),
        (80, True, True, False),
        (250, True, False, True),
        (80, False, False, True),
    ],
    ids=[
        "contradictory-h12",
        "contradictory-h12-with-incomplete-sibling",
        "consistent-h12",
        "incomplete-h12",
    ],
)
def test_quiet_proof_checks_enclosing_wider_parent_contradiction(
    candle_rows, h12_vol, h12_complete, add_incomplete_outside_h4, expected_pass
):
    h12_start = datetime(2023, 1, 2, 22, 0, tzinfo=UTC)
    h4_start = datetime(2023, 1, 3, 2, 0, tzinfo=UTC)
    candle_rows("M30", h4_start, [20, 20, 20, 20, None, None, 10, 10], pair="AUD_USD")
    if add_incomplete_outside_h4:
        candle_rows(
            "M30",
            h4_start + timedelta(hours=4),
            [1],
            pair="AUD_USD",
            complete=False,
        )
    candle_rows("H4", h4_start, [100], pair="AUD_USD")
    candle_rows("H12", h12_start, [h12_vol], pair="AUD_USD", complete=h12_complete)

    window_end = (
        h4_start + timedelta(hours=4)
        if add_incomplete_outside_h4
        else h4_start + timedelta(minutes=30 * 7)
    )
    if expected_pass:
        df = bt_module.load_price_df_from_db(
            "AUD_USD",
            "M30",
            h4_start,
            window_end,
            require_complete_coverage=True,
        )
        assert len(df) == 6
    else:
        with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M30"):
            bt_module.load_price_df_from_db(
                "AUD_USD",
                "M30",
                h4_start,
                window_end,
                require_complete_coverage=True,
            )


def test_complete_coverage_accepts_weekend_closure():
    start = datetime(2025, 6, 13, 20, tzinfo=UTC)
    end = datetime(2025, 6, 15, 21, tzinfo=UTC)
    bt_module._check_candle_coverage(pd.DatetimeIndex([start, end]), "H1", start, end)


def test_complete_coverage_only_exempts_bars_wholly_inside_rollover():
    start = pd.Timestamp("2025-06-16 20:58", tz="UTC")
    reopen = start + timedelta(minutes=7)
    bt_module._check_candle_coverage(
        pd.DatetimeIndex([start, reopen]), "M1", start, reopen
    )

    start = start.floor("10min")
    end = start + timedelta(minutes=20)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing M10"):
        bt_module._check_candle_coverage(
            pd.DatetimeIndex([start, end]), "M10", start, end
        )


@pytest.fixture(params=["2024-12-24", "2024-12-31", "2025-12-24", "2025-12-31"])
def holiday_window(request):
    close = pd.Timestamp(f"{request.param} 22:00:00", tz="UTC")
    return close, close + pd.Timedelta(days=1, minutes=4, seconds=55)


@pytest.mark.parametrize(
    ("granularity", "minutes"),
    [("M1", 1), ("M5", 5), ("M10", 10), ("M30", 30), ("H1", 60)],
)
def test_complete_coverage_accepts_all_aligned_bars_inside_holiday(
    holiday_window, granularity, minutes
):
    close, reopen = holiday_window
    step = pd.Timedelta(minutes=minutes)
    absent = pd.date_range(close, reopen - step, freq=step)
    start, end = close - step, absent[-1] + step
    bt_module._check_candle_coverage(
        pd.DatetimeIndex([start, end]), granularity, start, end
    )


def test_holiday_coverage_requires_whole_bar_inside_closure(holiday_window):
    close, reopen = holiday_window
    tick = pd.Timedelta(microseconds=1)
    minutes = pd.Timedelta(minutes=2)
    assert bt_module._within_fx_closure(close, reopen - tick)
    assert not bt_module._within_fx_closure(close - minutes, close + minutes - tick)
    assert not bt_module._within_fx_closure(reopen - minutes, reopen + minutes - tick)


@pytest.mark.parametrize(
    ("granularity", "step", "offset"),
    [
        ("S5", "5s", "0s"),
        ("M1", "1min", "-55s"),
        ("M5", "5min", "-295s"),
        ("M5", "5min", "5s"),
        ("M30", "30min", "25min5s"),
        ("H1", "1h", "55min5s"),
    ],
)
def test_complete_coverage_rejects_gaps_at_or_after_holiday_reopen(
    holiday_window, granularity, step, offset
):
    _, reopen = holiday_window
    missing = reopen + pd.Timedelta(offset)
    present = missing + pd.Timedelta(step)
    with pytest.raises(
        bt_module.IncompleteCandleWindow, match=f"missing {granularity} candle"
    ):
        bt_module._check_candle_coverage(
            pd.DatetimeIndex([present]), granularity, missing, present
        )


@pytest.mark.parametrize(
    "instant",
    ["2023-12-24 22:00", "2023-12-31 22:00", "2026-12-24 22:00", "2026-12-31 22:00"],
)
def test_complete_coverage_does_not_extrapolate_holiday_eve(instant):
    missing = pd.Timestamp(instant, tz="UTC")
    present = missing + pd.Timedelta(hours=1)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing H1 candle"):
        bt_module._check_candle_coverage(
            pd.DatetimeIndex([present]), "H1", missing, present
        )


def test_complete_coverage_rejects_trading_gap_before_holiday_close(holiday_window):
    close, _ = holiday_window
    missing = close - pd.Timedelta(hours=1)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing H1 candle"):
        bt_module._check_candle_coverage(
            pd.DatetimeIndex([close]), "H1", missing, close
        )


@pytest.mark.parametrize(
    ("granularity", "opens"),
    [
        ("D", ["2025-03-06 22:00", "2025-03-09 21:00", "2025-03-10 21:00"]),
        ("W", ["2025-03-07 22:00", "2025-03-14 21:00", "2025-03-21 21:00"]),
        ("M", ["2025-02-01 22:00", "2025-03-01 22:00", "2025-04-01 21:00"]),
    ],
)
def test_complete_coverage_checks_calendar_aligned_bars(granularity, opens):
    prices = pd.to_datetime(opens, utc=True)
    start, end = prices[0], prices[-1]
    bt_module._check_candle_coverage(prices, granularity, start, end)
    with pytest.raises(
        bt_module.IncompleteCandleWindow, match=f"missing {granularity}"
    ):
        bt_module._check_candle_coverage(prices.delete(1), granularity, start, end)


def test_complete_coverage_uses_local_alignment_across_dst_for_h4():
    prices = pd.to_datetime(["2025-03-09 21:00", "2025-03-10 01:00"], utc=True)
    start = datetime(2025, 3, 7, 18, 30, tzinfo=UTC)
    end = prices[-1]
    bt_module._check_candle_coverage(prices, "H4", start, end)
    with pytest.raises(bt_module.IncompleteCandleWindow, match="missing H4"):
        bt_module._check_candle_coverage(prices[1:], "H4", start, end)


def _write_csv_partition(
    root: str, pair: str, granularity: str, df: pd.DataFrame
) -> None:
    # Partition path: data/raw/<pair>/<granularity>/YYYY-MM/YYYY-MM.csv
    ts = df["time"].iloc[0]
    year = ts.strftime("%Y")
    month = ts.strftime("%m")
    part_dir = os.path.join(root, pair, granularity, f"{year}-{month}")
    os.makedirs(part_dir, exist_ok=True)
    df.to_csv(os.path.join(part_dir, f"{year}-{month}.csv"), index=False)


def _make_sample_df(start: datetime, minutes: int = 120) -> pd.DataFrame:
    times = pd.date_range(start=start, periods=minutes, freq="T", tz="UTC")
    # simple random-walk-ish close series
    close = pd.Series(1.0, index=times).cumprod() * 1.0
    # deterministic prices: slight trend
    close = 1.0 + (pd.RangeIndex(len(times)) * 0.00001)
    df = pd.DataFrame(
        {
            "time": times,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": close.values,
            "volume": 1,
        }
    )
    return df


def test_window_fallback_uses_full_dataset_when_empty_filter():
    with tempfile.TemporaryDirectory() as tmp:
        data_root = tmp
        pair = "TESTUSD"
        gran = "M1"
        # Create data for last 2 hours
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        df = _make_sample_df(now - timedelta(hours=2), minutes=120)
        _write_csv_partition(data_root, pair, gran, df)

        # Request a future-only window which should yield empty, triggering fallback
        start_days = 0  # will generate start=end (no-op), but we pass explicit start/end via run_backtest
        res = run_backtest(
            data_root=data_root,
            pair=pair,
            start_days=1,  # normal flow
            strategy_name="ma",
            strategy_params={"fast": 5, "slow": 10},
            spread_pips=0.0,
            slippage_pips_per_side=0.0,
        )
        assert res["n"] > 0, (
            "Fallback should have used full dataset when filter emptied the slice"
        )


def test_costs_reduce_cagr_vs_no_costs():
    with tempfile.TemporaryDirectory() as tmp:
        data_root = tmp
        pair = "TESTUSD"
        gran = "M1"
        # Create 6 hours of synthetic data
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        df = _make_sample_df(now - timedelta(hours=6), minutes=360)
        _write_csv_partition(data_root, pair, gran, df)

        # No costs
        no_cost = run_backtest(
            data_root=data_root,
            pair=pair,
            start_days=1,
            strategy_name="ma",
            strategy_params={"fast": 5, "slow": 10},
            spread_pips=0.0,
            slippage_pips_per_side=0.0,
        )
        # With significant costs
        with_cost = run_backtest(
            data_root=data_root,
            pair=pair,
            start_days=1,
            strategy_name="ma",
            strategy_params={"fast": 5, "slow": 10},
            spread_pips=2.0,
            slippage_pips_per_side=2.0,
        )

        assert with_cost["n"] == no_cost["n"]
        assert with_cost["metrics"]["cagr"] <= no_cost["metrics"]["cagr"], (
            "Costs should not improve CAGR"
        )


@pytest.mark.parametrize(
    ("direction", "reason", "order_level", "extreme"),
    [
        ("long", "stop", 99.90, "low"),
        ("long", "target", 100.20, "high"),
        ("short", "stop", 100.10, "high"),
        ("short", "target", 99.80, "low"),
    ],
    ids=["long-stop", "long-target", "short-stop", "short-target"],
)
@pytest.mark.parametrize("gap_open", [False, True], ids=["wick-touch", "open-touch"])
def test_dsl_wick_exit_uses_half_the_pair_spread(
    monkeypatch, direction, reason, order_level, extreme, gap_open
):
    entry_price = 100.0
    spread_pips = 4.0
    trigger = order_level + (0.02 if direction == "long" else -0.02)
    times = pd.date_range("2026-01-01", periods=4, freq="min", tz="UTC")
    df = pd.DataFrame(
        {col: entry_price for col in ("open", "high", "low", "close")},
        index=times,
    )
    df["volume"] = 1
    df.loc[times[2], extreme] = trigger + (0.01 if extreme == "low" else -0.01)
    df.loc[times[3], extreme] = trigger
    if gap_open:
        df.loc[times[3], "open"] = trigger

    spec = StrategySpec(
        entry=EntryConditions(
            **{direction: Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=0)}
        ),
        exit=ExitRules(
            stop_pips=10, target_pips=20, max_hold_bars=240, eval_mode="wick"
        ),
        size=SizeRules(risk_pct=0.005),
    )
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: df)
    monkeypatch.setattr(bt_module, "_lookup_typical_spread", lambda _: spread_pips)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))

    result = bt_module.run_backtest_from_db(
        instrument="USD_JPY",
        strategy_name="dsl",
        strategy_params={"spec": spec},
        capture_signals=True,
    )

    (trade,) = result["trades"]
    assert trade["entry_timestamp"] == times[1].isoformat()
    assert trade["exit_timestamp"] == times[3].isoformat()
    assert trade["exit_reason"] == reason
    assert trade["exit_price"] == pytest.approx(trigger if gap_open else order_level)
    assert trade["spread_cost_pips"] == spread_pips
    assert trade["net_pips"] == pytest.approx(trade["pips"] - spread_pips)


@pytest.mark.parametrize(
    (
        "side",
        "eval_mode",
        "bar_open",
        "expected_fill",
        "min_hold",
        "rate_limit",
        "start",
        "shock_bar",
    ),
    [
        (1, "close", 1.10, 1.08, 3, 60, "12:00", 2),
        (-1, "wick", 1.10, 1.12, 3, 60, "12:00", 2),
        (1, "wick", 1.07, 1.07, 3, 1, "12:00", 2),
        (-1, "close", 1.13, 1.13, 3, 1, "12:00", 2),
        (1, "wick", 1.10, 1.098, 1, 60, "12:00", 2),
        (1, "close", 1.10, 1.08, 1, 60, "12:00", 2),
        (1, "close", 1.10, 1.08, 3, 60, "12:00", 5),
        (1, "wick", 1.10, 1.098, 3, 60, "12:00", 5),
        (1, "wick", 1.10, 1.098, 0, 60, "12:00", 2),
        (1, "close", 1.10, 1.08, 3, 60, "20:58", 2),
    ],
    ids=[
        "long-touch",
        "short-touch",
        "long-gap",
        "short-gap",
        "wick-boundary",
        "close-boundary",
        "close-after-hold",
        "wick-after-hold",
        "no-min-hold",
        "touch-at-rollover",
    ],
)
def test_backtest_min_hold_protective_fill(
    monkeypatch,
    side,
    eval_mode,
    bar_open,
    expected_fill,
    min_hold,
    rate_limit,
    start,
    shock_bar,
):
    index = pd.date_range(f"2026-06-10 {start}", periods=9, freq="min", tz="UTC")
    entry = 1.10
    shock = entry - side * 0.04
    ohlc = ["open", "high", "low", "close"]
    candles = pd.DataFrame(entry, index=index, columns=ohlc)
    candles.loc[index[0], ohlc] = 1.11
    candles.loc[index[shock_bar], ohlc] = [
        bar_open,
        max(entry, shock),
        min(entry, shock),
        entry,
    ]
    candles["volume"] = 1
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (-0.0365, 0.0))
    if not min_hold:

        def unexpected_hold_execution(*args, **kwargs):
            pytest.fail("zero minimum hold must stay on the original backtest path")

        monkeypatch.setattr(
            bt_module, "_MinimumHoldExecution", unexpected_hold_execution
        )
    condition = Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=1.105)
    spec = StrategySpec(
        entry=EntryConditions(**{"long" if side == 1 else "short": condition}),
        exit=ExitRules(
            stop_pips=20,
            target_pips=40,
            min_hold_bars=min_hold,
            max_hold_bars=7,
            eval_mode=eval_mode,
        ),
        size=SizeRules(risk_pct=0.005),
    )
    result = bt_module.run_backtest_from_db(
        instrument="EUR_USD",
        strategy_name="dsl",
        strategy_params={"spec": spec},
        capture_signals=True,
        spread_pips=0.0,
        max_trades_per_hour=rate_limit,
    )

    (trade,) = result["trades"]
    assert trade["exit_timestamp"] == index[shock_bar].isoformat()
    assert trade["exit_price"] == pytest.approx(expected_fill)
    assert trade["exit_reason"] == (
        "stop" if expected_fill == 1.098 else "catastrophic_stop"
    )
    if trade["exit_reason"] == "catastrophic_stop":
        _, exit_signal = result["signals"]
        assert exit_signal["exit_reason"] == "catastrophic_stop"
        assert exit_signal["price"] == pytest.approx(expected_fill)

    units = 25_000
    loss = abs(expected_fill - entry) * units
    assert trade["position_size"] == units
    assert trade["gross_pnl_dollars"] == pytest.approx(-loss)
    swap_cost = entry * units * 0.0001 if start == "20:58" else 0.0
    assert trade["swap_cost_dollars"] == pytest.approx(swap_cost)
    assert result["metrics"]["total_return"] == pytest.approx(
        -(loss + swap_cost) / 10_000
    )
    if trade["exit_reason"] == "catastrophic_stop":
        assert (
            result["metrics"]["max_drawdown"]
            <= -abs(expected_fill - entry) / entry + 1e-9
        )
    if min_hold:
        summary = bt_module.run_backtest_from_db(
            instrument="EUR_USD",
            strategy_name="dsl",
            strategy_params={"spec": spec},
            spread_pips=0.0,
            max_trades_per_hour=rate_limit,
        )["metrics"]
        assert summary["n_trades"] == 1


@pytest.mark.parametrize(
    (
        "switch",
        "min_hold",
        "shock_open",
        "shock_low",
        "spread",
        "current",
        "historical",
    ),
    [
        # Before e1f0b30 a wick during the hold did not stop the trade.
        (
            "catastrophic_min_hold",
            3,
            1.1000,
            1.0600,
            0.0,
            (2, "catastrophic_stop", 1.0800),
            (6, "max_hold", 1.1000),
        ),
        # Before d755622 a gap through the stop filled at the order level.
        (
            "wick_gap_fills",
            0,
            1.0950,
            1.0940,
            0.0,
            (2, "stop", 1.0950),
            (2, "stop", 1.0980),
        ),
        # Before fda3808 a 1.0981 low did not touch a 1.0980 stop.
        (
            "wick_spread_triggers",
            0,
            1.1000,
            1.0981,
            4.0,
            (2, "stop", 1.0980),
            (6, "max_hold", 1.1000),
        ),
    ],
)
def test_replay_switch_restores_historical_execution(
    monkeypatch, switch, min_hold, shock_open, shock_low, spread, current, historical
):
    times = pd.date_range("2026-06-10 12:00", periods=8, freq="min", tz="UTC")
    ohlc = ["open", "high", "low", "close"]
    candles = pd.DataFrame(1.10, index=times, columns=ohlc)
    candles.loc[times[0], ohlc] = 1.11
    candles.loc[times[2], ohlc] = [shock_open, 1.10, shock_low, 1.10]
    candles["volume"] = 1
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=1.105)
        ),
        exit=ExitRules(
            stop_pips=20,
            target_pips=40,
            min_hold_bars=min_hold,
            max_hold_bars=5,
            eval_mode="wick",
        ),
        size=SizeRules(risk_pct=0.005),
    )
    for switches, (exit_bar, reason, price) in [
        ({}, current),
        ({switch: False}, historical),
    ]:
        result = bt_module.run_backtest_from_db(
            instrument="EUR_USD",
            strategy_name="dsl",
            strategy_params={"spec": spec},
            capture_signals=True,
            spread_pips=spread,
            **switches,
        )
        (trade,) = result["trades"]
        assert trade["entry_timestamp"] == times[1].isoformat()
        assert trade["exit_timestamp"] == times[exit_bar].isoformat()
        assert trade["exit_reason"] == reason
        assert trade["exit_price"] == pytest.approx(price)
        assert trade["spread_cost_pips"] == spread


def test_replay_gap_switch_rejects_non_dsl_strategy(monkeypatch):
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: pd.DataFrame())
    with pytest.raises(ValueError, match="wick_gap_fills=False applies only to DSL"):
        bt_module.run_backtest_from_db(
            instrument="EUR_USD",
            strategy_name="ma",
            spread_pips=0.0,
            wick_gap_fills=False,
        )


@pytest.mark.parametrize("instrument", ["EUR_GBP", "EURGBP"])
def test_cross_pair_without_usd_value_uses_legacy_stop(monkeypatch, instrument):
    index = pd.date_range("2026-06-10 12:00", periods=5, freq="min", tz="UTC")
    candles = pd.DataFrame(
        {
            "open": [1.09, 1.10, 1.10, 1.10, 1.10],
            "high": [1.09, 1.10, 1.10, 1.10, 1.10],
            "low": [1.09, 1.10, 1.087, 1.10, 1.10],
            "close": [1.09, 1.10, 1.10, 1.10, 1.10],
            "volume": 1,
        },
        index=index,
    )
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "load_price_df", lambda *_, **__: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=IndicatorCall(ind="close"), cmp="<", rhs=1.095)
        ),
        exit=ExitRules(stop_pips=40, target_pips=60, min_hold_bars=3, max_hold_bars=8),
        size=SizeRules(risk_pct=0.005),
    )
    kwargs = dict(strategy_name="dsl", strategy_params={"spec": spec}, spread_pips=0.0)
    result = (
        bt_module.run_backtest_from_db(instrument, **kwargs)
        if "_" in instrument
        else bt_module.run_backtest(".", instrument, **kwargs)
    )
    assert result["metrics"]["n_trades"] == 1
    assert result["metrics"]["max_drawdown"] == pytest.approx(-0.012 / 1.10)


@pytest.mark.parametrize("daily_loss_threshold", [1.0, 0.02], ids=["compound", "halt"])
def test_min_hold_stop_uses_realized_balance_after_a_gap(
    monkeypatch, daily_loss_threshold
):
    index = pd.date_range("2026-06-10 12:00", periods=7, freq="h", tz="UTC")
    candles = pd.DataFrame(
        {
            "open": [1.11, 1.10, 1.07, 1.10, 1.10, 1.10, 1.10],
            "high": [1.11, 1.10, 1.10, 1.11, 1.10, 1.10, 1.10],
            "low": [1.11, 1.10, 1.07, 1.10, 1.10, 1.076, 1.10],
            "close": [1.11, 1.10, 1.10, 1.11, 1.10, 1.10, 1.10],
            "volume": 1,
        },
        index=index,
    )
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))
    condition = Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=1.105)
    spec = StrategySpec(
        entry=EntryConditions(long=condition),
        exit=ExitRules(stop_pips=20, target_pips=40, min_hold_bars=3, max_hold_bars=4),
        size=SizeRules(risk_pct=0.005),
    )
    result = bt_module.run_backtest_from_db(
        instrument="EUR_USD",
        strategy_name="dsl",
        strategy_params={"spec": spec},
        capture_signals=True,
        spread_pips=0,
        account_balance=1.0,
        daily_loss_threshold=daily_loss_threshold,
    )

    if daily_loss_threshold == 0.02:
        assert len(result["trades"]) == 1
        assert result["policy"]["halted_days"] == 1
        return

    first, second = result["trades"]
    assert first["exit_price"] == 1.07
    assert first["position_size"] == second["position_size"] == 2
    assert first["balance_after"] == pytest.approx(0.94)
    assert second["exit_timestamp"] == index[5].isoformat()
    assert second["exit_price"] == pytest.approx(1.10 - 235 * 0.0001)


def test_catastrophic_halt_does_not_carry_rejected_entries_into_next_day(monkeypatch):
    index = pd.date_range("2026-06-10 23:55", periods=12, freq="min", tz="UTC")
    close = [
        1.11,
        1.10,
        1.10,
        1.11,
        1.10,
        1.10,
        1.10,
        1.11,
        1.10,
        1.099,
        1.097,
        1.097,
    ]
    candles = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1},
        index=index,
    )
    candles.loc[index[2], ["open", "low"]] = 1.07
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (None, None))
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=1.105)
        ),
        exit=ExitRules(stop_pips=20, target_pips=40, min_hold_bars=3, max_hold_bars=8),
        size=SizeRules(risk_pct=0.005),
    )
    result = bt_module.run_backtest_from_db(
        instrument="EUR_USD",
        strategy_name="dsl",
        strategy_params={"spec": spec},
        capture_signals=True,
        spread_pips=0.0,
        max_trades_per_hour=4,
    )

    assert result["trades"][0]["exit_reason"] == "catastrophic_stop"
    assert result["policy"]["halted_days"] == 1
    assert result["policy"]["trades_blocked"] == 0
    entries = [
        signal["timestamp"]
        for signal in result["signals"]
        if signal["signal_type"] == "entry_long"
    ]
    assert entries == [index[1].isoformat(), index[8].isoformat()]
    assert result["trades"][1]["exit_timestamp"] == index[11].isoformat()
    assert result["trades"][1]["exit_reason"] == "stop"


@pytest.fixture
def backtest_usd_jpy_entries(monkeypatch):
    def run(prices, balance, min_hold, *, spread=0.0, rate_limit=60):
        index = pd.date_range("2026-01-01", periods=len(prices), freq="min", tz="UTC")
        candles = pd.DataFrame(
            {col: prices for col in ("open", "high", "low", "close")}, index=index
        )
        monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
        monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))
        spec = StrategySpec(
            entry=EntryConditions(
                long=Comparison(lhs=IndicatorCall(ind="close"), cmp="<", rhs=151)
            ),
            exit=ExitRules(
                stop_pips=9,
                target_pips=40,
                min_hold_bars=min_hold,
                max_hold_bars=10,
                eval_mode="wick",
            ),
            size=SizeRules(risk_pct=0.0066),
        )
        result = bt_module.run_backtest_from_db(
            instrument="USD_JPY",
            strategy_name="dsl",
            strategy_params={"spec": spec},
            capture_signals=True,
            spread_pips=spread,
            account_balance=balance,
            max_trades_per_hour=rate_limit,
        )
        return index, result

    return run


@pytest.mark.parametrize("min_hold", [3, 0], ids=["min-hold", "no-min-hold"])
def test_unfunded_entry_gate_is_only_used_with_minimum_hold(
    backtest_usd_jpy_entries, min_hold
):
    # The 9-pip DSL stop budgets 0.99 units at 150 and 1.0098 at 153.
    index, result = backtest_usd_jpy_entries(
        [150, 150, 153, 153, 153, 152.8], 0.09, min_hold, rate_limit=2
    )

    (trade,) = result["trades"]
    assert trade["entry_timestamp"] == index[2 if min_hold else 1].isoformat()
    assert trade["exit_timestamp"] == index[5 if min_hold else 2].isoformat()
    assert trade["position_size"] == 1
    if min_hold:
        assert result["policy"]["trades_blocked"] == 0


def test_dsl_rejects_unfunded_entry_using_balance_after_realized_loss(
    backtest_usd_jpy_entries,
):
    # At the starting balance, 150 would fund one unit. The first trade's
    # 20-pip loss and 1-pip spread leave enough only at 153.
    index, result = backtest_usd_jpy_entries(
        [150, 153, 153, 153, 152.8, 150, 150, 153, 153, 153, 152.8],
        0.091,
        3,
        spread=1.0,
    )

    first, second = result["trades"]
    assert first["entry_timestamp"] == index[1].isoformat()
    assert first["exit_timestamp"] == index[4].isoformat()
    assert first["balance_after"] == pytest.approx(0.091 - 0.21 / 153)
    assert second["entry_timestamp"] == index[7].isoformat()
    assert second["position_size"] == 1


@pytest.mark.parametrize(
    "scenario", ["normal", "daily-halt", "daily-halt-with-legacy-reentry"]
)
def test_compare_minimum_hold_with_batch_path_without_broker_stop(
    monkeypatch, scenario
):
    halt = scenario != "normal"
    stale_reentry = scenario == "daily-halt-with-legacy-reentry"
    start = "2026-06-10 23:56" if stale_reentry else "2026-06-10 23:55"
    index = pd.date_range(start, periods=11, freq="min", tz="UTC")
    close = [
        1.106,
        1.105,
        1.105,
        1.103,
        1.105 if stale_reentry else 1.102,
        1.105,
        1.106,
        1.105,
        1.105,
        1.105,
        1.111,
    ]
    candles = pd.DataFrame(
        {col: close for col in ("open", "high", "low", "close")}, index=index
    )
    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: candles)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=1.105)
        ),
        exit=ExitRules(stop_pips=20, target_pips=40, min_hold_bars=3, max_hold_bars=8),
        size=SizeRules(risk_pct=0.005),
    )
    returns = []
    summarize = bt_module.summarize

    def capture_returns(rets, *args, **kwargs):
        returns.append(rets.copy())
        return summarize(rets, *args, **kwargs)

    def legacy_signals(strategy, df, instrument, policy, *args):
        result = apply_policies(strategy.generate_signals(df), df["close"], policy)
        signals = result.adjusted_signals
        rets = bt_module.compute_returns(df["close"]) * signals
        swap = bt_module.compute_swap_returns(df, signals, 0.0, 0.0)
        return result, rets, swap, None

    kwargs = dict(
        instrument="EUR_USD",
        strategy_name="dsl",
        strategy_params={"spec": spec},
        capture_signals=True,
        spread_pips=0.7,
        daily_loss_threshold=0.001 if halt else 1.0,
    )
    monkeypatch.setattr(bt_module, "summarize", capture_returns)
    actual = bt_module.run_backtest_from_db(**kwargs)
    monkeypatch.setattr(bt_module, "_simulate_signals", legacy_signals)
    legacy = bt_module.run_backtest_from_db(**kwargs)

    assert actual["policy"]["halted_days"] == int(halt)
    assert [trade["exit_reason"] for trade in actual["trades"]] == [
        None if halt else "stop",
        "target",
    ]
    if stale_reentry:
        # The batch policy masks a halted trade without resetting its hold.
        assert legacy["trades"][1]["entry_timestamp"] == index[4].isoformat()
        assert actual["trades"][1]["entry_timestamp"] == index[7].isoformat()
        assert not returns[0].equals(returns[1])
        return
    for key in ("signals", "trades", "metrics", "policy"):
        assert actual[key] == legacy[key]
    actual_returns, legacy_returns = returns
    pd.testing.assert_series_equal(actual_returns, legacy_returns, check_exact=True)


def test_reuse_candles_loads_each_window_once(monkeypatch):
    """AFX-153: the robustness check backtests many variants of one
    strategy on the same OOS folds; inside `reuse_candles` each window
    is read from the database once."""
    times = pd.date_range("2026-01-01", periods=50, freq="min", tz="UTC")
    df = pd.DataFrame(
        {col: 1.1 for col in ("open", "high", "low", "close")}, index=times
    )
    df["volume"] = 1
    loads: list[tuple] = []

    def load(**kwargs):
        loads.append((kwargs["start"], kwargs["end"]))
        return df

    monkeypatch.setattr(bt_module, "load_price_df_from_db", load)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _: (0.0, 0.0))
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(lhs=IndicatorCall(ind="close"), cmp=">", rhs=0)
        ),
        exit=ExitRules(stop_pips=10, target_pips=20, max_hold_bars=240),
        size=SizeRules(risk_pct=0.005),
    )
    window_a = (times[0].to_pydatetime(), times[20].to_pydatetime())
    window_b = (times[21].to_pydatetime(), times[49].to_pydatetime())

    def backtest(window):
        return bt_module.run_backtest_from_db(
            instrument="EUR_USD",
            start=window[0],
            end=window[1],
            strategy_name="dsl",
            strategy_params={"spec": spec},
            spread_pips=0.5,
        )

    with bt_module.reuse_candles():
        for _ in range(3):
            backtest(window_a)
            backtest(window_b)
    assert loads == [window_a, window_b]

    backtest(window_a)  # outside the block, every call reads again
    assert loads == [window_a, window_b, window_a]


# ─────────────────────────────────────────────────────────────────────────
# Compounded sizing: a DSL strategy's position size on each new trade is
# computed against the running balance (starting + realised P&L), not the
# static starting capital. These tests verify that contract directly.
# ─────────────────────────────────────────────────────────────────────────


def _staircase_close_series(
    bars_per_leg: int,
    n_legs: int,
    leg_pct: float,
    start_price: float = 1.0000,
    freq: str = "T",
) -> pd.DataFrame:
    """Build an EUR_USD-shaped DataFrame whose close climbs `leg_pct` per
    leg over `bars_per_leg` bars, then flips direction. Designed so a
    long-on-up / short-on-down strategy wins every trade by a known
    amount, making compounding observable trade-over-trade."""
    times = pd.date_range(
        start=datetime(2026, 1, 1, tzinfo=UTC),
        periods=bars_per_leg * n_legs + 1,
        freq=freq,
        tz="UTC",
    )
    closes = [start_price]
    direction = 1
    for _ in range(n_legs):
        for _ in range(bars_per_leg):
            closes.append(closes[-1] * (1.0 + direction * leg_pct / bars_per_leg))
        direction *= -1
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": 1,
        },
        index=times,
    )


def test_dsl_compounding_grows_position_size_after_wins(monkeypatch):
    """After a sequence of winning trades, the position size on trade N
    must exceed the position size on trade 1 (compounding has occurred)."""
    from agentfx.core.dsl.grammar import (
        Comparison,
        EntryConditions,
        ExitRules,
        IndicatorCall,
        SizeRules,
        StrategySpec,
    )
    from agentfx.services import backtest as bt_module

    # 4 alternating legs of ±0.5% → 4 closed trades, each winning
    # ~50 pips before costs. Plenty of room above the 400-pip stop for
    # the trade not to be killed by the exit rules.
    df = _staircase_close_series(bars_per_leg=120, n_legs=4, leg_pct=0.005)

    # Spec: long if SMA(2) > SMA(10), short if SMA(2) < SMA(10).
    # Permissive exits (large stop/target/max_hold) so trades only close
    # via opposite_signal flips → one closed trade per leg flip.
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(
                lhs=IndicatorCall(ind="sma", args=[2]),
                cmp=">",
                rhs=IndicatorCall(ind="sma", args=[10]),
            ),
            short=Comparison(
                lhs=IndicatorCall(ind="sma", args=[2]),
                cmp="<",
                rhs=IndicatorCall(ind="sma", args=[10]),
            ),
        ),
        exit=ExitRules(
            stop_pips=400,
            target_pips=800,
            max_hold_bars=2880,
            opposite_signal=True,
        ),
        size=SizeRules(risk_pct=0.005),
    )

    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: df)
    monkeypatch.setattr(bt_module, "_lookup_typical_spread", lambda _i: 0.0)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _i: (0.0, 0.0))

    result = bt_module.run_backtest_from_db(
        instrument="EUR_USD",
        granularity="M1",
        start=None,
        end=None,
        strategy_name="dsl",
        strategy_params={"spec": spec.model_dump(mode="json")},
        slippage_pips_per_side=0.0,
        capture_signals=True,
        account_balance=10_000.0,
        leverage=30,
    )

    trades = result["trades"]
    sizing = result["sizing"]
    winners = [t for t in trades if t["net_pnl_dollars"] > 0]
    assert len(winners) >= 2, (
        f"Test requires at least 2 winning trades for compounding to be "
        f"observable; got {len(winners)} winners out of {len(trades)} trades"
    )

    # The defining check: a later winning trade must size larger than an
    # earlier winning trade, because the running balance grew between them.
    assert winners[-1]["position_size"] > winners[0]["position_size"], (
        f"Compounding broken: first winner sized {winners[0]['position_size']}, "
        f"last winner sized {winners[-1]['position_size']} — should be strictly "
        f"larger after intervening wins."
    )

    # And the sizing block must reflect the realised growth.
    assert sizing["starting_balance"] == 10_000.0
    assert sizing["ending_balance"] > sizing["starting_balance"], (
        "Ending balance must exceed starting balance after net-positive run"
    )
    assert sizing["peak_balance"] >= sizing["ending_balance"], (
        "Peak balance must be >= ending balance by definition"
    )
    assert sizing["compounded"] is True


def test_dsl_compounding_shrinks_position_size_after_losses(monkeypatch):
    """The symmetric case: after net losses the running balance shrinks,
    so subsequent position sizes must shrink too."""
    from agentfx.core.dsl.grammar import (
        Comparison,
        EntryConditions,
        ExitRules,
        IndicatorCall,
        SizeRules,
        StrategySpec,
    )
    from agentfx.services import backtest as bt_module

    df = _staircase_close_series(bars_per_leg=120, n_legs=4, leg_pct=0.005)

    # Inverted spec: long when fast SMA is BELOW slow (mean-reversion sign),
    # short when above. On a staircase trend, this loses every trade.
    spec = StrategySpec(
        entry=EntryConditions(
            long=Comparison(
                lhs=IndicatorCall(ind="sma", args=[2]),
                cmp="<",
                rhs=IndicatorCall(ind="sma", args=[10]),
            ),
            short=Comparison(
                lhs=IndicatorCall(ind="sma", args=[2]),
                cmp=">",
                rhs=IndicatorCall(ind="sma", args=[10]),
            ),
        ),
        exit=ExitRules(
            stop_pips=400,
            target_pips=800,
            max_hold_bars=2880,
            opposite_signal=True,
        ),
        size=SizeRules(risk_pct=0.005),
    )

    monkeypatch.setattr(bt_module, "load_price_df_from_db", lambda **_: df)
    monkeypatch.setattr(bt_module, "_lookup_typical_spread", lambda _i: 0.0)
    monkeypatch.setattr(bt_module, "_lookup_financing_rates", lambda _i: (0.0, 0.0))

    result = bt_module.run_backtest_from_db(
        instrument="EUR_USD",
        granularity="M1",
        start=None,
        end=None,
        strategy_name="dsl",
        strategy_params={"spec": spec.model_dump(mode="json")},
        slippage_pips_per_side=0.0,
        capture_signals=True,
        account_balance=10_000.0,
        leverage=30,
    )

    trades = result["trades"]
    sizing = result["sizing"]
    losers = [t for t in trades if t["net_pnl_dollars"] < 0]
    assert len(losers) >= 2, "Need at least 2 losing trades to test shrinkage"

    # First losing trade should size larger than the last losing trade —
    # the balance went down between them.
    assert losers[-1]["position_size"] <= losers[0]["position_size"], (
        f"Compounding-down broken: first loser sized {losers[0]['position_size']}, "
        f"last loser sized {losers[-1]['position_size']} — should be <= after losses."
    )
    assert sizing["ending_balance"] < sizing["starting_balance"]
