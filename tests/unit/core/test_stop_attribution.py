import pytest

from agentfx.core.stop_attribution import attribute_stop


@pytest.mark.parametrize(
    ("changes", "verdict"),
    [
        ({}, "strategy"),
        ({"exit_reason": "target"}, "none"),
        ({"exit_reason": None}, "unknown"),
        ({"broker_stop_pips": None}, "unknown"),
        ({"broker_stop_kind": "unrecognized"}, "unknown"),
        ({"exit_distance_pips": -5}, "unknown"),
        ({"min_hold_bars": 20, "exit_distance_pips": 12}, "unknown"),
        (
            {
                "min_hold_bars": 20,
                "broker_stop_kind": "catastrophic",
                "exit_distance_pips": 42,
            },
            "catastrophic",
        ),
        # AFX-211: 41.3 pips against a 14-pip wick stop after 13 M30 bars.
        ({"exit_distance_pips": 41.3}, "failsafe"),
        ({"exit_distance_pips": 41.3, "broker_stop_pips": 100}, "strategy"),
        ({"exit_distance_pips": 41.3, "min_hold_bars": None}, "unknown"),
        # AFX-212: a 9-pip stop exiting 39–45 pips away after 10 M30 bars.
        (
            {
                "configured_stop_pips": 9,
                "bars_held": 10,
                "min_hold_bars": 10,
                "broker_stop_pips": 100,
                "exit_distance_pips": 42,
                "stop_mode": "close",
            },
            "strategy_at_hold_end",
        ),
        (
            {
                "configured_stop_pips": 9,
                "bars_held": 10,
                "min_hold_bars": 10,
                "broker_stop_pips": 100,
                "exit_distance_pips": 39.6,
                "hold_end_market_close": True,
            },
            "strategy_at_hold_end",
        ),
        (
            {
                "configured_stop_pips": 9,
                "bars_held": 10,
                "min_hold_bars": 10,
                "broker_stop_pips": 100,
                "exit_distance_pips": 45,
            },
            "unknown",
        ),
    ],
)
def test_attribute_stop(changes, verdict):
    facts = {
        "exit_reason": "stop",
        "configured_stop_pips": 14,
        "min_hold_bars": 0,
        "stop_mode": "wick",
        "bars_held": 13,
        "broker_stop_pips": 42,
        "broker_stop_kind": "failsafe",
        "exit_distance_pips": 14.5,
    }
    result = attribute_stop(**(facts | changes))
    assert result.stop_applied == verdict
    assert result.explanation


@pytest.mark.parametrize("exit_reason", ["max_hold", "target", "opposite_flip"])
def test_walk_exit_counts_the_bar_on_which_the_rule_is_evaluated(exit_reason):
    result = attribute_stop(
        exit_reason=exit_reason,
        bars_held=9,
        min_hold_bars=10,
        max_hold_bars=10,
        target_pips=12,
        opposite_signal=True,
        stop_mode="close",
        walk_exit=True,
    )
    assert result.follows_configuration is True


@pytest.mark.parametrize("logged", [True, False])
def test_wick_fill_past_the_trigger_requires_a_logged_strategy_stop(logged):
    result = attribute_stop(
        exit_reason="stop",
        configured_stop_pips=9,
        min_hold_bars=0,
        stop_mode="wick",
        bars_held=0,
        exit_distance_pips=42,
        strategy_stop_replaced=logged,
    )
    assert result.follows_configuration is logged
    assert "42 pips against entry" in result.explanation


@pytest.mark.parametrize("exit_reason", ["stop", "target"])
def test_zero_hold_wick_market_close_before_exit_orders_attach(exit_reason):
    result = attribute_stop(
        exit_reason=exit_reason,
        configured_stop_pips=9,
        min_hold_bars=0,
        stop_mode="wick",
        bars_held=0,
        exit_distance_pips=42 if exit_reason == "stop" else -42,
        hold_end_market_close=True,
    )
    assert result.follows_configuration is True
    assert result.stop_applied == ("strategy" if exit_reason == "stop" else "none")
