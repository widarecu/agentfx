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
    follows_configuration: bool | None = None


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
    walk_exit: bool = False,
    target_pips: float | None = None,
    max_hold_bars: int | None = None,
    opposite_signal: bool | None = None,
) -> StopAttribution:
    attribution = _attribute_stop(
        exit_reason=exit_reason,
        configured_stop_pips=configured_stop_pips,
        min_hold_bars=min_hold_bars,
        stop_mode=stop_mode,
        bars_held=bars_held,
        broker_stop_pips=broker_stop_pips,
        broker_stop_kind=broker_stop_kind,
        exit_distance_pips=exit_distance_pips,
        hold_end_market_close=hold_end_market_close,
        strategy_stop_replaced=strategy_stop_replaced,
        is_closed=is_closed,
    )
    if (
        not is_closed
        or min_hold_bars is None
        or min_hold_bars < 0
        or stop_mode not in ("close", "wick")
    ):
        return attribution
    applied = attribution.stop_applied
    if hold_end_market_close and stop_mode != "wick":
        return StopAttribution(
            applied,
            "The hold-end close recorded by the runner cannot occur under the deployed exit settings.",
            False,
        )
    if attribution.follows_configuration is True:
        return attribution
    if applied == "strategy_at_hold_end" or (
        exit_reason == "target" and hold_end_market_close
    ):
        return StopAttribution(applied, attribution.explanation, True)
    # The walk increments the completed-bar count before evaluating the exit.
    rule_bars_held = bars_held + int(walk_exit) if bars_held is not None else None
    during_hold = (
        rule_bars_held < min_hold_bars
        if rule_bars_held is not None
        else False
        if min_hold_bars == 0
        else None
    )
    if exit_reason == "stop":
        if applied in ("catastrophic", "failsafe") and during_hold:
            return StopAttribution(applied, attribution.explanation, True)
        if walk_exit and during_hold is not True:
            return StopAttribution(
                "strategy", "The runner recorded a strategy stop.", True
            )
        if stop_mode == "wick" and strategy_stop_replaced and applied == "strategy":
            return StopAttribution(applied, attribution.explanation, True)
        if (
            configured_stop_pips is None
            or not isfinite(configured_stop_pips)
            or configured_stop_pips <= 0
            or exit_distance_pips is None
            or not isfinite(exit_distance_pips)
        ):
            return attribution
        if during_hold is False and stop_mode == "wick":
            if exit_distance_pips > configured_stop_pips + 1:
                if (
                    min_hold_bars > 0
                    and bars_held == min_hold_bars
                    and not strategy_stop_replaced
                ):
                    return attribution
                return StopAttribution(
                    applied,
                    f"The exit was {exit_distance_pips:g} pips against entry, "
                    f"beyond the configured {configured_stop_pips:g}-pip wick stop "
                    "with no matching runner close to explain the difference.",
                    False,
                )
            if applied == "strategy":
                return StopAttribution(applied, attribution.explanation, True)
        if during_hold is False and stop_mode == "close" and applied == "strategy":
            if configured_stop_pips <= exit_distance_pips <= configured_stop_pips + 1:
                return StopAttribution(applied, attribution.explanation, True)
    elif exit_reason in ("target", "max_hold", "opposite_flip"):
        matches = None
        if during_hold:
            matches = False
        elif (
            exit_reason == "max_hold"
            and rule_bars_held is not None
            and max_hold_bars is not None
        ):
            matches = rule_bars_held >= max_hold_bars
        elif exit_reason == "opposite_flip":
            matches = False if opposite_signal is False else True if walk_exit else None
        elif (
            exit_reason == "target" and during_hold is False and target_pips is not None
        ):
            if walk_exit or (
                exit_distance_pips is not None
                and -exit_distance_pips >= target_pips - 1
            ):
                matches = True
        if matches is not None:
            verb = "matches" if matches else "conflicts with"
            return StopAttribution(
                applied,
                f"The recorded {exit_reason} exit {verb} the deployed exit settings.",
                matches,
            )
    return attribution


def _attribute_stop(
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
    if stop_mode == "wick" and hold_end_market_close:
        if min_hold_bars == 0:
            return StopAttribution(
                "strategy",
                "The runner logged a market close before attaching exit orders, "
                f"with the exit {exit_distance_pips:g} pips against entry.",
                True,
            )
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
