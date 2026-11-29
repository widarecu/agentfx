"""Broker protection distances shared across trading modes."""

import math
from dataclasses import dataclass

FAILSAFE_SL_STOP_MULTIPLE = 3


@dataclass(frozen=True)
class CatastrophicStop:
    distance_pips: int
    capped: bool
    effective_account_pct: float


def compute_catastrophic_sl_pips(
    *,
    stop_pips: float | None,
    balance: float | None,
    units: int | None,
    pip_value_account: float | None,
    account_pct: float | None,
    entry_price: float | None,
    pip_size: float | None,
) -> CatastrophicStop | None:
    """Size a min-hold broker stop from the actual, capped order size.

    Round to whole pips as for the usual broker fail-safe, but never
    round below the strategy stop multiple or above half the entry
    price. Return None if those limits conflict or inputs are invalid.
    """
    if stop_pips is None or not math.isfinite(stop_pips) or stop_pips <= 0:
        return None
    if balance is None or not math.isfinite(balance) or balance <= 0:
        return None
    if units is None or not math.isfinite(units) or units <= 0:
        return None
    if (
        pip_value_account is None
        or not math.isfinite(pip_value_account)
        or pip_value_account <= 0
    ):
        return None
    if account_pct is None or not 0 < account_pct <= 0.5:
        return None
    if entry_price is None or not math.isfinite(entry_price) or entry_price <= 0:
        return None
    if pip_size is None or not math.isfinite(pip_size) or pip_size <= 0:
        return None

    loss_per_pip = units * pip_value_account
    if not math.isfinite(loss_per_pip) or loss_per_pip <= 0:
        return None
    distance = (balance * account_pct) / loss_per_pip
    floor = FAILSAFE_SL_STOP_MULTIPLE * stop_pips
    ceiling = (entry_price * 0.5) / pip_size
    if not all(map(math.isfinite, (distance, floor, ceiling))):
        return None
    min_pips = math.ceil(floor)
    max_pips = math.floor(ceiling)
    if max_pips < min_pips:
        return None
    target_pips = max(round(distance), min_pips)
    distance_pips = min(target_pips, max_pips)
    effective_account_pct = distance_pips * loss_per_pip / balance
    if not math.isfinite(effective_account_pct):
        return None
    return CatastrophicStop(
        distance_pips=distance_pips,
        capped=distance_pips < target_pips,
        effective_account_pct=effective_account_pct,
    )
