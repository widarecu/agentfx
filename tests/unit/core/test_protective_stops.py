import pytest

from agentfx.core.protective_stops import compute_catastrophic_sl_pips

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "field", ["balance", "units", "pip_value_account", "entry_price", "pip_size"]
)
@pytest.mark.parametrize("value", [None, 0, -1, float("nan"), float("inf")])
def test_invalid_inputs_defer_to_caller_failsafe(field, value):
    inputs = {
        "stop_pips": 20,
        "balance": 10_000,
        "units": 25_000,
        "pip_value_account": 0.0001,
        "account_pct": 0.05,
        "entry_price": 1.1,
        "pip_size": 0.0001,
    }
    assert compute_catastrophic_sl_pips(**{**inputs, field: value}) is None


def test_three_times_floor_is_not_rounded_down():
    stop = compute_catastrophic_sl_pips(
        stop_pips=20.1,
        balance=10_000,
        units=100_000,
        pip_value_account=0.0001,
        account_pct=0.05,
        entry_price=1.1,
        pip_size=0.0001,
    )
    assert stop is not None
    assert stop.distance_pips == 61


@pytest.mark.parametrize(("target", "valid"), [(0.5, True), (0.5001, False)])
def test_account_fraction_upper_bound(target, valid):
    stop = compute_catastrophic_sl_pips(
        stop_pips=20,
        balance=10_000,
        units=25_000,
        pip_value_account=0.0001,
        account_pct=target,
        entry_price=1.1,
        pip_size=0.0001,
    )
    assert (stop is not None) is valid
