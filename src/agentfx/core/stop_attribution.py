"""Attribute historical exits without changing trading decisions."""

from dataclasses import dataclass
from math import isfinite
from typing import Literal

from agentfx.core.protective_stops import FAILSAFE_SL_STOP_MULTIPLE

StopApplied = Literal[
    "strategy", "strategy_at_hold_end", "catastrophic", "failsafe", "none", "unknown"
]
BrokerStopKind = Literal["catastrophic", "failsafe"]
NON_STOP_EXITS = ("target", "max_hold", "opposite_flip", "user_kill", "broker_other")


@dataclass(frozen=True)
class StopAttribution:
    stop_applied: StopApplied
    explanation: str


def attribute_stop(
    *,
    exit_reason: str | None,
    configured_stop_pips: float | None = None,
    min_hold_bars: int | None = None,
    stop_mode: str | None = None,
    bars_held: int | None = None,
    broker_stop_pips: float | None = None,
    broker_stop_kind: BrokerStopKind | None = None,
    exit_distance_pips: float | None = None,
    hold_end_market_close: bool = False,
    strategy_stop_replaced: bool = False,
    is_closed: bool = True,
) -> StopAttribution:
    if not is_closed:
        return StopAttribution("none", "The trade has not closed.")
    if exit_reason in NON_STOP_EXITS:
        return StopAttribution(
            "none", f"The recorded exit was {exit_reason}, not a stop."
        )
    if exit_reason != "stop":
        return StopAttribution(
            "unknown", "The recorded exit reason is missing or unrecognized."
        )
    if (
        configured_stop_pips is None
        or not isfinite(configured_stop_pips)
        or configured_stop_pips <= 0
    ):
        return StopAttribution(
            "unknown", "The deployed strategy stop distance is unavailable."
        )
    if min_hold_bars is None or min_hold_bars < 0 or stop_mode not in ("close", "wick"):
        return StopAttribution(
            "unknown", "The deployed minimum hold or stop mode is unavailable."
        )
    if exit_distance_pips is None or not isfinite(exit_distance_pips):
        return StopAttribution("unknown", "The adverse exit distance is unavailable.")
    if exit_distance_pips <= 0:
        return StopAttribution(
            "unknown", "The recorded stop exit was not against the trade."
        )
    if min_hold_bars > 0 and stop_mode == "wick" and hold_end_market_close:
        return StopAttribution(
            "strategy_at_hold_end",
            "The runner logged a market close as it ended the minimum hold, "
            f"with the exit {exit_distance_pips:g} pips against entry.",
        )
    if stop_mode == "wick" and strategy_stop_replaced:
        return StopAttribution(
            "strategy",
            f"The runner replaced the wide broker stop with the strategy stop before this exit, "
            f"which filled {exit_distance_pips:g} pips against entry.",
        )
    if bars_held is None or bars_held < 0:
        return StopAttribution("unknown", "The completed candle count is unavailable.")
    at_hold_end = min_hold_bars > 0 and bars_held == min_hold_bars
    if (
        broker_stop_pips is None
        or not isfinite(broker_stop_pips)
        or broker_stop_pips <= 0
        or broker_stop_kind not in ("failsafe", "catastrophic")
    ):
        return StopAttribution(
            "unknown", "The matching entry log does not establish the broker stop."
        )
    # The runner places the wide stop in whole pips. Allow one pip when
    # comparing the logged order distance to the stored average fill prices.
    near_broker = abs(exit_distance_pips - broker_stop_pips) <= 1
    if near_broker:
        if bars_held >= min_hold_bars and stop_mode == "close":
            return StopAttribution(
                "unknown",
                "The exit fits both the broker stop and a bar-close overshoot.",
            )
        distance = (
            f"{FAILSAFE_SL_STOP_MULTIPLE} × the configured stop"
            if broker_stop_kind == "failsafe"
            and broker_stop_pips == FAILSAFE_SL_STOP_MULTIPLE * configured_stop_pips
            else f"{broker_stop_pips:g} pips"
        )
        return StopAttribution(
            broker_stop_kind,
            f"The exit distance matches the logged broker {broker_stop_kind} stop ({distance}).",
        )
    if bars_held < min_hold_bars:
        return StopAttribution(
            "unknown",
            "The stop exit was during the minimum hold and does not match the logged broker stop.",
        )
    if exit_distance_pips > broker_stop_pips:
        return StopAttribution(
            "unknown",
            "The exit was beyond the logged broker stop; the recorded distances do not identify the trigger.",
        )
    if (
        at_hold_end
        and stop_mode == "close"
        and exit_distance_pips >= configured_stop_pips
    ):
        return StopAttribution(
            "strategy_at_hold_end",
            f"The first bar allowed by the {min_hold_bars}-bar hold closed beyond the strategy stop.",
        )
    if (
        at_hold_end
        and stop_mode == "wick"
        and exit_distance_pips > configured_stop_pips + 1
    ):
        return StopAttribution(
            "unknown",
            "No matching market-close log establishes that the strategy stop was passed at the hold end.",
        )
    return StopAttribution(
        "strategy",
        f"The minimum hold allowed the {configured_stop_pips:g}-pip strategy stop; "
        f"the exit was {exit_distance_pips:g} pips against entry.",
    )
