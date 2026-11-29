"""Broker protection distances shared across trading modes."""

import math

FAILSAFE_SL_STOP_MULTIPLE = 3


def compute_catastrophic_sl_pips(
    *,
    stop_pips: float | None,
    balance: float | None,
    units: int | None,
    pip_value_account: float | None,
    account_pct: float | None,
) -> int | None:
    """Size a min-hold broker stop from the actual, capped order size.

    Round to whole pips as for the usual broker fail-safe, but never
    round below the strategy stop multiple. Missing or invalid inputs
    return None so the caller keeps its usual fail-safe.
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
    if account_pct is None or not 0 < account_pct <= 1:
        return None

    loss_per_pip = units * pip_value_account
    if not math.isfinite(loss_per_pip) or loss_per_pip <= 0:
        return None
    distance = (balance * account_pct) / loss_per_pip
    floor = FAILSAFE_SL_STOP_MULTIPLE * stop_pips
    if not math.isfinite(distance) or not math.isfinite(floor):
        return None
    return max(round(distance), math.ceil(floor))
