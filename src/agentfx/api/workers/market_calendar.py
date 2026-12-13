"""
Forex market calendar for closure detection.

Loads market closure configuration from YAML and provides functions to check
if a time period falls within a known market closure (weekend, holiday, or
low-liquidity period).

Configuration file: config/forex_calendar.yaml
Source: SIFMA Holiday Schedule (https://www.sifma.org/resources/guides-playbooks/holiday-schedule)
"""

import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

logger = logging.getLogger(__name__)

# The FX week closes Friday and reopens Sunday at 17:00 New York time
# (22:00Z in winter, 21:00Z in summer).
NEW_YORK = ZoneInfo("America/New_York")
FX_ROLLOVER_NY = time(17, 0)

# Singleton calendar cache
_calendar: dict[str, Any] | None = None


def load_calendar(path: Path | None = None) -> dict[str, Any]:
    """
    Load forex calendar from YAML file.

    Uses singleton pattern - loads once and caches for performance.

    Args:
        path: Optional custom path to calendar YAML file.
              Defaults to config/forex_calendar.yaml at project root.

    Returns:
        Dictionary with calendar configuration.

    Raises:
        FileNotFoundError: If calendar file doesn't exist.
    """
    global _calendar

    if _calendar is not None:
        return _calendar

    if path is None:
        # Navigate from this file to project root/config/forex_calendar.yaml
        # This file is at: src/agentfx/api/workers/market_calendar.py
        # Config is at: config/forex_calendar.yaml
        this_dir = Path(__file__).parent
        path = this_dir.parent.parent.parent.parent / "config" / "forex_calendar.yaml"

    if not path.exists():
        raise FileNotFoundError(f"Forex calendar not found at {path}")

    with open(path) as f:
        _calendar = yaml.safe_load(f)

    logger.debug(f"Loaded forex calendar from {path}")
    return _calendar


def reset_calendar() -> None:
    """Reset the calendar cache. Useful for testing."""
    global _calendar
    _calendar = None
    holiday_closures.cache_clear()


def _holiday_bound(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected a quoted New York date and time")
    local = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NEW_YORK)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError(f"Ambiguous or nonexistent New York time: {value}")
    return local.astimezone(UTC)


@cache
def holiday_closures() -> tuple[tuple[datetime, datetime], ...]:
    """Return the configured half-open holiday closure windows in UTC."""
    entries = load_calendar().get("holiday_closures", [])
    if not isinstance(entries, list):
        raise ValueError("holiday_closures must be a list")

    windows = []
    for index, entry in enumerate(entries):
        try:
            if not isinstance(entry, dict):
                raise ValueError("Expected a mapping with start and end")
            start, end = (_holiday_bound(entry.get(key)) for key in ("start", "end"))
            if start >= end:
                raise ValueError("Start must precede end")
        except ValueError as exc:
            raise ValueError(f"Invalid holiday_closures[{index}]: {exc}") from exc
        windows.append((start, end))
    return tuple(sorted(windows))


def is_holiday(d: date) -> bool:
    """
    Check if a date is a forex market holiday (full closure).

    Args:
        d: Date to check.

    Returns:
        True if the date is a market holiday.
    """
    cal = load_calendar()
    holidays = cal.get("holidays", {})
    year_holidays = holidays.get(d.year, [])
    date_str = d.strftime("%m-%d")
    return date_str in year_holidays


def is_early_close(d: date) -> bool:
    """
    Check if a date is an early close day (reduced liquidity expected).

    Args:
        d: Date to check.

    Returns:
        True if the date is an early close day.
    """
    cal = load_calendar()
    early_closes = cal.get("early_closes", {})
    year_early_closes = early_closes.get(d.year, [])
    date_str = d.strftime("%m-%d")
    return date_str in year_early_closes


