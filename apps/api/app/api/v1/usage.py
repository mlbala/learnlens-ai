"""Workspace usage: the dashboard read, and reserve/settle for the web server's paid calls.

`GET /api/v1/usage` — workspace usage dashboard (estimates clearly labeled).

`GET /api/v1/usage/breakdown?period=YYYY-MM` and `GET /api/v1/usage/recent?limit=20`
(session 14) — the month's ledger by day, operation, model, and source, and the latest
requests with their cost. SQL aggregates over the caller's workspace only.

`POST /api/v1/usage/reserve` and `POST /api/v1/usage/settle` (session 13) — the Next.js
server calls Gemini and Tavily directly. Before each paid call it reserves the call's worst
case against the workspace budget, and after it settles with one event per attempt. Both
need the signed-in user's session with CSRF **and** the `X-LearnLens-Internal` header,
which only the web server holds. The web never sends a cost: every event is priced here
from `model_prices.json`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CsrfAuth, CurrentAuth, DbSession, SettingsDep, get_db
from app.api.v1.schemas import (
    UsageBreakdownResponse,
    UsageRecentResponse,
    UsageResponse,
    WebUsageEvent,
    WebUsageReserveRequest,
    WebUsageReserveResponse,
    WebUsageSettleRequest,
    WebUsageSettleResponse,
)
from app.core.errors import error_body, raise_api_error
from app.core.observability.metrics import get_worker_metrics
from app.core.settings import Settings, get_settings
from app.services.usage import UsageService, WorkspaceQuotaExceeded
from app.services.usage_breakdown import RECENT_MAX, InvalidPeriod, UsageBreakdownService
from app.services.usage_ledger import UsageLedger

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["usage"])

INTERNAL_HEADER = "X-LearnLens-Internal"


@router.get("/usage", response_model=UsageResponse)
async def get_usage(
    request: Request,
    ctx: CurrentAuth,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    period: Annotated[
        str | None,
        Query(description="Usage period YYYY-MM (defaults to current UTC month)"),
    ] = None,
) -> UsageResponse:
    """Return counts, quotas, and estimated cost for the authenticated workspace."""
    service = UsageService(db, settings)
    snap = await service.snapshot(ctx.workspace.id, period=period)
    body = snap.as_dict()
    body["request_id"] = getattr(request.state, "request_id", None)
    body["worker_metrics"] = get_worker_metrics().snapshot()
    return UsageResponse.model_validate(body)


@router.get("/usage/breakdown", response_model=UsageBreakdownResponse)
async def get_usage_breakdown(
    request: Request,
    ctx: CurrentAuth,
    db: DbSession,
    period: Annotated[
        str | None,
        Query(description="Usage period YYYY-MM (defaults to current UTC month)"),
    ] = None,
) -> UsageBreakdownResponse:
    """Cost and tokens by day, operation, model, and source for the caller's workspace."""
    try:
        body = await UsageBreakdownService(db).breakdown(ctx.workspace.id, period)
    except InvalidPeriod:
        raise_api_error(
            422,
            code="INVALID_PERIOD",
            message="Period must be YYYY-MM.",
            request_id=getattr(request.state, "request_id", None),
        )
    body["request_id"] = getattr(request.state, "request_id", None)
    return UsageBreakdownResponse.model_validate(body)


@router.get("/usage/recent", response_model=UsageRecentResponse)
async def get_recent_usage(
    request: Request,
    ctx: CurrentAuth,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=RECENT_MAX)] = 20,
) -> UsageRecentResponse:
    """The caller's workspace's latest requests and what each cost (estimates)."""
    requests = await UsageBreakdownService(db).recent(ctx.workspace.id, limit=limit)
    return UsageRecentResponse.model_validate(
        {"requests": requests, "request_id": getattr(request.state, "request_id", None)}
    )


