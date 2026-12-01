"""One ledger call for every backend LLM or paid-API call.

`UsageLedger.record` writes one `provider_runs` row (counts, ids, model, status —
never prompt, transcript, answer, or snippet text), prices it from the checked-in
price file, and atomically adds its tokens and cost to the workspace's monthly
`usage_limits` totals with one `UPDATE ... SET x = x + :n ... RETURNING`.

The call has already happened and been billed, so recording never drops usage.
When a record takes a total over its cap, the row is flagged `over_cap`, the
session is committed so a caller's rollback cannot lose the billed usage, and
`WorkspaceQuotaExceeded` is raised so the caller does not use the result.

Budget pre-check (session 12): before a metered call runs, `reserve` adds its
worst-case tokens and spend to `tokens_reserved` / `spend_reserved_usd` with one
conditional `UPDATE ... WHERE used + reserved + this <= cap RETURNING`. A call
that could pass a cap is refused before any network request. `settle` swaps the
reservation for the real usage in one statement and is idempotent. A reservation
orphaned by a crash stops counting after `RESERVATION_TTL` and is cleared by
`sweep_stale`.

Web calls (session 13): the Next.js server reserves through `POST /api/v1/usage/reserve`
and settles through `POST /api/v1/usage/settle` with one event per provider attempt.
`find_reservation` scopes a reservation id to its workspace, and `settle_events` releases
the hold once and writes one `source="web"` row per attempt, each keyed by the web's
per-attempt idempotency key so a replay adds nothing.
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.observability.cost import CostEstimate, estimate_provider_cost
from app.core.observability.tracing import get_request_id, get_trace_id
from app.core.settings import Settings
from app.db.base import utcnow
from app.db.models import ProviderRun
from app.db.models.usage import UsageLimit, UsageReservation
from app.services.usage import (
    BUDGET_MESSAGE,
    SPEND_QUOTA_CODE,
    TOKEN_QUOTA_CODE,
    WorkspaceQuotaExceeded,
    current_period,
)

logger = logging.getLogger(__name__)

LedgerSource = Literal["api", "web"]

REFUSED_BUDGET = "refused_budget"
# A reservation older than this no longer counts against a cap and is swept.
RESERVATION_TTL = timedelta(minutes=10)
SWEEP_INTERVAL_SECONDS = 60.0
_CHARS_PER_TOKEN = 4

_last_sweep_at: float | None = None
_unpriced_warned: set[tuple[str, str]] = set()


def estimate_tokens(chars: int) -> int:
    """Worst-case token count for `chars` characters of input: ceil(chars / 4)."""
    return math.ceil(max(0, chars) / _CHARS_PER_TOKEN)


@dataclass(frozen=True, slots=True)
class Reservation:
    """A worst-case hold on a workspace's monthly totals for one call in flight."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    period: str
    tokens: int
    spend_usd: Decimal
    price_status: str

    @property
    def idempotency_key(self) -> str:
        """The ledger key for the row that settles this reservation (one per reservation)."""
        return f"reservation:{self.id}"


def _warn_unpriced_once(provider: str, model: str) -> None:
    key = (provider, model)
    if key in _unpriced_warned:
        return
    _unpriced_warned.add(key)
    logger.warning(
        "budget_reservation_unpriced_model",
        extra={"provider": provider, "model": model, "spend_checked": False},
    )


