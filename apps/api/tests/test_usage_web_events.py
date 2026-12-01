"""Session 13 — the web server's Gemini and Tavily calls reserve and settle through the API.

Offline: SQLite, no provider calls. Covers the internal token, the session and CSRF checks,
Pydantic validation, per-attempt idempotency, workspace scoping, and per-request pricing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import anyio
import pytest
from app.core.observability import cost
from app.core.observability.cost import TokenModelPrice, estimate_provider_cost
from app.core.settings import Settings, clear_settings_cache
from app.db.base import Base
from app.db.models import ProviderRun
from app.db.models.usage import UsageLimit, UsageReservation
from app.main import create_app
from app.services.usage import BUDGET_MESSAGE, SPEND_QUOTA_CODE, TOKEN_QUOTA_CODE
from app.services.usage_ledger import REFUSED_BUDGET, UsageLedger, reset_reservation_state
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth_helpers import TEST_PASSWORD, auth_csrf_headers

TOKEN = "test-internal-usage-token-0123456789abcdef"
INTERNAL = {"X-LearnLens-Internal": TOKEN}
GEMINI_MODEL = "gemini-test-flash-lite"
TAVILY_MODEL = "search_basic"


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_reservation_state() -> None:
    reset_reservation_state()


@pytest.fixture
def gemini_priced(monkeypatch: pytest.MonkeyPatch) -> TokenModelPrice:
    """A test-only Gemini price, so a web lesson row has a real priced cost."""
    entry = TokenModelPrice(
        provider="gemini",
        model=GEMINI_MODEL,
        input_per_mtok=Decimal("0.10"),
        output_per_mtok=Decimal("0.40"),
        cached_input_per_mtok=Decimal("0.025"),
        thinking_per_mtok=None,
        source_url="https://example.test/test-only-price",
        verified_on=date(2026, 12, 1),
    )
    table = cost.PRICE_TABLE.model_copy(
        update={"token_models": (*cost.PRICE_TABLE.token_models, entry)}
    )
    monkeypatch.setattr(cost, "PRICE_TABLE", table)
    return entry


def _make_client(monkeypatch: pytest.MonkeyPatch, settings: Settings, token: str) -> TestClient:
    monkeypatch.setenv("INTERNAL_USAGE_TOKEN", token)
    clear_settings_cache()
    app = create_app(settings)
    return TestClient(app)


def _prepare(client: TestClient) -> None:
    engine = client.app.state.engine  # type: ignore[attr-defined]

    async def _create() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    anyio.run(_create)


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Iterator[TestClient]:
    with _make_client(monkeypatch, settings, TOKEN) as client:
        _prepare(client)
        yield client
    clear_settings_cache()


def _register(client: TestClient, email: str) -> uuid.UUID:
    client.cookies.clear()
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": TEST_PASSWORD, "name": "Learner"},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["workspace"]["id"])


def _headers(client: TestClient, internal: bool = True) -> dict[str, str]:
    return {**auth_csrf_headers(client), **(INTERNAL if internal else {})}


def _factory(client: TestClient) -> async_sessionmaker[AsyncSession]:
    return client.app.state.session_factory  # type: ignore[attr-defined,no-any-return]


def _lesson_reserve() -> dict[str, Any]:
    return {
        "operation": "web.lesson_build",
        "provider": "gemini",
        "model": GEMINI_MODEL,
        "est_input_tokens": 400,
        "max_output_tokens": 16_384,
    }


def _event(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "idempotency_key": str(uuid.uuid4()),
        "provider": "gemini",
        "model": GEMINI_MODEL,
        "operation": "web.lesson_build",
        "attempt": 1,
        "status": "succeeded",
        "input_tokens": 1_000,
        "output_tokens": 500,
        "latency_ms": 1_200,
    }
    body.update(overrides)
    return body


def _reserve(client: TestClient, body: dict[str, Any] | None = None) -> str:
    response = client.post(
        "/api/v1/usage/reserve", headers=_headers(client), json=body or _lesson_reserve()
    )
    assert response.status_code == 200, response.text
    return str(response.json()["reservation_id"])


def _web_rows(client: TestClient, workspace_id: uuid.UUID) -> list[ProviderRun]:
    async def _read() -> list[ProviderRun]:
        async with _factory(client)() as session:
            rows = await session.execute(
                select(ProviderRun)
                .where(ProviderRun.workspace_id == workspace_id, ProviderRun.source == "web")
                .order_by(ProviderRun.attempt.asc(), ProviderRun.created_at.asc())
            )
            return list(rows.scalars())

    return anyio.run(_read)


def _limits(client: TestClient, workspace_id: uuid.UUID) -> UsageLimit:
    async def _read() -> UsageLimit:
        async with _factory(client)() as session:
            row = await session.execute(
                select(UsageLimit).where(UsageLimit.workspace_id == workspace_id)
            )
            return row.scalar_one()

    return anyio.run(_read)


def _exhaust(client: TestClient, workspace_id: uuid.UUID, *, spend: bool) -> None:
    async def _write() -> None:
        async with _factory(client)() as session:
            from app.services.usage import current_period

            await UsageLedger(session, Settings())._ensure_period_row(
                workspace_id, current_period()
            )
            values = (
                {"estimated_spend_usd": UsageLimit.spend_cap_usd}
                if spend
                else {"tokens_used": UsageLimit.tokens_cap}
            )
            await session.execute(
                update(UsageLimit).where(UsageLimit.workspace_id == workspace_id).values(**values)
            )
            await session.commit()

    anyio.run(_write)


# --- internal token, session, CSRF ---------------------------------------------------


def test_reserve_and_settle_need_the_internal_header(web: TestClient) -> None:
    _register(web, "web-usage-header@example.com")
    for path, body in (
        ("/api/v1/usage/reserve", _lesson_reserve()),
        ("/api/v1/usage/settle", {"reservation_id": str(uuid.uuid4()), "events": []}),
    ):
        missing = web.post(path, headers=_headers(web, internal=False), json=body)
        assert missing.status_code == 403, missing.text
        assert missing.json()["error"]["code"] == "INTERNAL_CALLER_REQUIRED"
        wrong = web.post(
            path,
            headers={**auth_csrf_headers(web), "X-LearnLens-Internal": TOKEN[:-1] + "x"},
            json=body,
        )
        assert wrong.status_code == 403, wrong.text
        assert TOKEN not in wrong.text


def test_reserve_and_settle_need_a_session(web: TestClient) -> None:
    web.cookies.clear()
    for path, body in (
        ("/api/v1/usage/reserve", _lesson_reserve()),
        ("/api/v1/usage/settle", {"reservation_id": str(uuid.uuid4()), "events": []}),
    ):
        response = web.post(path, headers=INTERNAL, json=body)
        assert response.status_code == 401, response.text


def test_reserve_needs_the_csrf_header(web: TestClient) -> None:
    _register(web, "web-usage-csrf@example.com")
    response = web.post("/api/v1/usage/reserve", headers=INTERNAL, json=_lesson_reserve())
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "CSRF_FAILED"


def test_endpoints_refuse_with_503_when_the_api_has_no_token(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    with _make_client(monkeypatch, settings, "") as client:
        _prepare(client)
        _register(client, "web-usage-unset@example.com")
        for path, body in (
            ("/api/v1/usage/reserve", _lesson_reserve()),
            ("/api/v1/usage/settle", {"reservation_id": str(uuid.uuid4()), "events": []}),
        ):
            response = client.post(path, headers=_headers(client), json=body)
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "INTERNAL_USAGE_UNCONFIGURED"
            # An empty header must not match an empty configured token.
            empty = client.post(
                path,
                headers={**auth_csrf_headers(client), "X-LearnLens-Internal": ""},
                json=body,
            )
            assert empty.status_code == 503
    clear_settings_cache()


# --- validation ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {**_lesson_reserve(), "est_input_tokens": -1},
        {**_lesson_reserve(), "max_output_tokens": -5},
        {**_lesson_reserve(), "provider": "openai"},
        {**_lesson_reserve(), "operation": "web.unknown"},
        {**_lesson_reserve(), "provider": "tavily"},
        {**_lesson_reserve(), "cost_usd": 0.0},
        {**_lesson_reserve(), "prompt": "Explain the whole video"},
        {"operation": "web.search_tavily", "provider": "tavily", "model": TAVILY_MODEL},
        {k: v for k, v in _lesson_reserve().items() if k != "max_output_tokens"},
    ],
)
def test_reserve_rejects_bad_bodies(web: TestClient, body: dict[str, Any]) -> None:
    _register(web, f"web-usage-bad-{uuid.uuid4().hex[:8]}@example.com")
    response = web.post("/api/v1/usage/reserve", headers=_headers(web), json=body)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "event",
    [
        _event(input_tokens=-1),
        _event(output_tokens=-1),
        _event(latency_ms=-3),
        _event(provider="openai"),
        _event(provider="tavily"),
        _event(status="cancelled"),
        _event(cost=0.0),
        _event(cost_estimate_usd=0.0),
        _event(text="lesson text never crosses"),
        _event(idempotency_key="not-a-uuid"),
        _event(model="gemini flash"),
    ],
)
def test_settle_rejects_bad_events(web: TestClient, event: dict[str, Any]) -> None:
    workspace_id = _register(web, f"web-usage-ev-{uuid.uuid4().hex[:8]}@example.com")
    reservation_id = _reserve(web)
    response = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": [event]},
    )
    assert response.status_code == 422, response.text
    assert _web_rows(web, workspace_id) == []


def test_settle_rejects_more_than_20_events(web: TestClient) -> None:
    workspace_id = _register(web, "web-usage-many@example.com")
    reservation_id = _reserve(web)
    events = [_event(attempt=min(i + 1, 20)) for i in range(21)]
    response = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": events},
    )
    assert response.status_code == 422, response.text
    assert _web_rows(web, workspace_id) == []


# --- reserve, settle, idempotency ------------------------------------------------------


def test_two_model_lesson_build_records_two_rows_priced_by_the_api(
    web: TestClient, gemini_priced: TokenModelPrice
) -> None:
    workspace_id = _register(web, "web-usage-lesson@example.com")
    reservation_id = _reserve(web)
    held = _limits(web, workspace_id)
    assert held.reservations_open == 1
    assert held.tokens_reserved == 400 + 16_384

    first = _event(attempt=1, status="failed", input_tokens=None, output_tokens=None)
    second = _event(
        attempt=2,
        status="succeeded",
        input_tokens=12_000,
        output_tokens=3_000,
        cached_tokens=2_000,
        thinking_tokens=100,
        request_id="resp-abc123",
    )
    settled = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": [first, second]},
    )
    assert settled.status_code == 200, settled.text
    assert settled.json()["recorded"] == 2

    rows = _web_rows(web, workspace_id)
    assert [r.operation for r in rows] == ["web.lesson_build", "web.lesson_build"]
    assert [r.status for r in rows] == ["failed", "succeeded"]
    assert rows[0].token_in is None and rows[0].token_out is None
    assert float(rows[0].cost_estimate_usd or 0) == 0.0
    assert (rows[1].token_in, rows[1].token_out) == (12_000, 3_000)
    assert (rows[1].token_cached, rows[1].token_thinking) == (2_000, 100)
    assert rows[1].price_status == "priced"
    assert rows[1].request_id == "resp-abc123"
    assert all(r.source == "web" for r in rows)

    expected = estimate_provider_cost(
        provider="gemini",
        model=GEMINI_MODEL,
        token_in=12_000,
        token_out=3_000,
        token_cached=2_000,
        token_thinking=100,
    ).estimate_usd
    assert expected and float(rows[1].cost_estimate_usd or 0) == pytest.approx(expected)

    totals = _limits(web, workspace_id)
    assert float(totals.estimated_spend_usd) == pytest.approx(expected, abs=1e-6)
    assert totals.tokens_used == 12_000 + 3_000 + 100
    assert totals.tokens_reserved == 0
    assert totals.reservations_open == 0


def test_a_settle_replay_adds_nothing(web: TestClient, gemini_priced: TokenModelPrice) -> None:
    workspace_id = _register(web, "web-usage-replay@example.com")
    reservation_id = _reserve(web)
    body = {"reservation_id": reservation_id, "events": [_event()]}
    assert web.post("/api/v1/usage/settle", headers=_headers(web), json=body).status_code == 200
    before = _limits(web, workspace_id)

    replay = web.post("/api/v1/usage/settle", headers=_headers(web), json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["recorded"] == 0

    after = _limits(web, workspace_id)
    assert len(_web_rows(web, workspace_id)) == 1
    assert after.tokens_used == before.tokens_used
    assert after.estimated_spend_usd == before.estimated_spend_usd
    assert after.requests_used == before.requests_used
    assert after.tokens_reserved == 0 and after.reservations_open == 0


def test_settle_with_no_events_releases_the_hold(web: TestClient) -> None:
    workspace_id = _register(web, "web-usage-empty@example.com")
    reservation_id = _reserve(web)
    response = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": []},
    )
    assert response.status_code == 200, response.text
    totals = _limits(web, workspace_id)
    assert totals.tokens_reserved == 0 and totals.reservations_open == 0
    assert totals.tokens_used == 0


def test_another_workspaces_reservation_is_not_found(web: TestClient) -> None:
    owner = _register(web, "web-usage-owner@example.com")
    reservation_id = _reserve(web)

    intruder = _register(web, "web-usage-intruder@example.com")
    response = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": [_event()]},
    )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "RESERVATION_NOT_FOUND"
    assert _web_rows(web, intruder) == []
    assert _web_rows(web, owner) == []
    assert _limits(web, owner).reservations_open == 1

    unknown = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": str(uuid.uuid4()), "events": []},
    )
    assert unknown.status_code == 404


def test_the_same_idempotency_key_in_two_workspaces_counts_in_each(web: TestClient) -> None:
    key = str(uuid.uuid4())
    seen: list[uuid.UUID] = []
    for email in ("web-usage-key-a@example.com", "web-usage-key-b@example.com"):
        workspace_id = _register(web, email)
        reservation_id = _reserve(web)
        response = web.post(
            "/api/v1/usage/settle",
            headers=_headers(web),
            json={"reservation_id": reservation_id, "events": [_event(idempotency_key=key)]},
        )
        assert response.json()["recorded"] == 1
        seen.append(workspace_id)
    assert all(len(_web_rows(web, workspace_id)) == 1 for workspace_id in seen)


# --- Tavily per-request pricing ----------------------------------------------------------


def test_tavily_reserves_and_records_per_request_cost(web: TestClient) -> None:
    workspace_id = _register(web, "web-usage-tavily@example.com")
    price = cost.PRICE_TABLE.request_price("tavily", TAVILY_MODEL)
    assert price is not None
    reservation_id = _reserve(
        web,
        {
            "operation": "web.search_tavily",
            "provider": "tavily",
            "model": TAVILY_MODEL,
            "unit_count": 1,
        },
    )
    held = _limits(web, workspace_id)
    assert Decimal(str(held.spend_reserved_usd)) == price.usd_per_request
    assert held.tokens_reserved == 0

    event = _event(
        provider="tavily",
        model=TAVILY_MODEL,
        operation="web.search_tavily",
        input_tokens=None,
        output_tokens=None,
        unit_count=1,
        request_id="tvly-req-1",
    )
    response = web.post(
        "/api/v1/usage/settle",
        headers=_headers(web),
        json={"reservation_id": reservation_id, "events": [event]},
    )
    assert response.status_code == 200, response.text
    (row,) = _web_rows(web, workspace_id)
    assert row.unit_count == 1
    assert row.price_status == "priced"
    assert Decimal(str(row.cost_estimate_usd)) == price.usd_per_request
    totals = _limits(web, workspace_id)
    assert Decimal(str(totals.estimated_spend_usd)) == price.usd_per_request
    assert Decimal(str(totals.spend_reserved_usd)) == 0


# --- budget refusals -----------------------------------------------------------------------


def test_reserve_refuses_with_402_when_the_spend_cap_is_used(web: TestClient) -> None:
    workspace_id = _register(web, "web-usage-spent@example.com")
    _exhaust(web, workspace_id, spend=True)
    response = web.post(
        "/api/v1/usage/reserve",
        headers=_headers(web),
        json={
            "operation": "web.search_tavily",
            "provider": "tavily",
            "model": TAVILY_MODEL,
            "unit_count": 1,
        },
    )
    assert response.status_code == 402, response.text
    error = response.json()["error"]
    assert error["code"] == SPEND_QUOTA_CODE
    assert error["message"] == BUDGET_MESSAGE
    (row,) = _web_rows(web, workspace_id)
    assert row.status == REFUSED_BUDGET
    assert row.operation == "web.search_tavily"
    assert _limits(web, workspace_id).reservations_open == 0


def test_reserve_refuses_with_429_when_the_token_cap_is_used(web: TestClient) -> None:
    workspace_id = _register(web, "web-usage-tokens@example.com")
    _exhaust(web, workspace_id, spend=False)
    response = web.post("/api/v1/usage/reserve", headers=_headers(web), json=_lesson_reserve())
    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == TOKEN_QUOTA_CODE

    async def _open() -> int:
        async with _factory(web)() as session:
            rows = await session.execute(
                select(UsageReservation).where(UsageReservation.workspace_id == workspace_id)
            )
            return len(list(rows.scalars()))

    assert anyio.run(_open) == 0