def require_internal_caller(request: Request, settings: SettingsDep) -> None:
    """Only the web server may meter: 503 when no token is configured, 403 when it is wrong.

    Checked before the session, so a caller without the token costs no database work.
    """
    request_id = getattr(request.state, "request_id", None)
    expected = settings.internal_usage_token.get_secret_value().strip()
    if not expected:
        raise_api_error(
            503,
            code="INTERNAL_USAGE_UNCONFIGURED",
            message="Web usage metering is not configured on the API.",
            request_id=request_id,
        )
    sent = request.headers.get(INTERNAL_HEADER, "")
    if not hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
        raise_api_error(
            403,
            code="INTERNAL_CALLER_REQUIRED",
            message="This endpoint is only for the LearnLens web server.",
            request_id=request_id,
        )


InternalCaller = Depends(require_internal_caller)


def _web_key(workspace_id: uuid.UUID, idempotency_key: uuid.UUID) -> str:
    """Ledger key for one web attempt, scoped so one workspace cannot claim another's key."""
    return f"web:{workspace_id}:{idempotency_key}"


def _request_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


@router.post(
    "/usage/reserve",
    response_model=WebUsageReserveResponse,
    dependencies=[InternalCaller],
)
async def reserve_web_usage(
    request: Request,
    body: WebUsageReserveRequest,
    ctx: CsrfAuth,
    db: DbSession,
    settings: SettingsDep,
) -> WebUsageReserveResponse:
    """Hold one web call's worst case, or refuse with 402 (spend) / 429 (tokens)."""
    # Read before any rollback: a rollback expires the session's loaded rows.
    workspace_id, user_id = ctx.workspace.id, ctx.user.id
    ledger = UsageLedger(db, settings)
    try:
        reservation = await ledger.reserve(
            workspace_id=workspace_id,
            provider=body.provider,
            model=body.model,
            token_in=body.est_input_tokens,
            token_out=body.max_output_tokens or 0,
            unit_count=body.unit_count,
        )
    except WorkspaceQuotaExceeded as refused:
        await db.rollback()
        await ledger.record_refusal(
            workspace_id=workspace_id,
            user_id=user_id,
            provider=body.provider,
            model=body.model,
            operation=body.operation,
            request_hash=_request_hash("web", body.operation, str(uuid.uuid4())),
            refusal_code=refused.code,
            source="web",
        )
        await db.commit()
        logger.info(
            "web_call_refused_budget",
            extra={
                "provider": body.provider,
                "model": body.model,
                "operation": body.operation,
                "code": refused.code,
            },
        )
        raise HTTPException(
            status_code=refused.status_code,
            detail=error_body(
                code=refused.code,
                message=refused.message,
                request_id=getattr(request.state, "request_id", None),
            ),
        ) from None
    return WebUsageReserveResponse(reservation_id=reservation.id)


def _ledger_fields(workspace_id: uuid.UUID, event: WebUsageEvent) -> dict[str, object]:
    key = _web_key(workspace_id, event.idempotency_key)
    return {
        "idempotency_key": key,
        "request_hash": _request_hash(key),
        "provider": event.provider,
        "model": event.model,
        "operation": event.operation,
        "attempt": event.attempt,
        "status": event.status,
        "token_in": event.input_tokens,
        "token_out": event.output_tokens,
        "token_cached": event.cached_tokens,
        "token_thinking": event.thinking_tokens,
        "unit_count": event.unit_count,
        "latency_ms": event.latency_ms,
        "request_id": event.request_id,
    }


@router.post(
    "/usage/settle",
    response_model=WebUsageSettleResponse,
    dependencies=[InternalCaller],
)
async def settle_web_usage(
    request: Request,
    body: WebUsageSettleRequest,
    ctx: CsrfAuth,
    db: DbSession,
    settings: SettingsDep,
) -> WebUsageSettleResponse:
    """Swap a reservation for the real usage: one `source="web"` row per attempt."""
    workspace_id, user_id = ctx.workspace.id, ctx.user.id
    ledger = UsageLedger(db, settings)
    reservation = await ledger.find_reservation(workspace_id, body.reservation_id)
    if reservation is None:
        raise_api_error(
            404,
            code="RESERVATION_NOT_FOUND",
            message="Reservation not found.",
            request_id=getattr(request.state, "request_id", None),
        )
    recorded = await ledger.settle_events(
        reservation,
        user_id=user_id,
        events=[_ledger_fields(workspace_id, event) for event in body.events],
    )
    return WebUsageSettleResponse(reservation_id=reservation.id, recorded=recorded)
