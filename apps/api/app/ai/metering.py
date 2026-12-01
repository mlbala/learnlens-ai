"""Metered model wrappers: one ledger row per provider call made through the factory.

`build_text_model` returns `GuardedTextModel(MeteredTextModel(adapter))` and
`build_embedding_model` returns `MeteredEmbeddingModel(adapter)`. Each call reads
the payer from `llm_call_context`, times the call, and writes one `provider_runs`
row on its own short DB session, committed at once, so a later rollback of the
request cannot erase a billed call. Rows hold counts, ids, and status only.

A real provider with no context fails closed with `UNMETERED_LLM_CALL` before any
network request. The fake provider with no context (offline unit tests, or inside
`metering_disabled`) runs unmetered.

Before the adapter runs, the call reserves its worst case on the same short-session
pattern (session 12): input tokens are `ceil(chars / 4)` over the instructions, user
input, and evidence (or the texts to embed), output tokens are `max_output_tokens`.
A call that could pass a workspace cap writes a `refused_budget` row and raises
`WorkspaceQuotaExceeded` without calling the adapter. However the call ends, its
ledger row settles the reservation.

Each metered call runs inside one `gen_ai.call` span (session 14) carrying the
OpenTelemetry GenAI attributes (`gen_ai.system`, `gen_ai.request.model`,
`gen_ai.operation.name`, `gen_ai.usage.*_tokens`) and `learnlens.cost_usd`,
`learnlens.price_status`, `learnlens.attempt`, `learnlens.ledger_id`. A failure
records its error code. The ledger row stores the span's trace id, so every call of
one request shares one trace. Spans hold ids, counts, model names, and cost only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

import anyio

from app.ai.contracts import (
    EmbeddingModel,
    EmbeddingResult,
    ModelCapabilities,
    ModelRequest,
    ModelResult,
    TextModel,
)
from app.ai.errors import UnmeteredLlmCall
from app.core.observability.llm_context import (
    LlmCallContext,
    current_llm_context,
    metering_disabled_reason,
)
from app.core.observability.tracing import Span, get_trace_id, start_span
from app.core.settings import Settings

if TYPE_CHECKING:
    from app.db.models import ProviderRun
    from app.services.usage_ledger import Reservation

logger = logging.getLogger(__name__)

OFFLINE_PROVIDER = "fake"
EMBED_INDEX = "embed.index"
EMBED_QUERY = "embed.query"
GEN_AI_SPAN = "gen_ai.call"


def resolve_llm_context(provider: str) -> LlmCallContext | None:
    """The context to bill, or None for an unmetered fake call. Never None for real."""
    is_fake = provider.strip().lower() == OFFLINE_PROVIDER
    disabled = metering_disabled_reason()
    if disabled is not None:
        if is_fake:
            return None
        raise UnmeteredLlmCall(
            "Metering can be disabled only for the fake provider.",
            provider=provider,
            details={"error_kind": "metering_disabled_real_provider"},
        )
    ctx = current_llm_context()
    if ctx is None:
        if is_fake:
            return None
        raise UnmeteredLlmCall(
            "LLM call has no llm_call_context; refusing to call an unmetered provider.",
            provider=provider,
            details={"error_kind": "missing_llm_context"},
        )
    if ctx.session_factory is None:
        raise UnmeteredLlmCall(
            "llm_call_context has no ledger session factory.",
            provider=provider,
            details={"error_kind": "missing_ledger_session"},
        )
    return ctx


def _hash(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    return str(code) if isinstance(code, str) and code else type(exc).__name__


def _gen_ai_span(ctx: LlmCallContext, *, provider: str, model: str, operation: str) -> Any:
    """One `gen_ai.call` span; a child of the request span, else rooted in the ctx's trace."""
    return start_span(
        GEN_AI_SPAN,
        trace_id=ctx.trace_id,
        **{
            "gen_ai.system": provider,
            "gen_ai.request.model": model,
            "gen_ai.operation.name": operation,
        },
    )


def _trace_id(ctx: LlmCallContext) -> str | None:
    """The trace the ledger row joins: the open `gen_ai.call` span's, else the context's."""
    return get_trace_id() or ctx.trace_id


def _describe_call(span: Span | None, run: ProviderRun) -> None:
    """Counts, cost, and ids of the recorded call. Never prompt or answer text."""
    if span is None:
        return
    if run.token_in is not None:
        span.set_attribute("gen_ai.usage.input_tokens", int(run.token_in))
    if run.token_out is not None:
        span.set_attribute("gen_ai.usage.output_tokens", int(run.token_out))
    span.set_attribute("learnlens.cost_usd", float(run.cost_estimate_usd or 0.0))
    span.set_attribute("learnlens.price_status", run.price_status or "")
    span.set_attribute("learnlens.attempt", int(run.attempt))
    span.set_attribute("learnlens.ledger_id", str(run.id))


