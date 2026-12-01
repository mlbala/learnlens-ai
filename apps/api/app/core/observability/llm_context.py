"""Who pays for an LLM or embedding call: one contextvar set per request or Celery task.

Routes and tasks open `llm_call_context(...)` once. Services may nest it to name a
sub-operation (`lesson_chat.judge` inside `lesson_chat`); a nested context changes
only the operation and may add ids to the row's metadata. Adapters never see this.

`metering_disabled(reason)` lets offline eval and the guardrails harness run the
fake provider with no workspace. It never covers a real provider.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from app.core.observability.tracing import get_request_id, get_trace_id

_ID_MAX = 64
_OPERATION_MAX = 64


class LlmContextError(RuntimeError):
    """A nested context tried to change who pays."""


@dataclass(frozen=True)
class LlmCallContext:
    workspace_id: uuid.UUID
    user_id: uuid.UUID | None
    operation: str
    request_id: str | None = None
    trace_id: str | None = None
    # Ids only (thread_id, video_id, job_id...). Lands in provider_runs.metadata_json.
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    # Where ledger rows are written: an async_sessionmaker, opened per row.
    session_factory: Any = None
    # The outermost operation (`lesson_chat` while `lesson_chat.judge` runs). Nested
    # contexts keep it, so the usage page can name the request each call belonged to.
    root_operation: str = ""


_current: ContextVar[LlmCallContext | None] = ContextVar("learnlens_llm_ctx", default=None)
_disabled: ContextVar[str | None] = ContextVar("learnlens_llm_metering_disabled", default=None)


def _clip(value: str | None, limit: int = _ID_MAX) -> str | None:
    return value[:limit] if value else None


def _id_metadata(values: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep id-like values only: UUIDs, ints, and short tokens. Never free text."""
    out: dict[str, str] = {}
    for key, value in (values or {}).items():
        if value is None:
            continue
        if isinstance(value, uuid.UUID):
            out[str(key)] = str(value)
        elif isinstance(value, int) and not isinstance(value, bool):
            out[str(key)] = str(value)
        elif isinstance(value, str) and value and len(value) <= _ID_MAX and " " not in value:
            out[str(key)] = value
    return out


def current_llm_context() -> LlmCallContext | None:
    return _current.get()


def metering_disabled_reason() -> str | None:
    return _disabled.get()


@asynccontextmanager
async def llm_call_context(
    workspace_id: uuid.UUID,
    user_id: uuid.UUID | None,
    operation: str,
    request_id: str | None = None,
    trace_id: str | None = None,
    *,
    session_factory: Any = None,
    metadata: Mapping[str, Any] | None = None,
) -> AsyncIterator[LlmCallContext]:
    """Bind the payer for every model call made inside. Nested: operation only."""
    parent = _current.get()
    if parent is not None:
        if parent.workspace_id != workspace_id or parent.user_id != user_id:
            msg = "A nested llm_call_context may change only the operation."
            raise LlmContextError(msg)
        ctx = _nested(parent, operation, metadata)
    else:
        ctx = LlmCallContext(
            workspace_id=workspace_id,
            user_id=user_id,
            operation=operation[:_OPERATION_MAX],
            request_id=_clip(request_id or get_request_id()),
            trace_id=_clip(trace_id or get_trace_id()),
            metadata=MappingProxyType(_id_metadata(metadata)),
            session_factory=session_factory,
            root_operation=operation[:_OPERATION_MAX],
        )
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)


@asynccontextmanager
async def llm_operation(operation: str, **ids: Any) -> AsyncIterator[LlmCallContext | None]:
    """Name a sub-operation inside the current context. A no-op when there is none."""
    parent = _current.get()
    if parent is None:
        yield None
        return
    token = _current.set(_nested(parent, operation, ids))
    try:
        yield _current.get()
    finally:
        _current.reset(token)


def _nested(
    parent: LlmCallContext, operation: str, metadata: Mapping[str, Any] | None
) -> LlmCallContext:
    merged = {**parent.metadata, **_id_metadata(metadata)}
    return replace(
        parent,
        operation=operation[:_OPERATION_MAX],
        metadata=MappingProxyType(merged),
    )


@contextmanager
def metering_disabled(reason: str) -> Iterator[None]:
    """Offline eval / harness only. MeteredTextModel still refuses any non-fake provider."""
    token = _disabled.set(reason or "unspecified")
    try:
        yield
    finally:
        _disabled.reset(token)
