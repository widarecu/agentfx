"""Position sizing rules shared by backtest and paper."""

from dataclasses import dataclass

DEFAULT_LEVERAGE = 30
FAILSAFE_SL_STOP_MULTIPLE = 3


def configured_leverage(config: dict) -> int:
    return int(config.get("leverage", DEFAULT_LEVERAGE))


def max_leveraged_units(
    balance: float, notional_per_unit: float, leverage: int = DEFAULT_LEVERAGE
) -> float:
    return balance * leverage / notional_per_unit


def compute_failsafe_sl_pips(
    *,
    stop_pips: float | None,
    multiple: int = FAILSAFE_SL_STOP_MULTIPLE,
    min_pips: int = 100,
) -> int:
    """Distance of the broker's backup stop, relative to the entry."""
    if not stop_pips or stop_pips <= 0:
        return min_pips
    return max(min_pips, int(round(stop_pips * multiple)))


@dataclass(frozen=True)
class EntryStopDistances:
    sizing_pips: float
    failsafe_pips: int


def entry_stop_distances(
    *, stop_pips: float | None, min_hold_bars: int
) -> EntryStopDistances:
    """Size from the backup stop when the hold suppresses the strategy stop."""
    failsafe_pips = compute_failsafe_sl_pips(stop_pips=stop_pips)
    if min_hold_bars > 0 and stop_pips is not None and stop_pips > 0:
        return EntryStopDistances(
            sizing_pips=failsafe_pips, failsafe_pips=failsafe_pips
        )
    return EntryStopDistances(sizing_pips=stop_pips or 0, failsafe_pips=failsafe_pips)
