"""Bounded async retry with exponential backoff for retryable provider errors."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.ai.errors import ProviderError, ProviderResponseInvalid, ProviderTemporarilyUnavailable

logger = logging.getLogger(__name__)

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "thinking_tokens")


def _add(a: int | None, b: int | None) -> int | None:
    if a is None and b is None:
        return None
    return (a or 0) + (b or 0)


def merge_usage(final: Any, earlier: list[Any], *, attempts: int) -> Any:
    """Fold billed tokens of earlier (malformed) responses into `final`; set attempts."""
    if final is None or not dataclasses.is_dataclass(final):
        return final
    names = {f.name for f in dataclasses.fields(final)}
    changes: dict[str, Any] = {}
    for name in _TOKEN_FIELDS:
        if name not in names:
            continue
        total = getattr(final, name)
        for usage in earlier:
            total = _add(total, getattr(usage, name, None))
        changes[name] = total
    if "tokens_estimated" in names and any(
        bool(getattr(u, "tokens_estimated", False)) for u in earlier
    ):
        changes["tokens_estimated"] = True
    if "attempts" in names:
        changes["attempts"] = max(1, attempts)
    return dataclasses.replace(final, **changes)  # type: ignore[type-var]


def _fold_result[T](result: T, *, attempts: int, billed: list[Any]) -> T:
    if attempts <= 1 and not billed:
        return result
    usage = getattr(result, "usage", None)
    if usage is None or not dataclasses.is_dataclass(result):
        return result
    merged = merge_usage(usage, billed, attempts=attempts)
    return dataclasses.replace(result, usage=merged)  # type: ignore[type-var]


def _mark_failed(exc: ProviderError, *, attempts: int, billed: list[Any]) -> None:
    """Carry what the failed call cost so the metering layer can record it."""
    exc.attempts = max(1, attempts)  # type: ignore[attr-defined]
    if billed:
        exc.billed_usage = merge_usage(  # type: ignore[attr-defined]
            billed[-1], billed[:-1], attempts=attempts
        )


def _note_billed(exc: ProviderError, billed: list[Any]) -> None:
    usage = getattr(exc, "usage", None)
    if usage is not None:
        billed.append(usage)


async def with_bounded_retry[T](
    operation: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    base_delay_seconds: float = 0.05,
    provider: str | None = None,
    schema_clarification: Callable[[], Awaitable[T]] | None = None,
    use_circuit_breaker: bool = True,
) -> T:
    """
    Retry retryable provider errors up to max_retries times.

    Malformed structured responses get at most one schema-clarification attempt
    (via schema_clarification), then fail closed — never switch providers.
    Circuit breaker trips on repeated timeout/429-class failures.

    Every provider call counts as an attempt. A malformed response was billed, so
    its tokens (adapters attach them as `exc.usage`) are added to the returned
    result's usage. A failure carries `exc.attempts` (and `exc.billed_usage`).
    """
    # Lazy import avoids circular import: ai → retry → observability → policies → ai.
    from app.core.observability.circuit_breaker import get_circuit_breaker

    attempts = 0
    calls = 0
    billed: list[Any] = []
    last_error: ProviderError | None = None
    clarification_used = False
    breaker = get_circuit_breaker() if use_circuit_breaker else None
    breaker_key = (provider or "unknown").strip().lower()

    while attempts <= max_retries:
        if breaker is not None:
            breaker.before_call(breaker_key)
        calls += 1
        try:
            result = await operation()
        except ProviderResponseInvalid as exc:
            last_error = exc
            _note_billed(exc, billed)
            if breaker is not None:
                breaker.record_failure(breaker_key, retryable=False)
            if clarification_used or schema_clarification is None:
                _mark_failed(exc, attempts=calls, billed=billed)
                raise
            clarification_used = True
            logger.info(
                "provider_schema_clarification",
                extra={"provider": provider or exc.provider, "attempt": attempts},
            )
            calls += 1
            try:
                result = await schema_clarification()
            except ProviderError as clarify_exc:
                if isinstance(clarify_exc, ProviderResponseInvalid):
                    _note_billed(clarify_exc, billed)
                _mark_failed(clarify_exc, attempts=calls, billed=billed)
                raise
            else:
                if breaker is not None:
                    breaker.record_success(breaker_key)
                return _fold_result(result, attempts=calls, billed=billed)
        except ProviderTemporarilyUnavailable as exc:
            last_error = exc
            if breaker is not None:
                breaker.record_failure(breaker_key, retryable=True)
            if attempts >= max_retries:
                _mark_failed(exc, attempts=calls, billed=billed)
                raise
            delay = base_delay_seconds * (2**attempts)
            logger.info(
                "provider_retry_backoff",
                extra={
                    "provider": provider or exc.provider,
                    "attempt": attempts,
                    "delay_seconds": delay,
                    "code": exc.code,
                },
            )
            await asyncio.sleep(delay)
            attempts += 1
            continue
        except ProviderError as exc:
            # Non-retryable (401, refusal, config) — fail immediately.
            if breaker is not None:
                breaker.record_failure(breaker_key, retryable=False)
            _mark_failed(exc, attempts=calls, billed=billed)
            raise
        else:
            if breaker is not None:
                breaker.record_success(breaker_key)
            return _fold_result(result, attempts=calls, billed=billed)

    assert last_error is not None
    raise last_error