def reset_reservation_state() -> None:
    """Test helper: forget the sweep clock and the unpriced-model warnings."""
    global _last_sweep_at
    _last_sweep_at = None
    _unpriced_warned.clear()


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
        reservation: Reservation | None = None,
    ) -> ProviderRun:
        if reservation is not None:
            idempotency_key = reservation.idempotency_key
            period = reservation.period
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
        released = None
        if reservation is not None and await self._claim(reservation.id):
            released = reservation
        quota_error = await self._add_to_totals(
            workspace_id=workspace_id,
            period=period or current_period(),
            estimate=estimate,
            release=released,
        )
        if quota_error is not None:
            run.metadata_json = {**meta, "over_cap": True}
            await self._session.flush()
            # Keep the billed usage even though the caller will now roll back.
            await self._session.commit()
            raise quota_error
        return run

    async def settle(self, reservation: Reservation, **usage: Any) -> ProviderRun:
        """Swap a reservation for the call's real usage and write its ledger row.

        One `UPDATE usage_limits` subtracts the reservation and adds the real
        tokens and cost; the reservation is marked released. Idempotent: the row is
        keyed by the reservation, so settling twice returns the first row and adds
        nothing. A reservation already swept is not subtracted again.
        """
        usage.pop("idempotency_key", None)
        usage.pop("period", None)
        return await self.record(
            workspace_id=reservation.workspace_id, reservation=reservation, **usage
        )

    async def reserve(
        self,
        *,
        workspace_id: uuid.UUID,
        provider: str,
        model: str,
        token_in: int,
        token_out: int = 0,
        unit_count: int | None = None,
        period: str | None = None,
    ) -> Reservation:
        """Hold the call's worst case, or raise `WorkspaceQuotaExceeded` before it runs.

        The hold is added only if `used + reserved + this <= cap` for tokens and,
        for a priced model, spend, counting only reservations younger than
        `RESERVATION_TTL`. An `unpriced` model reserves tokens only. A per-request
        priced call (a Tavily search) passes `unit_count` and its operation as `model`.
        """
        period_key = period or current_period()
        await self._maybe_sweep()
        estimate = estimate_provider_cost(
            provider=provider,
            model=model,
            token_in=token_in,
            token_out=token_out,
            unit_count=unit_count,
            warn_unpriced=False,
        )
        check_spend = estimate.price_status != "unpriced"
        if not check_spend:
            _warn_unpriced_once(provider, model)
        tokens = estimate.total_tokens
        spend = Decimal(str(estimate.estimate_usd or 0)) if check_spend else Decimal("0")

        await self._ensure_period_row(workspace_id, period_key)
        stale_tokens, stale_spend = self._stale_sums(workspace_id, period_key)
        conditions = [
            UsageLimit.tokens_used + UsageLimit.tokens_reserved - stale_tokens + tokens
            <= UsageLimit.tokens_cap
        ]
        if check_spend:
            conditions.append(
                UsageLimit.estimated_spend_usd + UsageLimit.spend_reserved_usd - stale_spend + spend
                <= UsageLimit.spend_cap_usd
            )
        now = utcnow()
        stmt = (
            update(UsageLimit)
            .where(
                UsageLimit.workspace_id == workspace_id,
                UsageLimit.period == period_key,
                *conditions,
            )
            .values(
                tokens_reserved=UsageLimit.tokens_reserved + tokens,
                spend_reserved_usd=UsageLimit.spend_reserved_usd + spend,
                reservations_open=UsageLimit.reservations_open + 1,
                updated_at=now,
            )
            .returning(UsageLimit.id)
            .execution_options(synchronize_session=False)
        )
        if (await self._session.execute(stmt)).first() is None:
            raise await self._refusal(
                workspace_id, period_key, tokens=tokens, check_spend=check_spend
            )

        reservation = Reservation(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            period=period_key,
            tokens=tokens,
            spend_usd=spend,
            price_status=estimate.price_status,
        )
        insert = _insert_for(self._session)
        await self._session.execute(
            insert(UsageReservation).values(
                id=reservation.id,
                workspace_id=workspace_id,
                period=period_key,
                tokens=tokens,
                spend_usd=spend,
                created_at=now,
                released_at=None,
            )
        )
        return reservation

    async def find_reservation(
        self, workspace_id: uuid.UUID, reservation_id: uuid.UUID
    ) -> Reservation | None:
        """This workspace's reservation with this id; None when missing or another workspace's."""
        row = (
            await self._session.execute(
                select(
                    UsageReservation.id,
                    UsageReservation.period,
                    UsageReservation.tokens,
                    UsageReservation.spend_usd,
                ).where(
                    UsageReservation.id == reservation_id,
                    UsageReservation.workspace_id == workspace_id,
                )
            )
        ).first()
        if row is None:
            return None
        found_id, period, tokens, spend = row
        return Reservation(
            id=found_id,
            workspace_id=workspace_id,
            period=period,
            tokens=int(tokens or 0),
            spend_usd=Decimal(str(spend or 0)),
            price_status="",
        )

    async def release(self, reservation: Reservation) -> bool:
        """Drop a reservation's hold from the totals once; False when already settled or swept."""
        if not await self._claim(reservation.id):
            return False
        await self._session.execute(
            update(UsageLimit)
            .where(
                UsageLimit.workspace_id == reservation.workspace_id,
                UsageLimit.period == reservation.period,
            )
            .values(
                tokens_reserved=UsageLimit.tokens_reserved - reservation.tokens,
                spend_reserved_usd=UsageLimit.spend_reserved_usd - reservation.spend_usd,
                reservations_open=UsageLimit.reservations_open - 1,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        return True

    async def settle_events(
        self,
        reservation: Reservation,
        *,
        user_id: uuid.UUID | None,
        events: Sequence[Mapping[str, Any]],
        source: LedgerSource = "web",
    ) -> int:
        """Release `reservation` and write one ledger row per attempt; returns rows written.

        Each event carries its own `idempotency_key` (scoped to the workspace by the
        caller), so a replay of the same events adds nothing. The calls already ran
        and were billed: an event that takes a total over its cap is still recorded
        (flagged `over_cap`) and the remaining events are recorded too.
        """
        await self.release(reservation)
        written = 0
        for event in events:
            fields = dict(event)
            key = fields.get("idempotency_key")
            if key and await self._find_by_key(str(key)) is not None:
                continue
            try:
                await self.record(
                    workspace_id=reservation.workspace_id,
                    user_id=user_id,
                    period=reservation.period,
                    source=source,
                    **fields,
                )
            except WorkspaceQuotaExceeded as over:
                logger.info(
                    "usage_settle_over_cap",
                    extra={"operation": fields.get("operation"), "code": over.code},
                )
            written += 1
        return written

    async def record_refusal(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID | None,
        provider: str,
        model: str,
        operation: str,
        request_hash: str,
        prompt_version: str = "",
        refusal_code: str,
        source: LedgerSource = "api",
        request_id: str | None = None,
        trace_id: str | None = None,
        metadata_json: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        """A `refused_budget` row: no tokens, no cost, and no change to the totals."""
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
                "token_in": None,
                "token_out": None,
                "token_cached": None,
                "token_thinking": None,
                "tokens_estimated": False,
                "unit_count": None,
                "cost_estimate_usd": 0.0,
                "price_version": None,
                "price_status": None,
                "latency_ms": 0,
                "status": REFUSED_BUDGET,
                "attempt": 1,
                "source": source,
                "request_id": _clip(request_id or get_request_id()),
                "trace_id": _clip(trace_id or get_trace_id()),
                "idempotency_key": None,
                "metadata_json": {**(metadata_json or {}), "refusal_code": refusal_code},
                "created_at": utcnow(),
            }
        )
        assert run_id is not None
        return run_id

    async def sweep_stale(self, *, older_than: timedelta = RESERVATION_TTL) -> int:
        """Release open reservations older than `older_than`; returns how many."""
        cutoff = utcnow() - older_than
        claimed = (
            await self._session.execute(
                update(UsageReservation)
                .where(
                    UsageReservation.released_at.is_(None),
                    UsageReservation.created_at < cutoff,
                )
                .values(released_at=utcnow())
                .returning(
                    UsageReservation.workspace_id,
                    UsageReservation.period,
                    UsageReservation.tokens,
                    UsageReservation.spend_usd,
                )
                .execution_options(synchronize_session=False)
            )
        ).all()
        groups: dict[tuple[uuid.UUID, str], list[Any]] = defaultdict(lambda: [0, Decimal("0"), 0])
        for workspace_id, period, tokens, spend in claimed:
            group = groups[(workspace_id, period)]
            group[0] += int(tokens or 0)
            group[1] += Decimal(str(spend or 0))
            group[2] += 1
        # A fixed order keeps concurrent sweeps from locking rows in opposite orders.
        for (workspace_id, period), (tokens, spend, count) in sorted(
            groups.items(), key=lambda item: (str(item[0][0]), item[0][1])
        ):
            await self._session.execute(
                update(UsageLimit)
                .where(UsageLimit.workspace_id == workspace_id, UsageLimit.period == period)
                .values(
                    tokens_reserved=UsageLimit.tokens_reserved - tokens,
                    spend_reserved_usd=UsageLimit.spend_reserved_usd - spend,
                    reservations_open=UsageLimit.reservations_open - count,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
        if claimed:
            logger.info("usage_reservations_swept", extra={"count": len(claimed)})
        return len(claimed)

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

    async def _maybe_sweep(self) -> None:
        """Run `sweep_stale` at most once a minute per process; a clock check otherwise."""
        global _last_sweep_at
        clock = time.monotonic()
        if _last_sweep_at is not None and clock - _last_sweep_at < SWEEP_INTERVAL_SECONDS:
            return
        _last_sweep_at = clock
        await self.sweep_stale()

    def _stale_sums(self, workspace_id: uuid.UUID, period: str) -> tuple[Any, Any]:
        """Scalar subqueries: open reservations past the TTL, which no longer count."""
        stale = (
            UsageReservation.workspace_id == workspace_id,
            UsageReservation.period == period,
            UsageReservation.released_at.is_(None),
            UsageReservation.created_at < utcnow() - RESERVATION_TTL,
        )
        tokens = (
            select(func.coalesce(func.sum(UsageReservation.tokens), 0))
            .where(*stale)
            .scalar_subquery()
        )
        spend = (
            select(func.coalesce(func.sum(UsageReservation.spend_usd), 0))
            .where(*stale)
            .scalar_subquery()
        )
        return tokens, spend

    async def _refusal(
        self,
        workspace_id: uuid.UUID,
        period: str,
        *,
        tokens: int,
        check_spend: bool,
    ) -> WorkspaceQuotaExceeded:
        """Name the cap a refused reservation would have passed: tokens, else spend."""
        stale_tokens, _stale_spend = self._stale_sums(workspace_id, period)
        held_tokens, tokens_cap = (
            await self._session.execute(
                select(
                    UsageLimit.tokens_used + UsageLimit.tokens_reserved - stale_tokens,
                    UsageLimit.tokens_cap,
                ).where(UsageLimit.workspace_id == workspace_id, UsageLimit.period == period)
            )
        ).one()
        if int(held_tokens or 0) + tokens > int(tokens_cap) or not check_spend:
            return WorkspaceQuotaExceeded(TOKEN_QUOTA_CODE, BUDGET_MESSAGE)
        return WorkspaceQuotaExceeded(SPEND_QUOTA_CODE, BUDGET_MESSAGE)

    async def _claim(self, reservation_id: uuid.UUID) -> bool:
        """Mark a reservation released; False when it already was (settled or swept)."""
        result = await self._session.execute(
            update(UsageReservation)
            .where(
                UsageReservation.id == reservation_id,
                UsageReservation.released_at.is_(None),
            )
            .values(released_at=utcnow())
            .returning(UsageReservation.id)
            .execution_options(synchronize_session=False)
        )
        return result.first() is not None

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
        release: Reservation | None = None,
    ) -> WorkspaceQuotaExceeded | None:
        """One atomic increment; returns the quota error to raise when now over a cap.

        With `release`, the same statement also subtracts that reservation.
        """
        await self._ensure_period_row(workspace_id, period)
        tokens = estimate.total_tokens
        spend = Decimal(str(estimate.estimate_usd or 0))
        values: dict[str, Any] = {
            "tokens_used": UsageLimit.tokens_used + tokens,
            "estimated_spend_usd": UsageLimit.estimated_spend_usd + spend,
            "requests_used": UsageLimit.requests_used + 1,
            "updated_at": utcnow(),
        }
        if release is not None:
            values["tokens_reserved"] = UsageLimit.tokens_reserved - release.tokens
            values["spend_reserved_usd"] = UsageLimit.spend_reserved_usd - release.spend_usd
            values["reservations_open"] = UsageLimit.reservations_open - 1
        stmt = (
            update(UsageLimit)
            .where(UsageLimit.workspace_id == workspace_id, UsageLimit.period == period)
            .values(**values)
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
