"""Usage breakdown and recent requests, aggregated in SQL from the `provider_runs` ledger.

Every query filters on `workspace_id` and a `created_at` range, so it runs on the
`(workspace_id, created_at)` index, and every number is a SQL aggregate: no ledger
row is loaded into Python. Costs are the ledger's list-price estimates.

- `breakdown(period)` — cost and tokens by day, operation, model, and source; the
  unpriced and fallback-priced models seen; refused and failed call counts.
- `recent(limit)` — the latest requests, one per trace: the ledger rows of one
  lesson or question share a `trace_id` (web rows too, through `traceparent`). A row
  without a trace id falls back to its `request_id`.

Responses carry ids, counts, model names, and cost only — never titles or text.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Date, Integer, case, cast, func, literal, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.observability.cost import COST_ESTIMATE_DISCLAIMER, COST_ESTIMATE_VERSION
from app.db.base import utcnow
from app.db.models import ProviderRun
from app.services.usage import current_period

REFUSED_STATUS = "refused_budget"
FAILED_STATUSES = ("failed", "timeout")
RECENT_LOOKBACK = timedelta(days=30)
RECENT_MAX = 100
_PERIOD = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


class InvalidPeriod(ValueError):
    """A period that is not `YYYY-MM`."""


def period_bounds(period: str | None) -> tuple[str, datetime, datetime]:
    """`(period, start, end)` for a UTC calendar month; `end` is exclusive."""
    key = period or current_period()
    match = _PERIOD.match(key)
    if match is None:
        raise InvalidPeriod("period must be YYYY-MM")
    year, month = int(match.group(1)), int(match.group(2))
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=UTC)
    return key, start, end


def _num(column: Any) -> Any:
    return func.coalesce(func.sum(func.coalesce(column, 0)), 0)


def _counted(condition: ColumnElement[bool]) -> Any:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _day(session: AsyncSession) -> Any:
    """The UTC calendar day of `created_at`, in this dialect."""
    if session.get_bind().dialect.name == "postgresql":
        # A literal, not a bound parameter: SELECT and GROUP BY must be the same expression.
        return cast(func.timezone(literal_column("'UTC'"), ProviderRun.created_at), Date)
    return func.date(ProviderRun.created_at)


def _day_str(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _usd(value: Any) -> float:
    return round(float(value or 0), 8)


class UsageBreakdownService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def breakdown(self, workspace_id: uuid.UUID, period: str | None = None) -> dict[str, Any]:
        key, start, end = period_bounds(period)
        in_period = (
            ProviderRun.workspace_id == workspace_id,
            ProviderRun.created_at >= start,
            ProviderRun.created_at < end,
        )
        ran = (*in_period, ProviderRun.status != REFUSED_STATUS)
        tokens_in = _num(ProviderRun.token_in)
        tokens_out = _num(ProviderRun.token_out)
        cost = _num(ProviderRun.cost_estimate_usd)

        async def grouped(*columns: Any) -> list[Any]:
            stmt = (
                select(
                    *columns,
                    func.count().label("calls"),
                    tokens_in.label("tokens_in"),
                    tokens_out.label("tokens_out"),
                    cost.label("cost_usd"),
                )
                .where(*ran)
                .group_by(*columns)
                .order_by(cost.desc(), *columns)
            )
            return list((await self._session.execute(stmt)).all())

        def counts(row: Any) -> dict[str, Any]:
            return {
                "calls": int(row.calls),
                "tokens_in": int(row.tokens_in),
                "tokens_out": int(row.tokens_out),
                "cost_usd": _usd(row.cost_usd),
            }

        day = _day(self._session).label("day")
        tokens = (
            _num(ProviderRun.token_in)
            + _num(ProviderRun.token_out)
            + _num(ProviderRun.token_thinking)
        )
        day_rows = (
            await self._session.execute(
                select(day, cost.label("cost_usd"), tokens.label("tokens"))
                .where(*ran)
                .group_by(day)
                .order_by(day)
            )
        ).all()

        operation_rows = await grouped(ProviderRun.operation)
        model_rows = await grouped(ProviderRun.provider, ProviderRun.model)
        source_rows = await grouped(ProviderRun.source)

        price_rows = (
            await self._session.execute(
                select(
                    ProviderRun.price_status,
                    ProviderRun.provider,
                    ProviderRun.model,
                    func.count().label("calls"),
                )
                .where(*ran, ProviderRun.price_status.in_(("unpriced", "fallback")))
                .group_by(ProviderRun.price_status, ProviderRun.provider, ProviderRun.model)
                .order_by(ProviderRun.provider, ProviderRun.model)
            )
        ).all()

        totals = (
            await self._session.execute(
                select(
                    _counted(ProviderRun.status != REFUSED_STATUS).label("calls"),
                    _counted(ProviderRun.status == REFUSED_STATUS).label("refused"),
                    _counted(ProviderRun.status.in_(FAILED_STATUSES)).label("failed"),
                    tokens_in.label("tokens_in"),
                    tokens_out.label("tokens_out"),
                    cost.label("cost_usd"),
                ).where(*in_period)
            )
        ).one()

        def priced(status: str) -> list[dict[str, Any]]:
            return [
                {"provider": r.provider, "model": r.model, "calls": int(r.calls)}
                for r in price_rows
                if r.price_status == status
            ]

        return {
            "period": key,
            "totals": {
                "calls": int(totals.calls),
                "tokens_in": int(totals.tokens_in),
                "tokens_out": int(totals.tokens_out),
                "cost_usd": _usd(totals.cost_usd),
            },
            "by_day": [
                {"date": _day_str(r.day), "cost_usd": _usd(r.cost_usd), "tokens": int(r.tokens)}
                for r in day_rows
            ],
            "by_operation": [{"operation": r.operation, **counts(r)} for r in operation_rows],
            "by_model": [
                {"provider": r.provider, "model": r.model, **counts(r)} for r in model_rows
            ],
            "by_source": [{"source": r.source, **counts(r)} for r in source_rows],
            "unpriced_models": priced("unpriced"),
            "fallback_models": priced("fallback"),
            "refused_calls": int(totals.refused),
            "failed_calls": int(totals.failed),
            "is_estimate": True,
            "estimate_version": COST_ESTIMATE_VERSION,
            "disclaimer": COST_ESTIMATE_DISCLAIMER,
        }

    async def recent(
        self, workspace_id: uuid.UUID, *, limit: int = 20, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """The latest requests (last 30 days), newest first, one per trace."""
        limit = max(1, min(RECENT_MAX, int(limit)))
        since = (now or utcnow()) - RECENT_LOOKBACK
        group = func.coalesce(ProviderRun.trace_id, ProviderRun.request_id)
        meta = ProviderRun.metadata_json
        latency = func.coalesce(ProviderRun.latency_ms, literal(-1, Integer))
        rows = (
            select(
                group.label("group_key"),
                ProviderRun.operation,
                ProviderRun.status,
                ProviderRun.latency_ms,
                ProviderRun.created_at,
                ProviderRun.token_in,
                ProviderRun.token_out,
                ProviderRun.token_thinking,
                ProviderRun.cost_estimate_usd,
                meta["root_operation"].as_string().label("root_operation"),
                meta["video_id"].as_string().label("video_id"),
                meta["thread_id"].as_string().label("thread_id"),
                func.row_number()
                .over(partition_by=group, order_by=(latency.desc(), ProviderRun.created_at))
                .label("slow_rank"),
                func.row_number()
                .over(
                    partition_by=group,
                    order_by=(ProviderRun.created_at.desc(), ProviderRun.id.desc()),
                )
                .label("last_rank"),
            )
            .where(
                ProviderRun.workspace_id == workspace_id,
                ProviderRun.created_at >= since,
                group.is_not(None),
            )
            .subquery()
        )
        started = func.min(rows.c.created_at)
        stmt = (
            select(
                rows.c.group_key,
                started.label("started_at"),
                _counted(rows.c.status != REFUSED_STATUS).label("calls"),
                _counted(rows.c.status == REFUSED_STATUS).label("refused"),
                _counted(rows.c.status.in_(FAILED_STATUSES)).label("failed"),
                (
                    _num(rows.c.token_in) + _num(rows.c.token_out) + _num(rows.c.token_thinking)
                ).label("tokens"),
                _num(rows.c.cost_estimate_usd).label("cost_usd"),
                func.max(rows.c.root_operation).label("root_operation"),
                func.max(case((rows.c.last_rank == 1, rows.c.operation))).label("last_operation"),
                func.max(rows.c.video_id).label("video_id"),
                func.max(rows.c.thread_id).label("thread_id"),
                func.max(case((rows.c.slow_rank == 1, rows.c.operation))).label("slow_op"),
                func.max(case((rows.c.slow_rank == 1, rows.c.latency_ms))).label("slow_ms"),
            )
            .group_by(rows.c.group_key)
            .order_by(started.desc(), rows.c.group_key)
            .limit(limit)
        )
        out: list[dict[str, Any]] = []
        for r in (await self._session.execute(stmt)).all():
            started_at = r.started_at
            if isinstance(started_at, datetime) and started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            out.append(
                {
                    "request_id": str(r.group_key),
                    # Outermost operation of the request; web rows carry none, so the
                    # last call names it (a web question ends with its answer call).
                    "operation": r.root_operation or r.last_operation or "",
                    "video_id": r.video_id or None,
                    "thread_id": r.thread_id or None,
                    "started_at": started_at,
                    "calls": int(r.calls),
                    "failed_calls": int(r.failed),
                    "refused_calls": int(r.refused),
                    "total_tokens": int(r.tokens),
                    "total_cost_usd": _usd(r.cost_usd),
                    "slowest_operation": r.slow_op,
                    "slowest_latency_ms": None if r.slow_ms is None else int(r.slow_ms),
                }
            )
        return out
