"""Notional leverage limits shared by backtest and paper sizing."""

MAX_LEVERAGE = 30
DEFAULT_LEVERAGE = MAX_LEVERAGE


def configured_leverage(config: dict) -> int:
    """Return effective leverage, including for configurations stored before the cap."""
    return min(int(config.get("leverage", DEFAULT_LEVERAGE)), MAX_LEVERAGE)


def max_leveraged_units(
    balance: float, notional_per_unit: float, leverage: int = DEFAULT_LEVERAGE
) -> float:
    return balance * leverage / notional_per_unit
