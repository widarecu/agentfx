import pytest

from agentfx.core.protective_stops import compute_catastrophic_sl_pips

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("field", ["balance", "units", "pip_value_account"])
@pytest.mark.parametrize("value", [None, 0, -1, float("nan"), float("inf")])
def test_invalid_inputs_defer_to_caller_failsafe(field, value):
    inputs = {
        "stop_pips": 20,
        "balance": 10_000,
        "units": 25_000,
        "pip_value_account": 0.0001,
        "account_pct": 0.05,
    }
    assert compute_catastrophic_sl_pips(**{**inputs, field: value}) is None


def test_three_times_floor_is_not_rounded_down():
    assert (
        compute_catastrophic_sl_pips(
            stop_pips=20.1,
            balance=10_000,
            units=100_000,
            pip_value_account=0.0001,
            account_pct=0.05,
        )
        == 61
    )