def _record_failure(span: Span, code: str) -> None:
    """The error code only (the span's error status); never the exception's message."""
    span.record_error(code)


def _call_metadata(ctx: LlmCallContext, **extra: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {**ctx.metadata, **extra}
    if ctx.root_operation:
        metadata["root_operation"] = ctx.root_operation
    return metadata


async def _write_row(
    ctx: LlmCallContext,
    settings: Settings,
    *,
    provider: str,
    model: str,
    operation: str,
    request_hash: str,
    prompt_version: str,
    token_in: int | None,
    token_out: int | None,
    token_cached: int | None,
    token_thinking: int | None,
    tokens_estimated: bool,
    latency_ms: int,
    status: str,
    attempt: int,
    metadata: dict[str, Any],
    reservation: Reservation | None = None,
    span: Span | None = None,
) -> uuid.UUID:
    """Insert and commit one row on a fresh session, settling `reservation`.

    Quota errors propagate.
    """
    # Lazy import: services import the ai package, so a top-level import would cycle.
    from app.services.usage_ledger import UsageLedger

    async with ctx.session_factory() as session:
        try:
            run = await UsageLedger(session, settings).record(
                reservation=reservation,
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider=provider,
                model=model,
                operation=operation,
                request_hash=request_hash,
                prompt_version=prompt_version,
                token_in=token_in,
                token_out=token_out,
                token_cached=token_cached,
                token_thinking=token_thinking,
                tokens_estimated=tokens_estimated,
                latency_ms=latency_ms,
                status=status,
                attempt=attempt,
                source="api",
                request_id=ctx.request_id,
                trace_id=_trace_id(ctx),
                metadata_json=metadata,
            )
            # Read before commit: a commit may expire the row's attributes.
            run_id = run.id
            _describe_call(span, run)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        return run_id


def text_input_chars(request: ModelRequest) -> int:
    """Characters the provider is sent: instructions, user input, and evidence."""
    evidence = (
        json.dumps(request.evidence, ensure_ascii=False, default=str) if request.evidence else ""
    )
    return len(request.instructions) + len(request.user_input) + len(evidence)


async def _reserve(
    ctx: LlmCallContext,
    settings: Settings,
    *,
    provider: str,
    model: str,
    input_chars: int,
    max_output_tokens: int,
    operation: str,
    request_hash: str,
    prompt_version: str,
    metadata: dict[str, Any],
    span: Span | None = None,
) -> Reservation:
    """Hold the call's worst case, or write a `refused_budget` row and raise."""
    from app.services.usage import WorkspaceQuotaExceeded
    from app.services.usage_ledger import UsageLedger, estimate_tokens

    async with ctx.session_factory() as session:
        try:
            reservation = await UsageLedger(session, settings).reserve(
                workspace_id=ctx.workspace_id,
                provider=provider,
                model=model,
                token_in=estimate_tokens(input_chars),
                token_out=max(0, int(max_output_tokens)),
            )
            await session.commit()
            return reservation
        except WorkspaceQuotaExceeded as refused:
            await session.rollback()
            error = refused
        except BaseException:
            await session.rollback()
            raise

    async with ctx.session_factory() as session:
        try:
            refusal_id = await UsageLedger(session, settings).record_refusal(
                workspace_id=ctx.workspace_id,
                user_id=ctx.user_id,
                provider=provider,
                model=model,
                operation=operation,
                request_hash=request_hash,
                prompt_version=prompt_version,
                refusal_code=error.code,
                request_id=ctx.request_id,
                trace_id=_trace_id(ctx),
                metadata_json=metadata,
            )
            await session.commit()
            if span is not None:
                span.set_attribute("learnlens.ledger_id", str(refusal_id))
        except Exception:  # noqa: BLE001 — the refusal itself must still reach the caller
            await session.rollback()
            logger.exception("llm_ledger_refusal_row_not_written")
    logger.info(
        "llm_call_refused_budget",
        extra={"provider": provider, "model": model, "operation": operation, "code": error.code},
    )
    raise error


async def _settle_interrupted(
    ctx: LlmCallContext, settings: Settings, reservation: Reservation, **fields: Any
) -> None:
    """Settle a call that ended without a result or an error (cancellation)."""
    span = fields.get("span")
    if span is not None:
        _record_failure(span, "cancelled")
    try:
        with anyio.CancelScope(shield=True):
            await _write_row(
                ctx,
                settings,
                token_in=None,
                token_out=None,
                token_cached=None,
                token_thinking=None,
                tokens_estimated=False,
                status="failed",
                attempt=1,
                reservation=reservation,
                **fields,
            )
    except Exception:  # noqa: BLE001 — the sweep releases the reservation later
        logger.exception("llm_ledger_reservation_not_settled")


async def _write_failed_row(
    ctx: LlmCallContext,
    settings: Settings,
    exc: Exception,
    **fields: Any,
) -> uuid.UUID | None:
    """Record a failed call. Never masks the provider error the caller must see."""
    from app.services.usage import WorkspaceQuotaExceeded

    billed = getattr(exc, "billed_usage", None)
    try:
        return await _write_row(
            ctx,
            settings,
            token_in=getattr(billed, "input_tokens", None),
            token_out=getattr(billed, "output_tokens", None),
            token_cached=getattr(billed, "cached_tokens", None),
            token_thinking=getattr(billed, "thinking_tokens", None),
            tokens_estimated=bool(getattr(billed, "tokens_estimated", False)),
            status="failed",
            attempt=int(getattr(exc, "attempts", 1) or 1),
            **fields,
        )
    except WorkspaceQuotaExceeded:
        # The row is committed and flagged over_cap; the provider error still wins.
        return None
    except Exception:  # noqa: BLE001 — recording must not hide the original failure
        logger.exception("llm_ledger_failed_row_not_written")
        return None


class MeteredTextModel:
    """TextModel decorator: one ledger row per generate_structured call."""

    def __init__(self, inner: TextModel, *, settings: Settings) -> None:
        self._inner = inner
        self._settings = settings

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model(self) -> str:
        return self._inner.model

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._inner.capabilities

    async def generate_structured(self, request: ModelRequest) -> ModelResult:
        ctx = resolve_llm_context(self.provider)
        if ctx is None:
            return await self._inner.generate_structured(request)

        operation = ctx.operation or request.purpose
        with _gen_ai_span(
            ctx, provider=self.provider, model=self.model, operation=operation
        ) as span:
            try:
                return await self._metered(ctx, request, operation, span)
            except Exception as exc:
                _record_failure(span, _error_code(exc))
                raise

    async def _metered(
        self, ctx: LlmCallContext, request: ModelRequest, operation: str, span: Span
    ) -> ModelResult:
        request_hash = _hash(
            "text",
            self.provider,
            self.model,
            request.purpose,
            request.prompt_version,
            request.instructions,
            request.user_input,
        )
        metadata = _call_metadata(ctx, purpose=request.purpose)
        reservation = await _reserve(
            ctx,
            self._settings,
            provider=self.provider,
            model=self.model,
            input_chars=text_input_chars(request),
            max_output_tokens=request.max_output_tokens,
            operation=operation,
            request_hash=request_hash,
            prompt_version=request.prompt_version,
            metadata=metadata,
            span=span,
        )
        started = time.perf_counter()
        settled = False
        try:
            try:
                result = await self._inner.generate_structured(request)
            except Exception as exc:
                settled = True
                metadata["error_code"] = _error_code(exc)
                failed_id = await _write_failed_row(
                    ctx,
                    self._settings,
                    exc,
                    provider=self.provider,
                    model=self.model,
                    operation=operation,
                    request_hash=request_hash,
                    prompt_version=request.prompt_version,
                    latency_ms=_elapsed_ms(started),
                    metadata=metadata,
                    reservation=reservation,
                    span=span,
                )
                _attach_ledger_id(exc, failed_id)
                raise

            settled = True
            usage = result.usage
            ledger_id = await _write_row(
                ctx,
                self._settings,
                provider=usage.provider or self.provider,
                model=usage.model or self.model,
                operation=operation,
                request_hash=request_hash,
                prompt_version=request.prompt_version,
                token_in=usage.input_tokens,
                token_out=usage.output_tokens,
                token_cached=usage.cached_tokens,
                token_thinking=usage.thinking_tokens,
                tokens_estimated=usage.tokens_estimated,
                latency_ms=_elapsed_ms(started),
                status="succeeded",
                attempt=usage.attempts,
                metadata=metadata,
                reservation=reservation,
                span=span,
            )
            return dataclasses.replace(
                result, usage=dataclasses.replace(usage, ledger_id=ledger_id)
            )
        finally:
            if not settled:
                await _settle_interrupted(
                    ctx,
                    self._settings,
                    reservation,
                    provider=self.provider,
                    model=self.model,
                    operation=operation,
                    request_hash=request_hash,
                    prompt_version=request.prompt_version,
                    latency_ms=_elapsed_ms(started),
                    metadata={**metadata, "error_code": "cancelled"},
                    span=span,
                )

    async def health(self) -> dict[str, str]:
        return await self._inner.health()


class MeteredEmbeddingModel:
    """EmbeddingModel decorator: one ledger row per embedding batch."""

    def __init__(self, inner: EmbeddingModel, *, settings: Settings) -> None:
        self._inner = inner
        self._settings = settings

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model(self) -> str:
        return self._inner.model

    @property
    def profile_id(self) -> str:
        return self._inner.profile_id

    @property
    def dimensions(self) -> int:
        return self._inner.dimensions

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._inner.capabilities

    async def embed_documents_with_usage(self, texts: list[str]) -> EmbeddingResult:
        return await self._metered(texts, fallback_operation=EMBED_INDEX)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return (await self._metered(texts, fallback_operation=EMBED_INDEX)).vectors

    async def embed_query(self, text: str) -> list[float]:
        return (await self._metered([text], fallback_operation=EMBED_QUERY)).vectors[0]

    async def _metered(self, texts: list[str], *, fallback_operation: str) -> EmbeddingResult:
        ctx = resolve_llm_context(self.provider)
        if ctx is None:
            return await self._inner.embed_documents_with_usage(texts)

        operation = ctx.operation or fallback_operation
        with _gen_ai_span(
            ctx, provider=self.provider, model=self.model, operation=operation
        ) as span:
            try:
                return await self._embed(ctx, texts, fallback_operation, operation, span)
            except Exception as exc:
                _record_failure(span, _error_code(exc))
                raise

    async def _embed(
        self,
        ctx: LlmCallContext,
        texts: list[str],
        fallback_operation: str,
        operation: str,
        span: Span,
    ) -> EmbeddingResult:
        request_hash = _hash("embed", self.provider, self.model, self.profile_id, *texts)
        metadata = _call_metadata(ctx, embed_kind=fallback_operation, input_count=len(texts))
        reservation = await _reserve(
            ctx,
            self._settings,
            provider=self.provider,
            model=self.model,
            input_chars=sum(len(text) for text in texts),
            max_output_tokens=0,
            operation=operation,
            request_hash=request_hash,
            prompt_version="",
            metadata=metadata,
            span=span,
        )
        started = time.perf_counter()
        settled = False
        try:
            try:
                result = await self._inner.embed_documents_with_usage(texts)
            except Exception as exc:
                settled = True
                metadata["error_code"] = _error_code(exc)
                failed_id = await _write_failed_row(
                    ctx,
                    self._settings,
                    exc,
                    provider=self.provider,
                    model=self.model,
                    operation=operation,
                    request_hash=request_hash,
                    prompt_version="",
                    latency_ms=_elapsed_ms(started),
                    metadata=metadata,
                    reservation=reservation,
                    span=span,
                )
                _attach_ledger_id(exc, failed_id)
                raise

            settled = True
            usage = result.usage
            await _write_row(
                ctx,
                self._settings,
                provider=usage.provider or self.provider,
                model=usage.model or self.model,
                operation=operation,
                request_hash=request_hash,
                prompt_version="",
                token_in=usage.input_tokens,
                token_out=None,
                token_cached=None,
                token_thinking=None,
                tokens_estimated=usage.tokens_estimated,
                latency_ms=_elapsed_ms(started),
                status="succeeded",
                attempt=usage.attempts,
                metadata=metadata,
                reservation=reservation,
                span=span,
            )
            return result
        finally:
            if not settled:
                await _settle_interrupted(
                    ctx,
                    self._settings,
                    reservation,
                    provider=self.provider,
                    model=self.model,
                    operation=operation,
                    request_hash=request_hash,
                    prompt_version="",
                    latency_ms=_elapsed_ms(started),
                    metadata={**metadata, "error_code": "cancelled"},
                    span=span,
                )

    async def health(self) -> dict[str, str]:
        return await self._inner.health()


def ledger_id_of(exc: BaseException) -> uuid.UUID | None:
    """The failed call's ledger row id, when the metered layer recorded one."""
    value = getattr(exc, "ledger_id", None)
    return value if isinstance(value, uuid.UUID) else None


def _attach_ledger_id(exc: Exception, ledger_id: uuid.UUID | None) -> None:
    if ledger_id is None:
        return
    try:
        exc.ledger_id = ledger_id  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover — exceptions with __slots__
        pass


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
