"""One ledger call for every backend LLM or paid-API call.

`UsageLedger.record` writes one `provider_runs` row (counts, ids, model, status —
never prompt, transcript, answer, or snippet text), prices it from the checked-in
price file, and atomically adds its tokens and cost to the workspace's monthly
`usage_limits` totals with one `UPDATE ... SET x = x + :n ... RETURNING`.

The call has already happened and been billed, so recording never drops usage.
When a record takes a total over its cap, the row is flagged `over_cap`, the
session is committed so a caller's rollback cannot lose the billed usage, and
`WorkspaceQuotaExceeded` is raised so the caller does not use the result.
"""

from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.observability.cost import CostEstimate, estimate_provider_cost
from app.core.observability.tracing import get_request_id, get_trace_id
from app.core.settings import Settings
from app.db.base import utcnow
from app.db.models import ProviderRun
from app.db.models.usage import UsageLimit
from app.services.usage import WorkspaceQuotaExceeded, current_period

LedgerSource = Literal["api", "web"]

_ID_MAX = 64
# Metadata may carry ids, codes, counts, and flags. Anything that reads like content
# is dropped: a key naming text, or a string that is long or contains whitespace.
_TEXT_KEYS = frozenset(
    {
        "answer",
        "content",
        "instructions",
        "prompt",
        "question",
        "raw_text",
        "snippet",
        "source_url",
        "text",
        "title",
        "transcript",
        "url",
        "user_input",
    }
)
_META_STR_MAX = 128
_META_LIST_MAX = 50
_META_DEPTH = 3


def safe_metadata(values: dict[str, Any] | None) -> dict[str, Any]:
    """Keys merged into `metadata_json`: never prompt, transcript, answer, or snippet text."""
    out: dict[str, Any] = {}
    for key, value in (values or {}).items():
        cleaned = _safe_value(str(key), value, depth=0)
        if cleaned is not _DROP:
            out[str(key)] = cleaned
    return out


_DROP = object()


def _safe_value(key: str, value: Any, *, depth: int) -> Any:
    if key.lower() in _TEXT_KEYS or depth > _META_DEPTH:
        return _DROP
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        if len(value) > _META_STR_MAX or any(ch.isspace() for ch in value):
            return _DROP
        return value
    if isinstance(value, (list, tuple)):
        items = [_safe_value(key, item, depth=depth + 1) for item in value[:_META_LIST_MAX]]
        return [item for item in items if item is not _DROP]
    if isinstance(value, dict):
        nested = {
            str(k): _safe_value(str(k), v, depth=depth + 1) for k, v in value.items()
        }
        return {k: v for k, v in nested.items() if v is not _DROP}
    return _DROP


def ledger_idempotency_key(workspace_id: uuid.UUID, operation: str, request_hash: str) -> str:
    """Workspace-scoped key for a call a service already dedupes on `request_hash`."""
    raw = f"{workspace_id}|{operation}|{request_hash}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _insert_for(session: AsyncSession) -> Any:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert
    if dialect == "sqlite":
        return sqlite_insert
    msg = f"UsageLedger does not support the {dialect} dialect"
    raise RuntimeError(msg)


def _clip(value: str | None) -> str | None:
    return value[:_ID_MAX] if value else None


