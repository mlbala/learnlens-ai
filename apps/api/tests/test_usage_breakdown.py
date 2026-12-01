"""Session 14 — usage breakdown and recent requests: SQL aggregates, one workspace only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from app.db.models import ProviderRun
from app.services.usage_breakdown import InvalidPeriod, period_bounds
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PERIOD = "2026-11"
NOV = datetime(2026, 11, 1, tzinfo=UTC)


def _register(client: TestClient, email: str) -> uuid.UUID:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "correct-horse-1", "name": "Learner"},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["workspace"]["id"])


def _login(client: TestClient, email: str) -> None:
    client.cookies.clear()
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "correct-horse-1"}
    )
    assert response.status_code == 200, response.text


def _run(
    workspace_id: uuid.UUID,
    *,
    at: datetime,
    operation: str,
    provider: str = "openai",
    model: str = "gpt-4o-mini",
    token_in: int | None = 100,
    token_out: int | None = 20,
    token_thinking: int | None = None,
    cost: float = 0.001,
    status: str = "succeeded",
    price_status: str | None = "priced",
    source: str = "api",
    trace_id: str | None = None,
    request_id: str | None = None,
    latency_ms: int | None = 100,
    metadata: dict[str, Any] | None = None,
) -> ProviderRun:
    return ProviderRun(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        provider=provider,
        model=model,
        operation=operation,
        request_hash=uuid.uuid4().hex,
        prompt_version="",
        token_in=token_in,
        token_out=token_out,
        token_thinking=token_thinking,
        cost_estimate_usd=cost,
        latency_ms=latency_ms,
        status=status,
        price_status=price_status,
        source=source,
        trace_id=trace_id,
        request_id=request_id,
        attempt=1,
        metadata_json=metadata or {},
        created_at=at,
    )


def _insert(client: TestClient, rows: list[ProviderRun]) -> None:
    factory: async_sessionmaker[AsyncSession] = client.app.state.session_factory

    async def _go() -> None:
        async with factory() as session:
            session.add_all(rows)
            await session.commit()

    anyio.run(_go)


def _fixture_rows(mine: uuid.UUID, theirs: uuid.UUID) -> list[ProviderRun]:
    day1, day2 = NOV + timedelta(days=2, hours=9), NOV + timedelta(days=5, hours=14)
    return [
        # Lesson chat question: three calls in one trace.
        _run(
            mine,
            at=day1,
            operation="lesson_chat.embed_query",
            provider="openai",
            model="text-embedding-3-small",
            token_in=40,
            token_out=None,
            cost=0.0000008,
            trace_id="a" * 32,
            latency_ms=50,
            metadata={"root_operation": "lesson_chat", "video_id": "v-1", "thread_id": "t-1"},
        ),
        _run(
            mine,
            at=day1 + timedelta(seconds=1),
            operation="lesson_chat.answer",
            token_in=1200,
            token_out=300,
            token_thinking=10,
            cost=0.00036,
            trace_id="a" * 32,
            latency_ms=2400,
            metadata={"root_operation": "lesson_chat", "video_id": "v-1", "thread_id": "t-1"},
        ),
        _run(
            mine,
            at=day1 + timedelta(seconds=3),
            operation="lesson_chat.judge",
            token_in=500,
            token_out=50,
            cost=0.000105,
            trace_id="a" * 32,
            latency_ms=800,
            status="failed",
            metadata={"root_operation": "lesson_chat", "video_id": "v-1", "thread_id": "t-1"},
        ),
        # Web lesson build: no root operation; two attempts in one trace.
        _run(
            mine,
            at=day2,
            operation="web.lesson_build",
            provider="gemini",
            model="gemini-9-unknown",
            token_in=8000,
            token_out=2000,
            cost=0.0,
            source="web",
            price_status="unpriced",
            trace_id="b" * 32,
            latency_ms=9000,
            request_id="resp-1",
        ),
        _run(
            mine,
            at=day2 + timedelta(seconds=20),
            operation="web.lesson_build",
            provider="gemini",
            model="gemini-2.5-flash-lite-preview",
            token_in=8000,
            token_out=1500,
            cost=0.0014,
            source="web",
            price_status="fallback",
            trace_id="b" * 32,
            latency_ms=12000,
            request_id="resp-2",
        ),
        # A refused call: counted as refused, never as a call, no tokens or cost.
        _run(
            mine,
            at=day2 + timedelta(minutes=5),
            operation="summary:video:short",
            token_in=None,
            token_out=None,
            cost=0.0,
            status="refused_budget",
            price_status=None,
            trace_id="c" * 32,
            latency_ms=0,
            metadata={"root_operation": "video_summary", "video_id": "v-2"},
        ),
        # Last month: outside the period.
        _run(
            mine,
            at=NOV - timedelta(days=3),
            operation="lesson_chat.answer",
            cost=9.0,
            trace_id="d" * 32,
        ),
        # Another workspace, same period, same trace id: must never appear.
        _run(
            theirs,
            at=day1,
            operation="tutor_quiz",
            model="gpt-4o",
            token_in=9999,
            token_out=9999,
            cost=7.5,
            price_status="unpriced",
            trace_id="a" * 32,
            metadata={"root_operation": "tutor", "video_id": "their-video"},
        ),
    ]


@pytest.fixture
def two_workspaces(client: TestClient) -> tuple[uuid.UUID, uuid.UUID]:
    theirs = _register(client, "breakdown-other@example.com")
    mine = _register(client, "breakdown-me@example.com")
    _insert(client, _fixture_rows(mine, theirs))
    return mine, theirs


def test_breakdown_is_scoped_and_totals_match_a_hand_sum(
    client: TestClient, two_workspaces: tuple[uuid.UUID, uuid.UUID]
) -> None:
    response = client.get("/api/v1/usage/breakdown", params={"period": PERIOD})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["period"] == PERIOD
    assert body["is_estimate"] is True and body["disclaimer"]

    # Hand sum of this workspace's five non-refused November rows.
    cost = 0.0000008 + 0.00036 + 0.000105 + 0.0 + 0.0014
    assert body["totals"]["calls"] == 5
    assert body["totals"]["tokens_in"] == 40 + 1200 + 500 + 8000 + 8000
    assert body["totals"]["tokens_out"] == 300 + 50 + 2000 + 1500
    assert body["totals"]["cost_usd"] == pytest.approx(cost)
    assert body["refused_calls"] == 1
    assert body["failed_calls"] == 1

    assert body["by_day"] == [
        {
            "date": "2026-11-03",
            "cost_usd": pytest.approx(0.0000008 + 0.00036 + 0.000105),
            "tokens": 40 + 1200 + 300 + 10 + 500 + 50,
        },
        {
            "date": "2026-11-06",
            "cost_usd": pytest.approx(0.0014),
            "tokens": 8000 + 2000 + 8000 + 1500,
        },
    ]
    ops = {row["operation"]: row for row in body["by_operation"]}
    assert set(ops) == {
        "lesson_chat.embed_query",
        "lesson_chat.answer",
        "lesson_chat.judge",
        "web.lesson_build",
    }
    assert ops["web.lesson_build"] == {
        "operation": "web.lesson_build",
        "calls": 2,
        "tokens_in": 16000,
        "tokens_out": 3500,
        "cost_usd": pytest.approx(0.0014),
    }
    # Sorted by cost, most expensive first.
    costs = [row["cost_usd"] for row in body["by_operation"]]
    assert costs == sorted(costs, reverse=True)
    models = {(row["provider"], row["model"]) for row in body["by_model"]}
    assert ("openai", "gpt-4o") not in models
    assert sum(row["calls"] for row in body["by_model"]) == 5
    assert {row["source"]: row["calls"] for row in body["by_source"]} == {"api": 3, "web": 2}
    for group in ("by_operation", "by_model", "by_source"):
        assert sum(row["cost_usd"] for row in body[group]) == pytest.approx(cost)
    assert sum(row["cost_usd"] for row in body["by_day"]) == pytest.approx(cost)

    assert body["unpriced_models"] == [
        {"provider": "gemini", "model": "gemini-9-unknown", "calls": 1}
    ]
    assert body["fallback_models"] == [
        {"provider": "gemini", "model": "gemini-2.5-flash-lite-preview", "calls": 1}
    ]


def test_other_workspace_sees_only_its_own_rows(
    client: TestClient, two_workspaces: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _login(client, "breakdown-other@example.com")
    body = client.get("/api/v1/usage/breakdown", params={"period": PERIOD}).json()
    assert body["totals"] == {"calls": 1, "tokens_in": 9999, "tokens_out": 9999, "cost_usd": 7.5}
    assert [row["operation"] for row in body["by_operation"]] == ["tutor_quiz"]
    assert body["unpriced_models"] == [{"provider": "openai", "model": "gpt-4o", "calls": 1}]
    assert body["fallback_models"] == []

    recent = client.get("/api/v1/usage/recent").json()["requests"]
    assert len(recent) == 1
    assert recent[0]["operation"] == "tutor"
    assert recent[0]["video_id"] == "their-video"
    assert recent[0]["total_cost_usd"] == 7.5


def test_recent_groups_rows_into_requests(
    client: TestClient, two_workspaces: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.usage_breakdown as breakdown

    # Fixture rows are in November 2026; pin "now" so the 30-day window covers them.
    monkeypatch.setattr(breakdown, "utcnow", lambda: NOV + timedelta(days=30, hours=1))
    response = client.get("/api/v1/usage/recent", params={"limit": 20})
    assert response.status_code == 200, response.text
    requests = response.json()["requests"]
    # Newest first; last month's row is outside the 30-day window.
    assert [r["request_id"] for r in requests] == ["c" * 32, "b" * 32, "a" * 32]
    summary, lesson, question = requests

    assert question["operation"] == "lesson_chat"
    assert (question["video_id"], question["thread_id"]) == ("v-1", "t-1")
    assert question["calls"] == 3 and question["failed_calls"] == 1
    assert question["total_tokens"] == 40 + 1200 + 300 + 10 + 500 + 50
    assert question["total_cost_usd"] == pytest.approx(0.0000008 + 0.00036 + 0.000105)
    assert (question["slowest_operation"], question["slowest_latency_ms"]) == (
        "lesson_chat.answer",
        2400,
    )
    assert question["started_at"].startswith("2026-11-03T09:00:00")

    assert lesson["operation"] == "web.lesson_build"
    assert lesson["video_id"] is None
    assert lesson["calls"] == 2
    assert lesson["total_cost_usd"] == pytest.approx(0.0014)
    assert lesson["slowest_latency_ms"] == 12000

    assert summary["operation"] == "video_summary"
    assert (summary["calls"], summary["refused_calls"], summary["total_cost_usd"]) == (0, 1, 0)

    limited = client.get("/api/v1/usage/recent", params={"limit": 1}).json()["requests"]
    assert [r["request_id"] for r in limited] == ["c" * 32]
    # No titles or text: ids, counts, and operation names only.
    assert set(question) == {
        "request_id",
        "operation",
        "video_id",
        "thread_id",
        "started_at",
        "calls",
        "failed_calls",
        "refused_calls",
        "total_tokens",
        "total_cost_usd",
        "slowest_operation",
        "slowest_latency_ms",
    }


def test_empty_workspace_and_bad_input(client: TestClient) -> None:
    _register(client, "breakdown-empty@example.com")
    body = client.get("/api/v1/usage/breakdown", params={"period": PERIOD}).json()
    assert body["totals"] == {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
    assert body["by_day"] == body["by_operation"] == body["unpriced_models"] == []
    assert client.get("/api/v1/usage/recent").json()["requests"] == []
    assert client.get("/api/v1/usage/breakdown", params={"period": "2026-13"}).status_code == 422
    assert client.get("/api/v1/usage/recent", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/usage/recent", params={"limit": 101}).status_code == 422
    # The existing usage response keeps its shape.
    usage = client.get("/api/v1/usage").json()
    assert {"period", "counts", "quotas", "estimated_cost"} <= set(usage)


def test_endpoints_require_a_session(client: TestClient) -> None:
    client.cookies.clear()
    assert client.get("/api/v1/usage/breakdown").status_code == 401
    assert client.get("/api/v1/usage/recent").status_code == 401


def test_period_bounds() -> None:
    assert period_bounds("2026-12")[1:] == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    with pytest.raises(InvalidPeriod):
        period_bounds("2026-1")
