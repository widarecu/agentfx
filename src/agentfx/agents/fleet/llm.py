"""Shared Anthropic SDK helper for the v0.8.x Agent Fleet.

A thin wrapper around `anthropic.messages.stream` (structured outputs
via Pydantic) with:
- Prompt caching on the static system block (saves 50-70% on
  repeat PM / QA / RA calls per Agent 3 research).
- Per-call USD accounting from `response.usage` → recorded in
  `agent_decisions` by the caller.
- Model routing driven by `settings.AGENT_<ROLE>_MODEL` env vars.
- Honest fallback: on API failure / budget skip, return an
  `LLMCallResult` whose `output` is None so the caller can emit a
  deterministic brief instead of crashing the orchestrator loop.

Why a fleet-local module and not reuse `evolution.llm_client`?
Different needs. Evolution's client owns a per-run budget state
and a 300-line Pydantic schema for genome injection. Fleet agents
each have their own schema, their budget is enforced globally by
the orchestrator (not per-call), and they want a smaller surface.

Keeping the two modules separate also means the evolution loop
can keep its stable Sonnet 4.6 default while the fleet uses the
current-generation Sonnet 5 / Haiku 4.5 / Opus 5 models.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from math import ceil
from typing import Any, TypeVar

try:
    import anthropic
except ImportError:  # pragma: no cover — the SDK is in requirements
    anthropic = None  # type: ignore

from pydantic import BaseModel, ValidationError

from agentfx.services.platform_warnings import FundingEvent

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def count_input_tokens(model: str, text: str) -> int:
    if anthropic is None or not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("Anthropic token counting is unavailable")
    with anthropic.Anthropic(timeout=20.0, max_retries=2) as client:
        try:
            return client.messages.count_tokens(
                model=model, messages=[{"role": "user", "content": text}]
            ).input_tokens
        except Exception as exc:
            if is_billing_error(exc):
                log_billing_error()
                raise RuntimeError("Anthropic billing error") from None
            raise


# ─────────────────────────────────────────────────────────────────────
# Model pricing (per the Claude API model table, 2026-10)
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ModelPricing:
    """Per-million-token USD pricing. Mirrors the evolution module's
    helper but with the current-generation entries the fleet needs."""

    input_per_mtok: float
    output_per_mtok: float

    @property
    def cache_read_per_mtok(self) -> float:
        """Cache reads cost ~10% of the base input rate."""
        return self.input_per_mtok * 0.1

    @property
    def cache_write_per_mtok(self) -> float:
        """First write to cache costs ~1.25× the base input rate."""
        return self.input_per_mtok * 1.25


MODEL_PRICING: dict[str, ModelPricing] = {
    "claude-haiku-4-5": ModelPricing(input_per_mtok=1.00, output_per_mtok=5.00),
    "claude-sonnet-4-6": ModelPricing(input_per_mtok=3.00, output_per_mtok=15.00),
    "claude-sonnet-5": ModelPricing(input_per_mtok=2.00, output_per_mtok=10.00),
    "claude-opus-4-7": ModelPricing(input_per_mtok=5.00, output_per_mtok=25.00),
    "claude-opus-4-8": ModelPricing(input_per_mtok=5.00, output_per_mtok=25.00),
    "claude-opus-5": ModelPricing(input_per_mtok=5.00, output_per_mtok=25.00),
}


def estimate_max_call_cost(
    model: str, user_chars: int, max_tokens: int, *, system_chars: int
) -> float:
    """Estimate input tokens plus schema overhead and reserve the full output cap."""
    pricing = MODEL_PRICING.get(model, MODEL_PRICING["claude-opus-5"])
    return (
        (ceil(user_chars / 3.5) + 2048) * pricing.input_per_mtok
        + ceil(system_chars / 3.5) * pricing.cache_write_per_mtok
        + max_tokens * pricing.output_per_mtok
    ) / 1_000_000


def _price_call(model: str, usage: Any) -> float:
    """Compute USD cost from an SDK usage object.

    Falls back to the Opus 5 rate if the model is unknown — better
    to over-estimate cost than silently let an unrecognised model
    bypass the daily cap.
    """
    pricing = MODEL_PRICING.get(model, MODEL_PRICING["claude-opus-5"])
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cache_creation = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    return (
        (input_tokens * pricing.input_per_mtok)
        + (output_tokens * pricing.output_per_mtok)
        + (cache_creation * pricing.cache_write_per_mtok)
        + (cache_read * pricing.cache_read_per_mtok)
    ) / 1_000_000.0


# ─────────────────────────────────────────────────────────────────────
# Result wrapper
# ─────────────────────────────────────────────────────────────────────


@dataclass
class LLMCallResult:
    """What the fleet LLM helper returns on every call.

    `output` is None when the call was skipped (no API key) or
    failed (SDK exception). Callers must branch on that and either
    retry later or fall back to a deterministic alternative — the
    orchestrator loop must never crash because of an LLM error.
    `retryable` identifies API failures eligible for backoff.

    Typed as a BaseModel subclass at the call site via `structured_call`'s
    `schema=` argument; the attribute itself is untyped on the
    dataclass to keep Python 3.11 compatibility (PEP 695 generic
    class syntax is 3.12+).
    """

    output: BaseModel | None
    reasoning: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    usd_cost: float
    skipped_reason: str | None = None
    retryable: bool = False


# ─────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────


def structured_call(
    *,
    model: str,
    system: str,
    user: str,
    schema: type[T],
    max_tokens: int = 2048,
    client: Any = None,
    max_retries: int = 4,
    log_details: bool = True,
    timeout: float | None = None,
) -> LLMCallResult:
    """Make one structured Claude call for a fleet agent.

    `schema` is a Pydantic model class; the returned `output` is an
    instance of that class (or None on failure).

    `system` is cached (prompt-caching on the static block), so
    repeat calls across days reuse the prefix cheaply. `user` is
    always fresh — put the volatile per-call context there.

    Prompt caching requires the system block to be a list of
    content parts, not a plain string. We build that shape here so
    callers can pass a plain string.
    """
    if os.environ.get("ANTHROPIC_API_KEY") is None and client is None:
        logger.info(
            "fleet.llm: no ANTHROPIC_API_KEY set; skipping call model=%s", model
        )
        return LLMCallResult(
            output=None,
            reasoning="",
            model=model,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            usd_cost=0.0,
            skipped_reason="no_api_key",
        )

    if client is None:
        if anthropic is None:
            logger.warning("fleet.llm: anthropic SDK unavailable")
            return _skipped_result(model, "no_api_key")
        # SDK retries on 408/409/429/5xx with jittered exponential
        # backoff. Bumped from 2 → 4 (Wilson 2026-10-22 — QA fell
        # back to deterministic on a transient Anthropic blip).
        # 4 retries covers ~1–2 min of API trouble before the SDK
        # gives up; the application-level retry wrapper
        # (`structured_call_with_backoff`) covers the longer tail.
        if timeout is None and not log_details:
            timeout = 90.0
        kwargs = {"timeout": timeout} if timeout is not None else {}
        client = anthropic.Anthropic(max_retries=max_retries, **kwargs)

    try:
        # Use streaming (not `messages.parse`) because Sonnet 5 with
        # adaptive extended thinking + a large `max_tokens` budget
        # can produce responses the SDK estimates > 10 min, and the
        # non-streaming `.parse()` path raises
        # `ValueError: Streaming is required...` pre-flight (seen in
        # Railway logs 2026-10-27T10:41Z). `.stream()` is a context
        # manager that returns the final completed message via
        # `.get_final_message()`. Pass the JSON schema without SDK-side
        # parsing: a cut-off JSON block can end before the stop reason
        # and usage arrive, and parsing it early would discard both.
        with client.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=[
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user}],
            output_config={
                "format": {
                    "type": "json_schema",
                    "schema": anthropic.transform_schema(schema),
                }
            },
        ) as stream:
            resp = stream.get_final_message()
    except Exception as exc:  # noqa: BLE001 — logged + wrapped
        if is_billing_error(exc):
            log_billing_error()
            return _skipped_result(model, "billing_error")
        if isinstance(exc, ValidationError):
            logger.warning(
                "fleet.llm: structured call failed model=%s pydantic_errors=%s",
                model,
                _validation_metadata(schema, exc),
            )
        elif not log_details:
            logger.warning(
                "fleet.llm: call failed model=%s err_type=%s", model, type(exc).__name__
            )
        else:
            logger.warning(
                "fleet.llm: structured call failed model=%s err_type=%s err=%s",
                model,
                type(exc).__name__,
                exc,
            )
        return _skipped_result(model, "api_failure", retryable=_is_retryable(exc))

    usage = getattr(resp, "usage", None)
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    usd = _price_call(model, usage) if usage is not None else 0.0
    truncated = getattr(resp, "stop_reason", None) == "max_tokens"

    return LLMCallResult(
        output=_extract_parsed(resp, schema, output_tokens=output_tokens),
        reasoning="" if truncated else _extract_reasoning(resp),
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        usd_cost=usd,
        skipped_reason="max_tokens" if truncated else None,
    )


def log_billing_error() -> None:
    logger.warning(
        "fleet.llm: Anthropic billing error", extra=FundingEvent.BILLING.log_extra
    )


def is_billing_error(exc: Exception) -> bool:
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(error, dict) and error.get("type") == "billing_error":
        return True
    status = getattr(exc, "status_code", None)
    if status == 402:
        return True
    message = error.get("message", "") if isinstance(error, dict) else ""
    return status == 400 and any(
        word in f"{message} {exc}".lower()
        for word in ("credit balance", "billing", "spend limit")
    )


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    return (
        not isinstance(status, int)
        or not 400 <= status < 500
        or status in (408, 409, 429)
    )


def _skipped_result(
    model: str, reason: str, *, retryable: bool = False
) -> LLMCallResult:
    return LLMCallResult(
        output=None,
        reasoning="",
        model=model,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        usd_cost=0.0,
        skipped_reason=reason,
        retryable=retryable,
    )


# Default backoff schedule for `structured_call_with_backoff`: three
# attempts after the first (fourth attempt), spaced to cover ~7
# minutes of Anthropic trouble. The SDK's own `max_retries=4` already
# covers ~1–2 min of 429/5xx bursts; this wraps a longer tail so a
# brief outage doesn't force QA into the deterministic fallback that
# surfaces to Wilson as "LLM analysis unavailable".
_DEFAULT_BACKOFF_SECONDS = (30.0, 90.0, 270.0)


def structured_call_with_backoff(
    *,
    model: str,
    system: str,
    user: str,
    schema: type[T],
    max_tokens: int = 2048,
    client: Any = None,
    backoff_seconds: tuple[float, ...] = _DEFAULT_BACKOFF_SECONDS,
    retry_on_extract_none: bool = False,
) -> LLMCallResult:
    """`structured_call` with application-level retry on transient
    API failure.

    The SDK already retries 429/5xx inside each call (max_retries=4).
    This wrapper retries the whole call on retryable API failures
    with escalating backoff, so a short Anthropic outage doesn't push
    callers into deterministic fallback.

    - `no_api_key` is NOT retried (config is unlikely to change
      inside the call window).
    - HTTP 4xx failures are not retried except 408, 409, and 429.
    - `extract_none` (model returned 200 but malformed output) is
      only retried if `retry_on_extract_none=True` — defaults to
      False because a schema-mismatch is deterministic, retrying
      just wastes cost.

    Preserves the signature of `structured_call` for the caller.
    """
    import time

    attempt = 0
    result = structured_call(
        model=model,
        system=system,
        user=user,
        schema=schema,
        max_tokens=max_tokens,
        client=client,
    )
    while attempt < len(backoff_seconds):
        reason = result.skipped_reason
        retryable = result.retryable or (
            retry_on_extract_none and reason == "extract_none"
        )
        if result.output is not None or not retryable:
            return result
        wait = backoff_seconds[attempt]
        logger.warning(
            "fleet.llm: retrying after %s (model=%s, attempt=%d/%d, wait=%.1fs)",
            reason,
            model,
            attempt + 1,
            len(backoff_seconds),
            wait,
        )
        time.sleep(wait)
        attempt += 1
        result = structured_call(
            model=model,
            system=system,
            user=user,
            schema=schema,
            max_tokens=max_tokens,
            client=client,
        )
    return result


def _schema_field_names(node: Any) -> set[str]:
    if isinstance(node, dict):
        fields = set(node.get("properties", ()))
        for child in node.values():
            fields.update(_schema_field_names(child))
        return fields
    if isinstance(node, list):
        return set().union(*(_schema_field_names(child) for child in node))
    return set()


def _validation_metadata(
    schema: type[BaseModel], *errors: ValidationError
) -> list[dict[str, Any]]:
    if not errors:
        return []
    fields = _schema_field_names(schema.model_json_schema())
    return [
        {
            "loc": tuple(
                part if isinstance(part, int) or part in fields else "<key>"
                for part in detail["loc"]
            ),
            "type": detail["type"],
        }
        for error in errors
        for detail in error.errors(
            include_url=False, include_context=False, include_input=False
        )
    ]


def _extract_parsed(resp: Any, schema: type[T], *, output_tokens: int) -> T | None:
    """Validate the SDK's parsed output, or fall back to its JSON text."""
    stop_reason = getattr(resp, "stop_reason", None)
    content = getattr(resp, "content", None) or []
    errors: list[ValidationError] = []

    def validate(value: Any, *, as_json: bool = False) -> T | None:
        if isinstance(value, schema):
            return value
        try:
            if as_json and isinstance(value, str):
                return schema.model_validate_json(value)
            if isinstance(value, dict):
                return schema.model_validate(value)
        except ValidationError as exc:
            errors.append(exc)
        return None

    if not isinstance(stop_reason, str):
        stop_reason = None
    if stop_reason in (None, "end_turn", "stop_sequence"):
        for attr in ("parsed_output", "output_parsed", "parsed"):
            if (parsed := validate(getattr(resp, attr, None))) is not None:
                return parsed

        for block in content:
            for attr in ("parsed_output", "parsed", "input"):
                if (parsed := validate(getattr(block, attr, None))) is not None:
                    return parsed
            if (
                parsed := validate(getattr(block, "text", None), as_json=True)
            ) is not None:
                return parsed

    logger.warning(
        "fleet.llm: could not extract %s from response — stop_reason=%s "
        "output_tokens=%d block_types=%s pydantic_errors=%s",
        schema.__name__,
        stop_reason,
        output_tokens,
        [getattr(block, "type", type(block).__name__) for block in content],
        _validation_metadata(schema, *errors),
    )
    return None


def _extract_reasoning(resp: Any) -> str:
    """Pull any plain text out of a response for the reasoning field.

    Fleet agents log the LLM's prose reasoning into
    `agent_decisions.reasoning_text` for Reflexion to re-read. If
    the response is pure structured output with no text blocks,
    returns an empty string.
    """
    content = getattr(resp, "content", None) or []
    chunks: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            chunks.append(text)
    return "\n".join(chunks)


__all__ = [
    "LLMCallResult",
    "ModelPricing",
    "MODEL_PRICING",
    "structured_call",
    "structured_call_with_backoff",
]