def weekend_closures(
    start: datetime, end: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """Yield weekly closure windows overlapping the half-open UTC range."""
    if start >= end:
        return
    local_start = start.astimezone(NEW_YORK)
    friday = local_start.date() - timedelta(days=(local_start.weekday() - 4) % 7)
    while True:
        close = datetime.combine(friday, FX_ROLLOVER_NY, NEW_YORK).astimezone(UTC)
        if close >= end:
            return
        reopen = datetime.combine(
            friday + timedelta(days=2), FX_ROLLOVER_NY, NEW_YORK
        ).astimezone(UTC)
        if reopen > start:
            yield close, reopen
        friday += timedelta(days=7)


def _spans_weekend(gap_start: datetime, gap_end: datetime) -> bool:
    """
    Check if a gap spans the forex market weekend closure.

    Forex markets close Friday around 5 PM ET and reopen Sunday around 5 PM ET.
    This is approximately 48 hours for intraday candles, or 72 hours for daily.

    Args:
        gap_start: Start of the gap (last candle before gap).
        gap_end: End of the gap (first candle after gap).

    Returns:
        True if the gap spans a weekend closure.
    """
    # Ensure timezone awareness
    if gap_start.tzinfo is None:
        gap_start = gap_start.replace(tzinfo=UTC)
    if gap_end.tzinfo is None:
        gap_end = gap_end.replace(tzinfo=UTC)

    gap_hours = (gap_end - gap_start).total_seconds() / 3600

    # Weekend gaps are typically 44-80 hours (48 hours nominal, with tolerance)
    # Daily candles can have 72-hour gaps (Friday to Monday)
    if not (44 <= gap_hours <= 80):
        return False

    start_weekday = gap_start.weekday()
    end_weekday = gap_end.weekday()

    # Gap should start around Friday (4) or Saturday (5)
    # Include Thursday (3) for timezone edge cases (+11 hours Friday = Thursday UTC)
    # Gap should end around Sunday (6), Monday (0), or Tuesday (1)
    # Include Tuesday for gaps that end later due to timezone
    if not (start_weekday in (3, 4, 5) and end_weekday in (6, 0, 1)):
        return False

    # Verify gap_end is near the expected market reopen (~22:00 UTC Sunday)
    # Allow UTC hours 19-01 to cover DST shifts and daily candle boundaries.
    # This prevents gaps like Fri 22:00 → Mon 04:00 (54h) from being classified
    # as weekends when Monday morning trading data is actually missing.
    gap_end_utc = gap_end.astimezone(UTC)
    gap_end_hour = gap_end_utc.hour
    if not (gap_end_hour >= 19 or gap_end_hour <= 1):
        return False

    return True


def _spans_extended_closure(gap_start: datetime, gap_end: datetime) -> tuple[bool, str]:
    """
    Check if a gap spans a known extended market closure period.

    Extended closures are multi-day periods around holidays (e.g., Christmas week,
    New Year week) where the market is effectively closed for longer than a
    single holiday. Defined in forex_calendar.yaml 'extended_closures' section.

    Args:
        gap_start: Start of the gap (last candle before gap).
        gap_end: End of the gap (first candle after gap).

    Returns:
        Tuple of (is_closure, reason):
        - (True, "extended_closure:2024-12-23/2024-12-27")
        - (False, "")
    """
    cal = load_calendar()
    extended = cal.get("extended_closures", {})

    if not extended:
        return False, ""

    # Ensure timezone awareness
    if gap_start.tzinfo is None:
        gap_start = gap_start.replace(tzinfo=UTC)
    if gap_end.tzinfo is None:
        gap_end = gap_end.replace(tzinfo=UTC)

    gap_hours = (gap_end - gap_start).total_seconds() / 3600

    # Extended closures are typically 2-7 days (48-168 hours)
    if gap_hours < 24 or gap_hours > 240:
        return False, ""

    # Check closures for the year(s) spanned by the gap
    years_to_check = {gap_start.year}
    if gap_end.year != gap_start.year:
        years_to_check.add(gap_end.year)

    for year in years_to_check:
        year_closures = extended.get(year, [])
        for closure in year_closures:
            closure_start_str = closure["start"]
            closure_end_str = closure["end"]

            cs_month, cs_day = map(int, closure_start_str.split("-"))
            ce_month, ce_day = map(int, closure_end_str.split("-"))

            # Handle year-crossing closures (e.g., Dec 30 → Jan 2)
            cs_year = year
            ce_year = year
            if ce_month < cs_month:
                ce_year = year + 1

            closure_start_date = date(cs_year, cs_month, cs_day)
            closure_end_date = date(ce_year, ce_month, ce_day)

            # ±1 day tolerance on boundaries for timezone effects
            start_ok = (
                closure_start_date - timedelta(days=1)
                <= gap_start.date()
                <= closure_start_date + timedelta(days=1)
            )
            end_ok = (
                closure_end_date - timedelta(days=1)
                <= gap_end.date()
                <= closure_end_date + timedelta(days=1)
            )

            if start_ok and end_ok:
                return True, (
                    f"extended_closure:"
                    f"{closure_start_date.isoformat()}/{closure_end_date.isoformat()}"
                )

    return False, ""


def _is_low_liquidity_period(gap_start: datetime, gap_end: datetime) -> bool:
    """
    Check if a gap falls within known low-liquidity hours.

    OANDA data shows 10-14% of M1 bars missing during 22:00-07:00 UTC.
    This is expected behavior, not a bug.

    Args:
        gap_start: Start of the gap.
        gap_end: End of the gap.

    Returns:
        True if the gap falls within low-liquidity hours.
    """
    cal = load_calendar()
    low_liq = cal.get("low_liquidity_hours_utc", {})

    if not low_liq:
        return False

    start_hour = low_liq.get("start", 22)
    end_hour = low_liq.get("end", 7)
    max_gap_hours = cal.get("low_liquidity_max_gap_hours", 12)

    # Ensure timezone awareness (convert to UTC for comparison)
    if gap_start.tzinfo is None:
        gap_start = gap_start.replace(tzinfo=UTC)
    if gap_end.tzinfo is None:
        gap_end = gap_end.replace(tzinfo=UTC)

    gap_start_utc = gap_start.astimezone(UTC)
    gap_end_utc = gap_end.astimezone(UTC)

    gap_hours = (gap_end_utc - gap_start_utc).total_seconds() / 3600

    # Only consider short gaps (< max hours) as low-liquidity
    if gap_hours > max_gap_hours:
        return False

    # Check if the gap falls within low-liquidity window
    # Low-liquidity window spans midnight: 22:00 - 07:00 UTC
    start_hour_utc = gap_start_utc.hour
    end_hour_utc = gap_end_utc.hour

    # Check if gap start is in low-liquidity window
    if start_hour <= end_hour:
        # Window doesn't span midnight (unlikely for our case)
        start_in_window = start_hour <= start_hour_utc < end_hour
    else:
        # Window spans midnight (22:00 - 07:00)
        start_in_window = start_hour_utc >= start_hour or start_hour_utc < end_hour

    # Check if gap end is in low-liquidity window
    if start_hour <= end_hour:
        end_in_window = start_hour <= end_hour_utc < end_hour
    else:
        end_in_window = end_hour_utc >= start_hour or end_hour_utc < end_hour

    return start_in_window or end_in_window


def is_market_closure(gap_start: datetime, gap_end: datetime) -> tuple[bool, str]:
    """
    Check if a gap spans a known market closure.

    This is the main entry point for gap detection. Checks in order:
    1. Weekend closure (Friday PM to Sunday PM)
    2. Extended closure (multi-day holiday periods like Christmas week)
    3. Holiday closure (Christmas, New Year, Good Friday)
    4. Early close (reduced liquidity days)
    5. Low-liquidity period (overnight hours with sparse data)

    Args:
        gap_start: Timestamp of the candle before the gap.
        gap_end: Timestamp of the candle after the gap.

    Returns:
        Tuple of (is_closure, reason):
        - (True, "weekend") - Gap spans weekend
        - (True, "extended_closure:...") - Gap spans multi-day holiday closure
        - (True, "holiday:2024-12-25") - Gap contains holiday
        - (True, "early_close:2024-12-24") - Gap contains early close day
        - (True, "low_liquidity") - Gap is during low-liquidity hours
        - (False, "") - Gap is not a known closure
    """
    # 1. Weekend check
    if _spans_weekend(gap_start, gap_end):
        return True, "weekend"

    # 2. Extended closure check (multi-day holiday periods)
    is_ext, ext_reason = _spans_extended_closure(gap_start, gap_end)
    if is_ext:
        return True, ext_reason

    gap_hours = (gap_end - gap_start).total_seconds() / 3600

    # 3. Holiday check — only for gaps up to 5 days (120 hours)
    #    Boundary matching: gap must start on the day before or day of the holiday,
    #    and end on the day of or day after the holiday.
    if gap_hours <= 120:
        current = gap_start.date()
        end_date = gap_end.date()
        while current <= end_date:
            if is_holiday(current):
                prev_day = current - timedelta(days=1)
                next_day = current + timedelta(days=1)
                start_ok = gap_start.date() in (prev_day, current)
                end_ok = gap_end.date() in (current, next_day)
                if start_ok and end_ok:
                    return True, f"holiday:{current.isoformat()}"
            current += timedelta(days=1)

    # 4. Early close check — only for gaps up to 2 days (48 hours)
    #    Boundary matching: gap must start on the early close day
    #    and end on the same day or next day.
    if gap_hours <= 48:
        current = gap_start.date()
        end_date = gap_end.date()
        while current <= end_date:
            if is_early_close(current):
                next_day = current + timedelta(days=1)
                start_ok = gap_start.date() == current
                end_ok = gap_end.date() in (current, next_day)
                if start_ok and end_ok:
                    return True, f"early_close:{current.isoformat()}"
            current += timedelta(days=1)

    # 5. Low-liquidity period check
    if _is_low_liquidity_period(gap_start, gap_end):
        return True, "low_liquidity"

    return False, ""


def market_closure_at(now: datetime) -> tuple[bool, str]:
    """
    Check whether the FX market is closed at a single instant.

    Covers the weekly closure (Friday 17:00 to Sunday 17:00 New York time,
    DST-aware), bounded holiday windows, and other full-closure holidays
    in the calendar (UTC date).
    Extended closures and early closes are not included: the market still
    trades on those days.

    Args:
        now: Instant to check. Naive datetimes are treated as UTC.

    Returns:
        (True, "weekend"), (True, "holiday:YYYY-MM-DD") or (False, "").
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    ny = now.astimezone(NEW_YORK)
    weekday = ny.weekday()
    if (
        weekday == 5
        or (weekday == 4 and ny.time() >= FX_ROLLOVER_NY)
        or (weekday == 6 and ny.time() < FX_ROLLOVER_NY)
    ):
        return True, "weekend"

    now_utc = now.astimezone(UTC)
    today = now_utc.date()
    has_bounded_holiday = False
    for start, end in holiday_closures():
        if start <= now_utc < end:
            return True, f"holiday:{end.date().isoformat()}"
        if start.date() <= today <= end.date():
            has_bounded_holiday = True
    if has_bounded_holiday:
        return False, ""

    if is_holiday(today):
        return True, f"holiday:{today.isoformat()}"

    return False, ""
