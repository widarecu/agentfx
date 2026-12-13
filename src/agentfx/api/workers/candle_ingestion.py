"""Resilient candle ingestion worker with intelligent backfill.

This worker runs as a background task during the FastAPI server lifecycle.
It is the SINGLE SOURCE OF TRUTH for fetching candle data from OANDA.

Handles:
1. Initial backfill on first startup (no existing data)
2. Gap backfill on subsequent startups (filling gaps from downtime)
3. Continuous polling to keep data current

The seed_instruments.py script handles instrument METADATA only.
This worker handles ALL candle data operations.
"""

import asyncio
import logging
import threading
import time
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from ..core.config import settings
from .market_calendar import is_market_closure, weekend_closures

logger = logging.getLogger(__name__)

# Worker state
_worker_task: asyncio.Task | None = None
_shutdown_event: asyncio.Event | None = None
_last_health_check: datetime | None = None

# Retry configuration
MAX_BACKOFF_SECONDS = 300  # Max 5 minutes between retries
INITIAL_BACKOFF_SECONDS = 5

# Backfill configuration
# BACKFILL_DAYS is now configurable via settings.BACKFILL_DAYS (default 7, set to 1825 for 5 years)
MAX_CANDLES_PER_REQUEST = 500  # OANDA API limit

# Large gap healing configuration
LARGE_GAP_CHUNK_DAYS = 7  # Process large gaps in 7-day chunks
LARGE_GAP_THRESHOLD_SECONDS = (
    7 * 86400
)  # 7 days - gaps larger than this use chunked healing

# Preserve the legacy tolerance for coarse candles that straddle session
# boundaries and do not have fixed UTC spacing.
GAP_DETECTION_MULTIPLIER = 5

# Adaptive health check: re-run after this many seconds when gaps remain
CATCH_UP_HEALTH_CHECK_INTERVAL = 300  # 5 minutes

# Maintenance budget for previously confirmed ranges, per instrument and timeframe.
MAX_VERIFIED_GAP_RECHECKS = 100

# Number of recent candles fetched on each live polling cycle
LIVE_POLL_CANDLE_COUNT = 30

# Wilson UAT 2026-08-02: buffer added to the minute-boundary alignment
# in the polling loop. OANDA marks a closed bar available within ~1s of
# bar close; the default 3s gives comfortable margin without wasted
# latency. Now env-configurable via `INGESTION_ALIGNMENT_BUFFER_SECONDS`
# on Railway so it can be tuned without a redeploy if OANDA's
# post-close latency ever changes. Module constant kept as a legacy
# name pointing at `settings.INGESTION_ALIGNMENT_BUFFER_SECONDS` so
# existing test imports keep working.
INGESTION_ALIGNMENT_BUFFER_SECONDS = settings.INGESTION_ALIGNMENT_BUFFER_SECONDS

# AFX-87: granularities above H1 align to 17:00 America/New_York on
# OANDA, so "did this bar just close" can't be read off the UTC minute.
# They're polled after the just-closed group.
_JUST_CLOSED_MAX_GRANULARITY_SECONDS = 3600

# One OandaClient per poll worker thread (reuses the HTTP session
# instead of a fresh TLS handshake per combination every minute).
_poll_client_local = threading.local()