class UsageLedger:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def record(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID | None = None,
        provider: str,
        model: str,
        operation: str,
        request_hash: str,
        prompt_version: str = "",
        token_in: int | None = None,
        token_out: int | None = None,
        token_cached: int | None = None,
        token_thinking: int | None = None,
        tokens_estimated: bool = False,
        unit_count: int | None = None,
        latency_ms: int | None = None,
        status: str = "succeeded",
        attempt: int = 1,
        source: LedgerSource = "api",
        request_id: str | None = None,
        trace_id: str | None = None,
        idempotency_key: str | None = None,
        metadata_json: dict[str, Any] | None = None,
        period: str | None = None,
    ) -> ProviderRun:
        if idempotency_key:
            existing = await self._find_by_key(idempotency_key)
            if existing is not None:
                return existing

        estimate = estimate_provider_cost(
            provider=provider,
            model=model,
            token_in=token_in,
            token_out=token_out,
            token_cached=token_cached,
            token_thinking=token_thinking,
            unit_count=unit_count,
        )
        meta = dict(metadata_json or {})
        meta.setdefault("cost_estimate_version", estimate.estimate_version)
        meta.setdefault("cost_is_estimate", True)
        meta.setdefault("cost_disclaimer", estimate.disclaimer)

        run_id = await self._insert_run(
            {
                "id": uuid.uuid4(),
                "workspace_id": workspace_id,
                "user_id": user_id,
                "provider": provider,
                "model": model,
                "operation": operation,
                "request_hash": request_hash,
                "prompt_version": prompt_version,
                "token_in": token_in,
                "token_out": token_out,
                "token_cached": token_cached,
                "token_thinking": token_thinking,
                "tokens_estimated": bool(tokens_estimated),
                "unit_count": unit_count,
                "cost_estimate_usd": estimate.estimate_usd,
                "price_version": estimate.price_version,
                "price_status": estimate.price_status,
                "latency_ms": latency_ms,
                "status": status,
                "attempt": max(1, int(attempt)),
                "source": source,
                "request_id": _clip(request_id or get_request_id()),
                "trace_id": _clip(trace_id or get_trace_id()),
                "idempotency_key": idempotency_key,
                "metadata_json": meta,
                "created_at": utcnow(),
            }
        )
        if run_id is None:
            # A concurrent record with the same key won the insert: add nothing.
            assert idempotency_key is not None
            existing = await self._find_by_key(idempotency_key)
            assert existing is not None
            return existing

        run = await self._session.get(ProviderRun, run_id)
        assert run is not None
        quota_error = await self._add_to_totals(
            workspace_id=workspace_id,
            period=period or current_period(),
            estimate=estimate,
        )
        if quota_error is not None:
            run.metadata_json = {**meta, "over_cap": True}
            await self._session.flush()
            # Keep the billed usage even though the caller will now roll back.
            await self._session.commit()
            raise quota_error
        return run

    async def annotate(
        self, ledger_id: uuid.UUID | None, metadata: dict[str, Any] | None
    ) -> ProviderRun | None:
        """Merge service metadata (counts, ids, codes) into a row. Never adds text."""
        if ledger_id is None:
            return None
        run = await self._session.get(ProviderRun, ledger_id)
        if run is None:
            return None
        extra = safe_metadata(metadata)
        if extra:
            run.metadata_json = {**(run.metadata_json or {}), **extra}
            await self._session.flush()
        return run

    async def _find_by_key(self, idempotency_key: str) -> ProviderRun | None:
        result = await self._session.execute(
            select(ProviderRun).where(ProviderRun.idempotency_key == idempotency_key)
        )
        return result.scalar_one_or_none()

    async def _insert_run(self, values: dict[str, Any]) -> uuid.UUID | None:
        """Insert the row; with a key, a duplicate is skipped (returns None)."""
        await self._session.flush()
        insert = _insert_for(self._session)
        stmt = insert(ProviderRun).values(**values)
        if values["idempotency_key"]:
            stmt = stmt.on_conflict_do_nothing(index_elements=["idempotency_key"])
        result = await self._session.execute(stmt.returning(ProviderRun.id))
        return result.scalar_one_or_none()

    async def _ensure_period_row(self, workspace_id: uuid.UUID, period: str) -> None:
        insert = _insert_for(self._session)
        now = utcnow()
        stmt = (
            insert(UsageLimit)
            .values(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                period=period,
                jobs_used=0,
                tokens_used=0,
                requests_used=0,
                estimated_spend_usd=Decimal("0"),
                jobs_cap=self._settings.usage_workspace_jobs_cap,
                tokens_cap=self._settings.usage_workspace_tokens_cap,
                requests_cap=self._settings.usage_workspace_requests_cap,
                spend_cap_usd=Decimal(str(self._settings.usage_workspace_spend_cap_usd)),
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["workspace_id", "period"])
        )
        await self._session.execute(stmt)

    async def _add_to_totals(
        self,
        *,
        workspace_id: uuid.UUID,
        period: str,
        estimate: CostEstimate,
    ) -> WorkspaceQuotaExceeded | None:
        """One atomic increment; returns the quota error to raise when now over a cap."""
        await self._ensure_period_row(workspace_id, period)
        tokens = estimate.total_tokens
        spend = Decimal(str(estimate.estimate_usd or 0))
        stmt = (
            update(UsageLimit)
            .where(UsageLimit.workspace_id == workspace_id, UsageLimit.period == period)
            .values(
                tokens_used=UsageLimit.tokens_used + tokens,
                estimated_spend_usd=UsageLimit.estimated_spend_usd + spend,
                requests_used=UsageLimit.requests_used + 1,
                updated_at=utcnow(),
            )
            .returning(
                UsageLimit.tokens_used,
                UsageLimit.tokens_cap,
                UsageLimit.estimated_spend_usd,
                UsageLimit.spend_cap_usd,
            )
            .execution_options(synchronize_session="fetch")
        )
        row = (await self._session.execute(stmt)).one()
        tokens_used, tokens_cap, spent, spend_cap = row
        if tokens_used > tokens_cap:
            return WorkspaceQuotaExceeded(
                "WORKSPACE_TOKEN_QUOTA_EXCEEDED",
                "Workspace token quota exceeded for this period.",
            )
        if Decimal(str(spent)) > Decimal(str(spend_cap)):
            return WorkspaceQuotaExceeded(
                "WORKSPACE_SPEND_QUOTA_EXCEEDED",
                "Workspace estimated spend cap reached for this period.",
            )
        return None