def _next_poll_wake_time(
    now: datetime,
    boundary_seconds: int,
    buffer_seconds: float,
) -> datetime:
    """Compute the next wall-clock instant to wake the ingestion loop.

    Aligns to the next `boundary_seconds` boundary (typically 60s for
    M1) plus `buffer_seconds` to give OANDA time to publish the just-
    closed bar. Ensures cycle wake-ups happen at consistent times
    relative to bar closes (e.g. every :03s past minute for buffer=3).

    Never returns a time in the past: if `now` is already past the
    current boundary + buffer, jumps to the NEXT boundary + buffer.

    Extracted as a pure function so a Vitest-style unit test can lock
    the boundary math without spinning up asyncio.
    """
    epoch = now.timestamp()
    # First candidate: the boundary at or before `now`, plus buffer.
    boundary_at_or_before = (epoch // boundary_seconds) * boundary_seconds
    candidate = boundary_at_or_before + buffer_seconds
    if candidate <= epoch:
        # We're already past this boundary's buffer — jump to next.
        candidate += boundary_seconds
    return datetime.fromtimestamp(candidate, tz=UTC)


# Granularity to seconds mapping for time-based pagination
# OANDA API doesn't allow count + from/to together, so we paginate by time windows
GRANULARITY_SECONDS = {
    "S5": 5,
    "S10": 10,
    "S15": 15,
    "S30": 30,
    "M1": 60,
    "M2": 120,
    "M4": 240,
    "M5": 300,
    "M10": 600,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H2": 7200,
    "H3": 10800,
    "H4": 14400,
    "H6": 21600,
    "H8": 28800,
    "H12": 43200,
    "D": 86400,
    "W": 604800,
    "M": 2592000,
}


def _get_backfill_start_time(days: int | None = None) -> datetime:
    """Calculate backfill start time based on configured days.

    Args:
        days: Number of days to backfill. If None, uses settings.BACKFILL_DAYS.
    """
    backfill_days = days if days is not None else settings.BACKFILL_DAYS
    return datetime.now(UTC) - timedelta(days=backfill_days)


def fetch_candles_range(
    instrument: str,
    granularity: str,
    from_time: datetime,
    to_time: datetime | None = None,
    max_retries: int = 3,
    *,
    require_success: bool = False,
) -> list[dict]:
    """Fetch candles for a time range from OANDA.

    Handles pagination for large ranges automatically. Includes retry logic
    for transient OANDA API errors (504 gateway timeout, 429 rate limit).

    Args:
        instrument: The instrument symbol (e.g., EUR_USD)
        granularity: The candle granularity (e.g., M1, H1)
        from_time: Start of the time range
        to_time: End of the time range (defaults to now)
        max_retries: Maximum number of retry attempts for transient errors
        require_success: Fetch an exact half-open range and raise on provider
            failure rather than returning a possibly empty partial result.

    Returns:
        List of candle dictionaries
    """
    from agentfx.adapters.oanda import OandaClient, OandaError

    client = OandaClient(
        api_key=settings.OANDA_API_KEY,
        host=settings.OANDA_API_HOST,
    )

    all_candles = []
    current_from = from_time
    to_time = to_time or datetime.now(UTC)

    # Calculate chunk duration based on granularity
    # OANDA API doesn't allow count + from/to together, so we paginate by time windows
    granularity_secs = GRANULARITY_SECONDS.get(granularity, 60)
    # Use slightly fewer candles than max to ensure we don't hit limits
    chunk_duration = timedelta(
        seconds=granularity_secs * (MAX_CANDLES_PER_REQUEST - 100)
    )

    last_seen_time = None  # Track last candle time to detect duplicates

    while current_from < to_time:
        # Calculate chunk end time (don't exceed to_time)
        chunk_end = min(current_from + chunk_duration, to_time)

        # Fetch with retry logic for transient errors
        candles = None
        for attempt in range(max_retries):
            try:
                candles = client.get_candles(
                    instrument=instrument,
                    granularity=granularity,
                    from_ts=current_from,
                    to_ts=chunk_end,
                    # NO count parameter - use time range only (OANDA API constraint)
                    include_first=True,
                )
                break  # Success

            except OandaError as e:
                error_str = str(e)
                is_retryable = any(
                    code in error_str
                    for code in ("502", "504", "429", "connection_error")
                )

                if is_retryable and attempt < max_retries - 1:
                    backoff = INITIAL_BACKOFF_SECONDS * (2**attempt)
                    logger.warning(
                        f"OANDA API error (attempt {attempt + 1}/{max_retries}): {e}. "
                        f"Retrying in {backoff}s..."
                    )
                    time.sleep(backoff)
                else:
                    # Non-retryable error or max retries exceeded
                    logger.warning(f"OANDA API error during backfill: {e}")
                    if require_success:
                        raise
                    return all_candles  # Return what we have so far

        if candles is None:
            # All retries failed
            if require_success:
                raise OandaError("No candle response for requested range")
            return all_candles

        if not candles:
            # No data in this chunk - move to next
            # Use chunk_end (not +1s) to avoid skipping candle at exact boundary
            current_from = chunk_end
            continue

        # Filter out candles that are before the requested start time
        # OANDA with include_first=True may return the last candle BEFORE the range
        # which causes pagination to get stuck in a loop
        current_from_utc = (
            current_from.astimezone(UTC)
            if current_from.tzinfo
            else current_from.replace(tzinfo=UTC)
        )
        valid_candles = []
        for c in candles:
            c_time_str = c["time"]
            if c_time_str.endswith("Z"):
                c_time_str = c_time_str[:-1] + "+00:00"
            c_time = datetime.fromisoformat(c_time_str)
            if c_time >= current_from_utc and (
                not require_success or c_time < chunk_end
            ):
                valid_candles.append(c)

        if require_success:
            # Each window fits in a single OANDA response. Sparse candles
            # don't require asking for the tail of the same window again.
            all_candles.extend(valid_candles)
            current_from = chunk_end
            continue

        if not valid_candles:
            # All returned candles were before the requested start
            # This happens when hitting market closures - move to next chunk
            # Use chunk_end (not +1s) to avoid skipping candle at exact boundary
            current_from = chunk_end
            continue

        # Parse last valid candle time
        last_time_str = valid_candles[-1]["time"]
        if last_time_str.endswith("Z"):
            last_time_str = last_time_str[:-1] + "+00:00"
        last_time = datetime.fromisoformat(last_time_str)

        # If we're receiving candles we've already seen, we're done
        # This handles both real API pagination and mocked tests
        if last_seen_time is not None and last_time <= last_seen_time:
            break

        all_candles.extend(valid_candles)
        last_seen_time = last_time

        # Move past the last candle we received
        current_from = last_time + timedelta(seconds=1)

        # If we've passed the target time, we're done
        if current_from >= to_time:
            break

    return all_candles


def store_candles(
    instrument: str,
    granularity: str,
    candles: list[dict],
    db=None,
) -> int:
    """Store candles via MarketDataService.

    Args:
        instrument: The instrument symbol
        granularity: The candle granularity
        candles: List of candle dictionaries from OANDA
        db: Optional database session for testing. If None, creates a new session.
        full_history: Backfill from BACKFILL_DAYS ago regardless of the
            latest stored candle. Used after a re-backfill delete, where
            the concurrent poll may already have re-inserted recent bars.

    Returns:
        Number of candles stored
    """
    from ..core.database import SessionLocal
    from ..services.market_data import MarketDataService

    if not candles:
        return 0

    candles_data = [
        {
            "timestamp": candle["time"],
            "open": candle["open"],
            "high": candle["high"],
            "low": candle["low"],
            "close": candle["close"],
            "volume": candle["volume"],
            "complete": candle.get("complete", True),
        }
        for candle in candles
    ]

    # Support session injection for testing
    should_close = db is None
    if db is None:
        db = SessionLocal()

    try:
        result = MarketDataService.create_candles(
            db=db,
            exchange="oanda",
            instrument=instrument,
            timeframe=granularity,
            candles_data=candles_data,
            update_if_exists=True,
        )
        return len(result)
    finally:
        if should_close:
            db.close()


def fetch_and_store_chunked(
    instrument: str,
    granularity: str,
    from_time: datetime,
    to_time: datetime | None = None,
    chunk_days: int | None = None,
    db=None,
) -> int:
    """Fetch and store candles in time-bounded chunks to limit memory usage.

    Unlike calling fetch_candles_range() for the full range (which accumulates
    all candles in memory), this fetches one chunk at a time, stores it, then
    moves to the next. Each chunk is independently committed to the database.

    Chunk size adapts to timeframe: M1 uses 7-day chunks (~10K candles),
    while D/W/M use larger chunks to avoid overhead from near-empty fetches.

    This is the preferred method for any range > LARGE_GAP_CHUNK_DAYS.
    """
    from ..core.database import SessionLocal

    # Adaptive chunk size: target ~500 candles per chunk based on timeframe
    if chunk_days is None:
        granularity_secs = GRANULARITY_SECONDS.get(granularity, 60)
        chunk_days = max(
            LARGE_GAP_CHUNK_DAYS,
            int((granularity_secs * MAX_CANDLES_PER_REQUEST) / 86400) + 1,
        )

    import threading

    to_time = to_time or datetime.now(UTC)
    total_stored = 0
    current = from_time
    chunk_count = 0

    total_days = (to_time - from_time).total_seconds() / 86400
    estimated_chunks = max(1, int(total_days / chunk_days) + 1)
    worker_id = threading.current_thread().name
    tag = f"[{worker_id}] {instrument}:{granularity}"

    logger.info(
        f"{tag} Starting chunked backfill: "
        f"{total_days:.0f} days in ~{estimated_chunks} chunks of {chunk_days} days"
    )

    # Reuse a single DB session across all chunks to avoid connection overhead
    should_close = db is None
    if db is None:
        db = SessionLocal()

    try:
        while current < to_time:
            chunk_end = min(current + timedelta(days=chunk_days), to_time)
            chunk_count += 1

            try:
                candles = fetch_candles_range(
                    instrument, granularity, current, chunk_end
                )
                if candles:
                    stored = store_candles(instrument, granularity, candles, db=db)
                    total_stored += stored
                else:
                    stored = 0

                if chunk_count % 10 == 0 or stored > 0:
                    logger.info(
                        f"{tag} chunk {chunk_count}/{estimated_chunks} "
                        f"({current.date()} to {chunk_end.date()}) "
                        f"stored={stored} total={total_stored}"
                    )
            except Exception as e:
                logger.warning(
                    f"{tag} chunk {chunk_count}/{estimated_chunks} FAILED "
                    f"({current.date()} to {chunk_end.date()}): {e}"
                )

            current = chunk_end + timedelta(seconds=1)
            # Brief pause between chunks to respect OANDA rate limits
            time.sleep(0.05)
    finally:
        if should_close:
            db.close()

    logger.info(
        f"{tag} Backfill complete: {total_stored} candles in {chunk_count} chunks"
    )
    return total_stored


def heal_large_gap(
    instrument: str,
    granularity: str,
    gap_start: datetime,
    gap_end: datetime,
    db=None,
) -> tuple[int, bool]:
    """Return the number of candles stored and whether the gap was verified empty."""
    stored, verified_empty, _ = _heal_large_gap(
        instrument, granularity, gap_start, gap_end, db
    )
    return stored, verified_empty


def _heal_large_gap(
    instrument: str,
    granularity: str,
    gap_start: datetime,
    gap_end: datetime,
    db,
) -> tuple[int, bool, bool]:
    """
    Heal a large gap by processing in chunks with retry logic.

    Handles OANDA API errors (504 gateway timeout, 429 rate limit) with
    exponential backoff. Processes gaps in LARGE_GAP_CHUNK_DAYS segments
    to avoid API timeouts on large date ranges.

    Args:
        instrument: The instrument symbol (e.g., EUR_USD)
        granularity: The candle granularity (e.g., M1, H1)
        gap_start: Inclusive start of the missing range
        gap_end: End of the gap (first candle after gap)
        db: Optional database session for testing

    Returns:
        Number of candles stored, whether the whole range was verified empty,
        and whether OANDA returned candles in any chunk.
    """
    from agentfx.adapters.oanda import OandaError

    MAX_RETRIES = 5
    BASE_BACKOFF = 5  # seconds
    RATE_LIMIT_DELAY = 0.05  # seconds between chunks

    total_stored = 0
    verified_empty = True
    returned_candles = False
    current = gap_start
    chunk_count = 0

    gap_days = (gap_end - gap_start).total_seconds() / 86400
    logger.info(
        f"Healing large gap ({gap_days:.1f} days) for {instrument}:{granularity} "
        f"in {LARGE_GAP_CHUNK_DAYS}-day chunks..."
    )

    while current < gap_end:
        chunk_end = min(current + timedelta(days=LARGE_GAP_CHUNK_DAYS), gap_end)
        chunk_count += 1

        # Fetch with retry logic for transient errors
        for attempt in range(MAX_RETRIES):
            try:
                candles = fetch_candles_range(
                    instrument,
                    granularity,
                    current,
                    chunk_end,
                    max_retries=1,
                    require_success=True,
                )
                if candles:
                    verified_empty = False
                    returned_candles = True
                    stored = store_candles(instrument, granularity, candles, db)
                    total_stored += stored
                    if stored > 0:
                        logger.info(
                            f"  Chunk {chunk_count}: {current.date()} to {chunk_end.date()} - "
                            f"{stored} candles"
                        )
                    else:
                        logger.info(
                            f"  Chunk {chunk_count}: {current.date()} to {chunk_end.date()} - "
                            f"data already exists"
                        )
                else:
                    logger.info(
                        f"  Chunk {chunk_count}: {current.date()} to {chunk_end.date()} - "
                        f"no data (market closure)"
                    )
                break  # Success - exit retry loop

            except OandaError as e:
                error_str = str(e)
                is_retryable = any(
                    code in error_str
                    for code in ("502", "504", "429", "connection_error")
                )

                if is_retryable and attempt < MAX_RETRIES - 1:
                    backoff = BASE_BACKOFF * (2**attempt)
                    logger.warning(
                        f"OANDA API error on chunk {chunk_count} (attempt {attempt + 1}/{MAX_RETRIES}): {e}. "
                        f"Retrying in {backoff}s..."
                    )
                    time.sleep(backoff)
                else:
                    # Non-retryable error or max retries exceeded
                    verified_empty = False
                    logger.error(
                        f"Failed to heal chunk {current.date()} to {chunk_end.date()} "
                        f"after {attempt + 1} attempts: {e}"
                    )
                    # Continue to next chunk rather than failing entirely
                    break

            except Exception as e:
                verified_empty = False
                logger.error(f"Unexpected error healing chunk: {e}")
                break

        current = chunk_end
        # Rate limiting between chunks to avoid overwhelming the API
        time.sleep(RATE_LIMIT_DELAY)

    logger.info(
        f"Finished healing gap for {instrument}:{granularity}: "
        f"{total_stored} candles across {chunk_count} chunks"
    )
    return total_stored, verified_empty and chunk_count > 0, returned_candles


def backfill_instrument(
    instrument: str, granularity: str, db=None, *, full_history: bool = False
) -> int:
    """Backfill candles for a single instrument/granularity.

    Detects gaps and fills appropriately:
    - If no data exists: fetch INITIAL_BACKFILL_DAYS of history
    - If data exists: fetch from last candle to now

    This is the key function that ensures data continuity across server restarts.

    Args:
        instrument: The instrument symbol
        granularity: The candle granularity
        db: Optional database session for testing. If None, creates a new session.

    Returns:
        Number of candles stored
    """
    from ..core.database import SessionLocal
    from ..services.market_data import MarketDataService

    # Support session injection for testing
    should_close = db is None
    if db is None:
        db = SessionLocal()

    try:
        latest = (
            None
            if full_history
            else MarketDataService.get_latest_candle(
                db=db,
                exchange="oanda",
                instrument=instrument,
                timeframe=granularity,
            )
        )

        if latest is None:
            # No data - full backfill
            from_time = _get_backfill_start_time()
            logger.info(
                f"No existing data for {instrument}:{granularity}, "
                f"backfilling {settings.BACKFILL_DAYS} days of history"
            )
        else:
            # Gap fill from last candle
            from_time = latest.timestamp + timedelta(seconds=1)
            gap_duration = datetime.now(UTC) - from_time

            # Skip if gap is negligible (< 1 minute)
            if gap_duration.total_seconds() < 60:
                logger.debug(f"No gap to fill for {instrument}:{granularity}")
                return 0

            hours = gap_duration.total_seconds() / 3600
            logger.info(
                f"Backfilling gap for {instrument}:{granularity}: "
                f"{hours:.1f} hours since last candle"
            )
    finally:
        if should_close:
            db.close()

    # Fetch and store — use chunked processing for large ranges to avoid OOM
    pass_db = db if not should_close else None
    range_days = (datetime.now(UTC) - from_time).total_seconds() / 86400
    if range_days > LARGE_GAP_CHUNK_DAYS:
        stored = fetch_and_store_chunked(instrument, granularity, from_time, db=pass_db)
    else:
        candles = fetch_candles_range(instrument, granularity, from_time)
        stored = store_candles(instrument, granularity, candles, db=pass_db)

    if stored > 0:
        logger.info(f"Backfilled {stored} candles for {instrument}:{granularity}")

    return stored


def validate_backfill_completeness(instrument: str, granularity: str, db=None) -> bool:
    """
    Check if backfill is complete by verifying data starts from expected date.

    Args:
        instrument: The instrument symbol
        granularity: The candle granularity
        db: Optional database session

    Returns:
        True if data starts from expected date, False otherwise
    """
    from ..core.database import SessionLocal
    from ..services.market_data import MarketDataService

    expected_start = _get_backfill_start_time()

    should_close = db is None
    if db is None:
        db = SessionLocal()

    try:
        earliest = MarketDataService.get_earliest_candle(
            db, "oanda", instrument, granularity
        )

        if earliest is None:
            logger.warning(f"No data for {instrument}:{granularity}")
            return False

        # Allow 7 days tolerance for weekends/holidays
        if earliest.timestamp > expected_start + timedelta(days=7):
            logger.warning(
                f"Incomplete backfill for {instrument}:{granularity}: "
                f"data starts {earliest.timestamp.date()}, expected ~{expected_start.date()}"
            )
            return False

        return True
    finally:
        if should_close:
            db.close()


def _merge_nearby_gaps(
    gaps: list[dict],
    granularity_seconds: int,
    merge_threshold_seconds: int | None = None,
    *,
    respect_weekends: bool = False,
) -> list[dict]:
    """Merge gaps that are close together into larger fetch ranges.

    When gap detection uses a tight threshold, many small gaps may be
    adjacent or separated by only a few candles. Merging them into
    contiguous ranges dramatically reduces the number of OANDA API calls.

    Args:
        gaps: List of gap dicts with 'from', 'to', 'duration_seconds' keys.
        granularity_seconds: Candle interval in seconds.
        merge_threshold_seconds: Gaps separated by less than this are merged.
            Defaults to 60 * granularity_seconds.
        respect_weekends: Keep intraday fetch ranges on either side of a
            weekend closure separate.

    Returns:
        List of merged gap dicts.
    """
    if not gaps:
        return []

    if merge_threshold_seconds is None:
        # Merge gaps within 60 candle intervals of each other (1 hour for M1)
        # to reduce API calls — fetching overlapping data is safe (upsert handles it)
        merge_threshold_seconds = granularity_seconds * 60

    sorted_gaps = sorted(gaps, key=lambda g: g["from"])

    merged = [sorted_gaps[0].copy()]

    for gap in sorted_gaps[1:]:
        last = merged[-1]
        separation = (gap["from"] - last["to"]).total_seconds()
        if separation <= merge_threshold_seconds and not (
            respect_weekends
            and next(weekend_closures(last["to"], gap["from"]), None) is not None
        ):
            last["to"] = gap["to"]
            last["duration_seconds"] = (last["to"] - last["from"]).total_seconds()
            last["duration_hours"] = last["duration_seconds"] / 3600
        else:
            merged.append(gap.copy())

    return merged


def _missing_ranges(
    previous: datetime, following: datetime, interval: timedelta
) -> Iterator[tuple[datetime, datetime]]:
    if interval.total_seconds() > _JUST_CLOSED_MAX_GRANULARITY_SECONDS:
        if following - previous > interval * GAP_DETECTION_MULTIPLIER:
            if not is_market_closure(previous, following)[0]:
                yield previous + timedelta(seconds=1), following
        return

    start = previous + interval
    if start >= following:
        return
    crosses_weekend = False
    for close, reopen in weekend_closures(start, following):
        crosses_weekend = True
        if start < close:
            yield start, close
        start = reopen
    if start < following:
        if crosses_weekend:
            yield start, following
        else:
            closed, reason = is_market_closure(start, following)
            # The calendar has dates but no times for early closes, so
            # let OANDA determine which intraday candles are available.
            if (
                not closed
                or reason in ("low_liquidity", "weekend")
                or reason.startswith("early_close:")
            ):
                yield start, following


def _recheck_verified_gaps(instrument: str, granularity: str, db, limit: int) -> int:
    from agentfx.adapters.oanda import OandaError

    from ..services.verified_gap import VerifiedGapService

    due = VerifiedGapService.get_due_rechecks(
        db, "oanda", instrument, granularity, limit
    )
    total_healed = 0
    for start, end in due:
        if (end - start).total_seconds() > LARGE_GAP_THRESHOLD_SECONDS:
            healed, verified_empty, returned_candles = _heal_large_gap(
                instrument, granularity, start, end, db
            )
        else:
            try:
                candles = fetch_candles_range(
                    instrument, granularity, start, end, require_success=True
                )
            except OandaError:
                continue
            returned_candles = bool(candles)
            verified_empty = not returned_candles
            healed = (
                store_candles(instrument, granularity, candles, db) if candles else 0
            )

        if verified_empty:
            VerifiedGapService.mark_gap_verified(
                db, "oanda", instrument, granularity, start, end
            )
        elif returned_candles:
            VerifiedGapService.remove_healed_gap(
                db, "oanda", instrument, granularity, start, end
            )
        total_healed += healed

    return total_healed


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _live_polling_window(granularity_seconds: int) -> timedelta:
    """Time span covered by one live polling fetch for this granularity."""
    return timedelta(
        seconds=max(
            LIVE_POLL_CANDLE_COUNT * granularity_seconds,
            settings.INGESTION_POLL_INTERVAL,
        )
    )


def _log_gap_healing_summary(
    instrument: str,
    granularity: str,
    *,
    small_ranges: list[dict],
    large_ranges: list[dict],
    small_interval_count: int,
    granularity_seconds: int,
    now: datetime,
) -> None:
    all_ranges = large_ranges + small_ranges
    total_ranges = len(all_ranges)
    total_intervals = len(large_ranges) + small_interval_count

    oldest = min(_as_utc(gap["from"]) for gap in all_ranges)
    newest = max(_as_utc(gap["to"]) for gap in all_ranges)
    recent_cutoff = _as_utc(now) - _live_polling_window(granularity_seconds)
    recent_ranges = sum(1 for gap in all_ranges if _as_utc(gap["to"]) > recent_cutoff)

    range_label = f"{total_ranges} fetch {'range' if total_ranges == 1 else 'ranges'}"
    interval_label = (
        f"{total_intervals} missing "
        f"{'interval' if total_intervals == 1 else 'intervals'}"
    )

    parts: list[str] = []
    if large_ranges:
        if small_ranges:
            parts.append(f"{len(large_ranges)} large, {len(small_ranges)} small")
        else:
            parts.append(f"{len(large_ranges)} large")
    if 0 < recent_ranges < total_ranges:
        parts.append(f"{recent_ranges} recent")
    detail = f" ({'; '.join(parts)})" if parts else ""

    oldest_str = oldest.strftime("%Y-%m-%dT%H:%M:%SZ")
    newest_str = newest.strftime("%Y-%m-%dT%H:%M:%SZ")

    if recent_ranges > 0:
        prefix = (
            "Recent candle gaps in"
            if recent_ranges == total_ranges
            else "Candle gaps in"
        )
        logger.warning(
            f"{prefix} {instrument}:{granularity}: {range_label}{detail} "
            f"covering {interval_label}, oldest {oldest_str} newest {newest_str}"
        )
    else:
        logger.info(
            f"Historical gap catch-up for {instrument}:{granularity}: "
            f"{range_label}{detail} covering {interval_label}, "
            f"oldest {oldest_str} newest {newest_str}"
        )


def detect_and_heal_gaps(
    instrument: str, granularity: str, db=None, *, now: datetime | None = None
) -> tuple[int, bool]:
    """
    Scan candle data for gaps and heal them by fetching missing data.

    Skips normal forex weekend closures (Friday 5 PM to Sunday 5 PM EST).
    Only heals gaps that occur during trading hours.

    Args:
        instrument: The instrument symbol
        granularity: The candle granularity
        db: Optional database session

    Returns:
        Tuple of (candles_healed, hit_max_limit) where hit_max_limit indicates
        more gaps remain to be processed.
    """
    from agentfx.adapters.oanda import OandaError

    from ..core.database import SessionLocal
    from ..services.market_data import MarketDataService
    from ..services.verified_gap import VerifiedGapService

    granularity_seconds = GRANULARITY_SECONDS.get(granularity, 60)
    interval = timedelta(seconds=granularity_seconds)

    should_close = db is None
    if db is None:
        db = SessionLocal()

    try:
        timestamps = MarketDataService.get_candle_timestamps(
            db, "oanda", instrument, granularity
        )

        if len(timestamps) < 2:
            return 0, False

        # Load verified empty gaps to skip during detection
        verified_ranges = VerifiedGapService.get_verified_gaps(
            db, "oanda", instrument, granularity
        )
        # One successfully checked range can cover several gaps. Match by
        # containment so we still skip them if the next scan batches differently.
        verified_starts: list[datetime] = []
        verified_ends: list[datetime] = []
        for start, end in sorted(verified_ranges):
            verified_starts.append(start)
            verified_ends.append(max(verified_ends[-1], end) if verified_ends else end)

        small_gaps = []
        small_windows: list[tuple[datetime, datetime]] = []
        large_gaps = []
        verified_skipped = 0

        for previous, following in pairwise(timestamps):
            for gap_start, gap_end in _missing_ranges(previous, following, interval):
                i = bisect_right(verified_starts, gap_start) - 1
                if i >= 0 and verified_ends[i] >= gap_end:
                    verified_skipped += 1
                    continue

                delta = (gap_end - gap_start).total_seconds()
                gap_info = {
                    "from": gap_start,
                    "to": gap_end,
                    "duration_hours": delta / 3600,
                    "duration_seconds": delta,
                }

                # Categorize gaps by size
                if delta > LARGE_GAP_THRESHOLD_SECONDS:
                    large_gaps.append(gap_info)
                else:
                    small_gaps.append(gap_info)
                    small_windows.append((gap_start, gap_end))

        # Merge nearby small gaps to reduce OANDA API calls
        if small_gaps:
            original_count = len(small_gaps)
            small_gaps = _merge_nearby_gaps(
                small_gaps,
                granularity_seconds,
                respect_weekends=granularity_seconds
                <= _JUST_CLOSED_MAX_GRANULARITY_SECONDS,
            )
            if len(small_gaps) < original_count:
                logger.info(
                    f"Merged {original_count} small gaps into {len(small_gaps)} "
                    f"fetch ranges for {instrument}:{granularity}"
                )

        if verified_skipped > 0:
            logger.info(
                f"Skipped {verified_skipped} verified empty gaps for {instrument}:{granularity}"
            )

        # Sort gaps newest-first so recent (most likely healable) gaps are prioritized
        small_gaps.sort(key=lambda g: g["from"], reverse=True)
        large_gaps.sort(key=lambda g: g["from"], reverse=True)

        if small_gaps or large_gaps:
            _log_gap_healing_summary(
                instrument,
                granularity,
                small_ranges=small_gaps,
                large_ranges=large_gaps,
                small_interval_count=len(small_windows),
                granularity_seconds=granularity_seconds,
                now=now or datetime.now(UTC),
            )
        else:
            logger.debug(f"No healable gaps found for {instrument}:{granularity}")

        total_healed = 0
        gaps_processed = 0

        # Process large gaps first using chunked healing
        for gap in large_gaps:
            if gaps_processed >= settings.MAX_GAPS_PER_HEALTH_CHECK:
                logger.info(
                    f"Reached max gaps limit ({settings.MAX_GAPS_PER_HEALTH_CHECK}) "
                    f"for {instrument}:{granularity}, deferring remaining gaps"
                )
                break
            healed, verified_empty = heal_large_gap(
                instrument, granularity, gap["from"], gap["to"], db
            )
            if verified_empty:
                VerifiedGapService.mark_gap_verified(
                    db,
                    "oanda",
                    instrument,
                    granularity,
                    gap["from"],
                    gap["to"],
                )
            total_healed += healed
            gaps_processed += 1

        # Process small gaps with direct fetch
        for gap in small_gaps:
            if gaps_processed >= settings.MAX_GAPS_PER_HEALTH_CHECK:
                logger.info(
                    f"Reached max gaps limit ({settings.MAX_GAPS_PER_HEALTH_CHECK}) "
                    f"for {instrument}:{granularity}, deferring remaining gaps"
                )
                break
            gaps_processed += 1
            try:
                candles = fetch_candles_range(
                    instrument,
                    granularity,
                    from_time=gap["from"],
                    to_time=gap["to"],
                    require_success=True,
                )
            except OandaError:
                continue

            if not candles:
                VerifiedGapService.mark_gap_verified(
                    db,
                    "oanda",
                    instrument,
                    granularity,
                    gap["from"],
                    gap["to"],
                )
                continue

            first = bisect_left(small_windows, (gap["from"],))
            last = bisect_left(small_windows, (gap["to"],))
            windows = small_windows[first:last]
            starts = [start for start, _ in windows]
            populated = set()
            missing = []
            for candle in candles:
                timestamp = datetime.fromisoformat(candle["time"])
                i = bisect_right(starts, timestamp) - 1
                if i >= 0 and timestamp < windows[i][1]:
                    populated.add(i)
                    missing.append(candle)
            stored = (
                store_candles(instrument, granularity, missing, db) if missing else 0
            )
            total_healed += stored

            for i, (start, end) in enumerate(windows):
                if i not in populated:
                    VerifiedGapService.mark_gap_verified(
                        db,
                        "oanda",
                        instrument,
                        granularity,
                        start,
                        end,
                    )
                elif stored:
                    VerifiedGapService.remove_healed_gap(
                        db, "oanda", instrument, granularity, start, end
                    )

        hit_max = gaps_processed >= settings.MAX_GAPS_PER_HEALTH_CHECK
        recheck_budget = min(
            MAX_VERIFIED_GAP_RECHECKS,
            settings.MAX_GAPS_PER_HEALTH_CHECK - gaps_processed,
        )
        if recheck_budget > 0:
            total_healed += _recheck_verified_gaps(
                instrument, granularity, db, recheck_budget
            )
        return total_healed, hit_max
    finally:
        if should_close:
            db.close()


def repair_candle_data(
    instruments: list[str] | None = None,
    granularities: list[str] | None = None,
    db=None,
) -> dict:
    """Comprehensive repair sweep of all candle data.

    Scans every instrument/granularity combination for gaps using the tight
    detection threshold, merges nearby gaps, and heals them by fetching
    from OANDA.

    Args:
        instruments: List of instruments to repair. Defaults to all configured.
        granularities: List of granularities to repair. Defaults to all configured.
        db: Optional database session (for testing).

    Returns:
        Dict with repair statistics.
    """
    from ..core.database import SessionLocal

    instruments = instruments or settings.instruments_list
    granularities = granularities or settings.granularities_list

    should_close = db is None
    if db is None:
        db = SessionLocal()

    stats = {
        "total_healed": 0,
        "by_instrument": {},
    }

    try:
        total_combos = len(instruments) * len(granularities)
        combo_count = 0

        for instrument in instruments:
            stats["by_instrument"][instrument] = {}

            for granularity in granularities:
                combo_count += 1
                logger.info(
                    f"[{combo_count}/{total_combos}] Repairing "
                    f"{instrument}:{granularity}..."
                )

                try:
                    healed, _ = detect_and_heal_gaps(instrument, granularity, db)
                    stats["by_instrument"][instrument][granularity] = healed
                    stats["total_healed"] += healed
                except Exception as e:
                    logger.error(f"Repair failed for {instrument}:{granularity}: {e}")
                    stats["by_instrument"][instrument][granularity] = -1

        logger.info(
            f"Repair complete: {stats['total_healed']} candles healed "
            f"across {total_combos} combinations"
        )
        return stats
    finally:
        if should_close:
            db.close()


def _health_check_one(instrument: str, granularity: str) -> tuple[int, bool]:
    """Run health check for a single instrument/granularity combination.

    This runs in a thread pool worker. Creates its own DB session
    to avoid sharing sessions across threads.

    Returns:
        Tuple of (healed_count, hit_max_gaps)
    """
    import threading

    from ..core.database import SessionLocal
    from ..services.market_data import MarketDataService

    worker_id = threading.current_thread().name
    tag = f"[{worker_id}] {instrument}:{granularity}"

    db = SessionLocal()
    try:
        # Step 1: Validate backfill completeness
        if not validate_backfill_completeness(instrument, granularity, db):
            logger.info(f"{tag} Triggering full re-backfill")
            MarketDataService.delete_candles(db, "oanda", instrument, granularity)
            # Pass the same db session so backfill uses the same connection
            # and the delete + insert are visible within the same session
            stored = backfill_instrument(
                instrument, granularity, db=db, full_history=True
            )
            return stored, False

        # Step 2: Detect and heal gaps
        # The db session is passed through to all sub-operations
        # (heal_large_gap, store_candles, VerifiedGapService) so all
        # reads and writes within one instrument:granularity are consistent.
        healed, hit_max = detect_and_heal_gaps(instrument, granularity, db)
        if healed > 0:
            logger.info(f"{tag} Healed {healed} candles")
        return healed, hit_max
    except Exception as e:
        logger.error(f"{tag} Health check failed: {e}")
        return 0, False
    finally:
        db.close()


async def run_health_check() -> tuple[int, bool]:
    """
    Run comprehensive health check: validate completeness and heal gaps.

    All instrument/timeframe combinations are checked in parallel
    using a thread pool (max 4 workers).

    Returns:
        Tuple of (total_healed, needs_catchup) where needs_catchup indicates
        at least one instrument/granularity hit the max gaps limit.
    """
    import concurrent.futures

    combos = [
        (instrument, granularity)
        for instrument in settings.instruments_list
        for granularity in settings.granularities_list
    ]

    logger.info(f"Running candle data health check ({len(combos)} combinations)...")

    loop = asyncio.get_event_loop()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        tasks = [
            loop.run_in_executor(executor, _health_check_one, instrument, granularity)
            for instrument, granularity in combos
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    total_healed = 0
    any_hit_max = False
    failed = 0
    for (instrument, granularity), result in zip(combos, results):
        if isinstance(result, Exception):
            logger.error(
                f"Health check failed for {instrument}:{granularity}: {result}"
            )
            failed += 1
        else:
            healed, hit_max = result
            total_healed += healed
            if hit_max:
                any_hit_max = True

    if any_hit_max:
        logger.info(
            f"Health check complete: {total_healed} candles healed "
            f"(catch-up needed, next check in {CATCH_UP_HEALTH_CHECK_INTERVAL}s)"
        )
    else:
        logger.info(
            f"Health check complete: {total_healed} candles healed"
            + (f", {failed} failed" if failed else "")
        )
    return total_healed, any_hit_max


async def startup_backfill() -> int:
    """Run initial backfill for all instruments at startup.

    This runs ONCE when the worker starts, before entering the polling loop.
    It ensures all instruments have current data regardless of how long
    the server was down.

    All instrument/timeframe combinations are submitted to a thread pool
    for parallel processing (max 4 concurrent workers). Failed tasks are
    logged but don't prevent other tasks from completing.

    Returns:
        Total number of candles stored across all instruments
    """
    import concurrent.futures

    combos = [
        (instrument, granularity)
        for instrument in settings.instruments_list
        for granularity in settings.granularities_list
    ]

    logger.info(
        f"Starting candle backfill: {len(combos)} instrument/timeframe combinations "
        f"across {len(settings.instruments_list)} instruments"
    )
    logger.info(
        f"Instruments: {settings.instruments_list}, "
        f"Granularities: {settings.granularities_list}"
    )

    loop = asyncio.get_event_loop()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        # Submit all combinations in parallel
        tasks = [
            loop.run_in_executor(executor, backfill_instrument, instrument, granularity)
            for instrument, granularity in combos
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    # Tally results and log failures
    total_stored = 0
    failed = 0
    for (instrument, granularity), result in zip(combos, results):
        if isinstance(result, Exception):
            logger.error(f"Backfill failed for {instrument}:{granularity}: {result}")
            failed += 1
        elif isinstance(result, int):
            total_stored += result

    if failed:
        logger.warning(
            f"Backfill complete with {failed} failures: {total_stored} total candles stored"
        )
    else:
        logger.info(f"Backfill complete: {total_stored} total candles stored")
    return total_stored


def fetch_and_store_recent(
    instrument: str, granularity: str, count: int = 10, client=None
) -> int:
    """Fetch recent candles for continuous polling.

    This is used in the main ingestion loop to keep data current.

    Args:
        instrument: The instrument symbol
        granularity: The candle granularity
        count: Number of recent candles to fetch
        client: OandaClient to reuse; a new one is built when omitted

    Returns:
        Number of candles stored
    """
    from agentfx.adapters.oanda import OandaClient, OandaError

    try:
        if client is None:
            client = OandaClient(
                api_key=settings.OANDA_API_KEY,
                host=settings.OANDA_API_HOST,
            )
        candles = client.get_candles(
            instrument=instrument,
            granularity=granularity,
            count=count,
        )
        return store_candles(instrument, granularity, candles)
    except OandaError as e:
        logger.warning(f"OANDA API error for {instrument}/{granularity}: {e}")
        raise


def _fetch_and_store_recent_pooled(
    instrument: str, granularity: str, count: int
) -> int:
    """`fetch_and_store_recent` with this worker thread's cached client."""
    from agentfx.adapters.oanda import OandaClient

    client = getattr(_poll_client_local, "client", None)
    if client is None:
        client = OandaClient(
            api_key=settings.OANDA_API_KEY,
            host=settings.OANDA_API_HOST,
        )
        _poll_client_local.client = client
    return fetch_and_store_recent(instrument, granularity, count, client=client)


def _poll_order(
    instruments: list[str], granularities: list[str], now: datetime
) -> tuple[list[tuple[str, str]], int]:
    """Order poll combinations so bars that just closed are fetched first.

    AFX-87: polling was serial in config order, so a late pair's M30
    bar could land 70-240s after close — after the paper runner's
    signal tick. A combination "just closed" when the current minute
    boundary is a multiple of its granularity. Longer granularities
    lead the group (they wait longest for their next chance).

    Returns (ordered combinations, number of just-closed ones).
    """
    minute_ts = int(now.timestamp()) // 60 * 60
    just_closed: list[tuple[int, str]] = []
    rest: list[str] = []
    for granularity in granularities:
        g = GRANULARITY_SECONDS.get(granularity)
        if g and g <= _JUST_CLOSED_MAX_GRANULARITY_SECONDS and minute_ts % g == 0:
            just_closed.append((g, granularity))
        else:
            rest.append(granularity)
    just_closed.sort(key=lambda item: -item[0])
    first = [
        (instrument, granularity)
        for _, granularity in just_closed
        for instrument in instruments
    ]
    later = [
        (instrument, granularity) for instrument in instruments for granularity in rest
    ]
    return first + later, len(first)


async def _poll_cycle(executor, now: datetime) -> tuple[int, int, int, int]:
    """Fetch the last 30 candles for every combination, just-closed first.

    The executor bounds in-flight OANDA requests; its FIFO queue keeps
    the priority order. Returns (combinations, just_closed, stored,
    failed).
    """
    combos, just_closed = _poll_order(
        settings.instruments_list, settings.granularities_list, now
    )
    loop = asyncio.get_running_loop()
    futures = [
        loop.run_in_executor(
            executor,
            _fetch_and_store_recent_pooled,
            instrument,
            granularity,
            LIVE_POLL_CANDLE_COUNT,  # Fetch recent candles to recover from missed polls
        )
        for instrument, granularity in combos
    ]
    results = await asyncio.gather(*futures, return_exceptions=True)

    stored = 0
    failed = 0
    for (instrument, granularity), result in zip(combos, results):
        if isinstance(result, BaseException):
            failed += 1
            logger.warning(f"Failed to ingest {instrument}/{granularity}: {result}")
        elif isinstance(result, int):
            stored += result
    return len(combos), just_closed, stored, failed


def _reap_health_check(task: asyncio.Task) -> bool:
    """Return `needs_catchup` from a finished health-check task."""
    if task.cancelled():
        return False
    exc = task.exception()
    if exc is not None:
        logger.error(f"Candle health check failed: {exc}")
        return False
    _, needs_catchup = task.result()
    return needs_catchup


async def ingestion_loop():
    """Main ingestion loop with resilient retry logic and periodic health checks.

    Flow:
    1. Run startup_backfill() to fill any gaps
    2. Enter continuous polling mode, aligned to each minute boundary
    3. Fetch recent candles, just-closed bars first, with bounded
       concurrency (INGESTION_POLL_CONCURRENCY)
    4. Run the health check (validate completeness + heal gaps) as a
       background task every CANDLE_HEALTH_CHECK_INTERVAL seconds,
       never more than one at a time

    AFX-87: the health check used to run inline before the poll; on
    staging it took ~44s, delaying that minute's just-closed bars past
    the paper runner's signal tick.
    """
    import concurrent.futures

    global _last_health_check

    # Run initial backfill first
    await startup_backfill()

    current_health_interval = settings.CANDLE_HEALTH_CHECK_INTERVAL
    health_task: asyncio.Task | None = asyncio.create_task(run_health_check())

    logger.info(
        f"Entering continuous polling mode "
        f"(poll: {settings.INGESTION_POLL_INTERVAL}s, "
        f"concurrency: {settings.INGESTION_POLL_CONCURRENCY}, "
        f"health check: {current_health_interval}s)"
    )

    consecutive_failures = 0
    backoff_seconds = INITIAL_BACKOFF_SECONDS
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, settings.INGESTION_POLL_CONCURRENCY),
        thread_name_prefix="candle-poll",
    )

    while not _shutdown_event.is_set():
        try:
            cycle_start = datetime.now(UTC)

            combos, just_closed, total_stored, failed = await _poll_cycle(
                executor, cycle_start
            )

            cycle_end = datetime.now(UTC)
            cycle_duration = (cycle_end - cycle_start).total_seconds()
            logger.info(
                f"Ingestion cycle completed: {combos} combinations "
                f"({just_closed} just-closed first), {total_stored} candles, "
                f"{failed} failed in {cycle_duration:.1f}s "
                f"(started +{cycle_start.second + cycle_start.microsecond / 1e6:.1f}s "
                f"after the minute)"
            )

            # Health check: reap a finished run, start the next when due.
            # Started after the poll so it never competes with the
            # just-closed fetches at the top of the minute.
            if health_task is not None and health_task.done():
                needs_catchup = _reap_health_check(health_task)
                health_task = None
                _last_health_check = datetime.now(UTC)
                current_health_interval = (
                    CATCH_UP_HEALTH_CHECK_INTERVAL
                    if needs_catchup
                    else settings.CANDLE_HEALTH_CHECK_INTERVAL
                )
            if (
                health_task is None
                and current_health_interval > 0
                and _last_health_check is not None
                and (cycle_end - _last_health_check).total_seconds()
                >= current_health_interval
            ):
                health_task = asyncio.create_task(run_health_check())

            # Reset backoff on successful cycle
            consecutive_failures = 0
            backoff_seconds = INITIAL_BACKOFF_SECONDS

            # Wilson UAT 2026-08-02: align the next poll to the M1 bar
            # boundary + buffer. A fixed sleep after cycle END drifted
            # wake-ups 5-19s per iteration relative to minute
            # boundaries, making bar-close-to-DB-complete latency
            # uniformly random in [0, 78s].
            wake_at = _next_poll_wake_time(
                datetime.now(UTC),
                boundary_seconds=settings.INGESTION_POLL_INTERVAL,
                buffer_seconds=settings.INGESTION_ALIGNMENT_BUFFER_SECONDS,
            )
            sleep_seconds = max(1.0, (wake_at - datetime.now(UTC)).total_seconds())
            await asyncio.wait_for(
                _shutdown_event.wait(),
                timeout=sleep_seconds,
            )

        except TimeoutError:
            # Normal timeout from wait_for - continue to next cycle
            continue

        except asyncio.CancelledError:
            logger.info("Ingestion worker cancelled")
            break

        except Exception as e:
            consecutive_failures += 1
            logger.error(
                f"Ingestion cycle failed (attempt {consecutive_failures}): {e}"
            )

            # Exponential backoff with max limit
            backoff_seconds = min(backoff_seconds * 2, MAX_BACKOFF_SECONDS)

            logger.info(f"Retrying in {backoff_seconds} seconds...")

            try:
                await asyncio.wait_for(_shutdown_event.wait(), timeout=backoff_seconds)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    if health_task is not None and not health_task.done():
        health_task.cancel()
        try:
            await health_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    executor.shutdown(wait=True, cancel_futures=True)
    logger.info("Candle ingestion worker stopped")


async def _ingest_as_owner(shutdown: asyncio.Event, retry_seconds: float = 5.0) -> None:
    from ..core.database import engine
    from .ownership import worker_lock

    while not shutdown.is_set():
        try:
            with worker_lock(engine, "agentfx:candle-ingestion") as (owned, connection):
                if owned:
                    logger.info("Acquired candle ingestion ownership")
                    ingestion = asyncio.create_task(ingestion_loop())
                    try:
                        while not ingestion.done():
                            await asyncio.wait({ingestion}, timeout=retry_seconds)
                            if connection is not None and not ingestion.done():
                                connection.exec_driver_sql("SELECT 1")
                                connection.commit()
                        await ingestion
                        return
                    finally:
                        if not ingestion.done():
                            ingestion.cancel()
                            await asyncio.gather(ingestion, return_exceptions=True)
        except Exception:  # noqa: BLE001
            logger.exception("Candle ingestion owner failed; will retry")

        try:
            await asyncio.wait_for(shutdown.wait(), timeout=retry_seconds)
        except TimeoutError:
            pass


async def start_ingestion_worker() -> bool:
    """Start the candle ingestion background worker.

    This should be called from FastAPI lifespan startup.
    The worker will run until stop_ingestion_worker() is called.
    """
    global _worker_task, _shutdown_event

    # Skip if ingestion is disabled
    if not settings.INGESTION_ENABLED:
        logger.info("Ingestion worker disabled via INGESTION_ENABLED setting")
        return False

    # Skip if OANDA credentials not configured
    if not settings.OANDA_API_KEY or settings.OANDA_API_KEY == "your-api-key-here":
        logger.warning(
            "OANDA credentials not configured - ingestion worker disabled. "
            "Set OANDA_API_KEY in environment to enable."
        )
        return False

    # INGESTION_ENABLED is the single source of truth for controlling ingestion.
    # Set INGESTION_ENABLED=false in .env.test if you want to disable ingestion in tests.

    if _worker_task is not None:
        logger.warning("Ingestion worker already running")
        return False

    _shutdown_event = asyncio.Event()
    _worker_task = asyncio.create_task(_ingest_as_owner(_shutdown_event))

    logger.info(
        f"Candle ingestion worker configured: "
        f"{len(settings.instruments_list)} instruments, "
        f"{len(settings.granularities_list)} granularities, "
        f"polling every {settings.INGESTION_POLL_INTERVAL}s, "
        f"health check every {settings.CANDLE_HEALTH_CHECK_INTERVAL}s"
    )
    return True


async def stop_ingestion_worker() -> None:
    """Stop the candle ingestion background worker.

    This should be called from FastAPI lifespan shutdown.
    """
    global _worker_task, _shutdown_event

    if _worker_task is None:
        return

    logger.info("Stopping candle ingestion worker...")

    # Signal shutdown
    if _shutdown_event:
        _shutdown_event.set()

    # Wait for worker to finish (with timeout)
    try:
        await asyncio.wait_for(_worker_task, timeout=10.0)
    except TimeoutError:
        logger.warning("Ingestion worker did not stop gracefully, cancelling...")
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass

    _worker_task = None
    _shutdown_event = None

    logger.info("Candle ingestion worker stopped")
