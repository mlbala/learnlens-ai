"""Session 12 — each metered call reserves its worst case before it runs (offline)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from app.ai.contracts import EmbeddingResult, ModelRequest, ModelResult
from app.ai.embeddings.fake import FakeEmbeddingAdapter
from app.ai.metering import MeteredEmbeddingModel, MeteredTextModel, text_input_chars
from app.ai.text.fake import FakeTextAdapter
from app.ai.text.openai_adapter import OpenAITextAdapter
from app.core.observability.circuit_breaker import configure_circuit_breaker
from app.core.observability.cost import estimate_provider_cost
from app.core.observability.llm_context import llm_call_context
from app.core.settings import Settings
from app.db.base import Base, utcnow
from app.db.models import ProviderRun, User, Workspace
from app.db.models.usage import UsageLimit, UsageReservation
from app.services import usage_ledger
from app.services.usage import (
    BUDGET_MESSAGE,
    SPEND_QUOTA_CODE,
    TOKEN_QUOTA_CODE,
    WorkspaceQuotaExceeded,
    current_period,
)
from app.services.usage_ledger import (
    REFUSED_BUDGET,
    Reservation,
    UsageLedger,
    estimate_tokens,
    reset_reservation_state,
)
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from ai_helpers import openai_response, sample_request
from auth_helpers import auth_csrf_headers

# A worst case of exactly $0.25 at the fake test rate: binary-exact on SQLite floats.
TEST_OUT_RATE = Decimal("0.0001")
WORST_OUT_TOKENS = 2_500
WORST_USD = Decimal("0.25")


# --- fixtures ----------------------------------------------------------------------


class Db(SimpleNamespace):
    factory: async_sessionmaker[AsyncSession]
    workspace_id: uuid.UUID
    user_id: uuid.UUID


@pytest.fixture(autouse=True)
def _fresh_reservation_state() -> None:
    reset_reservation_state()


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Db]:
    """File SQLite with separate connections; each transaction takes the write lock first.

    `BEGIN IMMEDIATE` makes SQLite queue concurrent writers the way Postgres row locks
    queue the conditional UPDATE, instead of failing one of them with SQLITE_BUSY.
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}",
        poolclass=NullPool,
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _autocommit_driver(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin_immediate(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        user = User(email=f"budget-{uuid.uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.flush()
        workspace = Workspace(name="budget", owner_user_id=user.id)
        session.add(workspace)
        await session.commit()
        ids = (workspace.id, user.id)
    configure_circuit_breaker()
    try:
        yield Db(factory=factory, workspace_id=ids[0], user_id=ids[1])
    finally:
        configure_circuit_breaker()
        await engine.dispose()


def _billed(db: Db, operation: str = "lesson_chat") -> Any:
    return llm_call_context(
        db.workspace_id,
        db.user_id,
        operation,
        request_id="req-budget",
        trace_id="trace-budget",
        session_factory=db.factory,
    )


async def _set_limits(
    db: Db,
    *,
    tokens_cap: int = 2_000_000,
    tokens_used: int = 0,
    spend_cap: str = "25",
    spend_used: str = "0",
) -> None:
    async with db.factory() as session:
        now = utcnow()
        session.add(
            UsageLimit(
                workspace_id=db.workspace_id,
                period=current_period(),
                jobs_used=0,
                tokens_used=tokens_used,
                requests_used=0,
                estimated_spend_usd=Decimal(spend_used),
                jobs_cap=500,
                tokens_cap=tokens_cap,
                requests_cap=10_000,
                spend_cap_usd=Decimal(spend_cap),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()


async def _limits(db: Db) -> UsageLimit:
    async with db.factory() as session:
        row = await session.scalar(
            select(UsageLimit).where(UsageLimit.workspace_id == db.workspace_id)
        )
        assert row is not None
        return row


async def _rows(db: Db) -> list[ProviderRun]:
    async with db.factory() as session:
        result = await session.execute(
            select(ProviderRun)
            .where(ProviderRun.workspace_id == db.workspace_id)
            .order_by(ProviderRun.created_at.asc())
        )
        return list(result.scalars().all())


def _price_fake_at_test_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake provider is free; price its output tokens so spend caps bite."""
    original = usage_ledger.estimate_provider_cost

    def priced(**kwargs: Any) -> Any:
        estimate = original(**kwargs)
        if kwargs["provider"] != "fake":
            return estimate
        usd = Decimal(estimate.tokens_out + estimate.token_thinking) * TEST_OUT_RATE
        return dataclasses.replace(estimate, estimate_usd=float(usd), price_status="priced")

    monkeypatch.setattr(usage_ledger, "estimate_provider_cost", priced)


class SlowFakeText(FakeTextAdapter):
    """Holds each call open so concurrent reservations overlap."""

    def __init__(self, delay: float = 0.3) -> None:
        super().__init__()
        self.calls = 0
        self._delay = delay

    async def generate_structured(self, request: ModelRequest) -> ModelResult:
        self.calls += 1
        await asyncio.sleep(self._delay)
        return await super().generate_structured(request)


def _worst_case_request() -> ModelRequest:
    # Input tokens are free at the test rate, so the worst case is the output cap alone.
    return sample_request(max_output_tokens=WORST_OUT_TOKENS)


async def _reserve(db: Db, settings: Settings, **kwargs: Any) -> Reservation:
    async with db.factory() as session:
        reservation = await UsageLedger(session, settings).reserve(
            workspace_id=db.workspace_id, **kwargs
        )
        await session.commit()
        return reservation


# --- acceptance --------------------------------------------------------------------


async def test_call_that_could_pass_the_budget_never_reaches_the_sdk(
    db: Db, settings: Settings
) -> None:
    request = sample_request(max_output_tokens=2_000)
    worst = estimate_provider_cost(
        provider="openai",
        model="gpt-4o",
        token_in=estimate_tokens(text_input_chars(request)),
        token_out=request.max_output_tokens,
    )
    assert Decimal("0.02") <= Decimal(str(worst.estimate_usd)) < Decimal("0.021")
    await _set_limits(db, spend_cap="1.00", spend_used="0.99")  # $0.01 left

    create = AsyncMock(return_value=openai_response('{"answer": "unused"}'))
    sdk = SimpleNamespace(responses=SimpleNamespace(create=create))
    model = MeteredTextModel(
        OpenAITextAdapter(api_key="sk-test", model="gpt-4o", client=sdk), settings=settings
    )
    async with _billed(db, "lesson_chat.answer"):
        with pytest.raises(WorkspaceQuotaExceeded) as excinfo:
            await model.generate_structured(request)

    create.assert_not_called()
    assert excinfo.value.code == SPEND_QUOTA_CODE
    assert excinfo.value.status_code == 402
    assert excinfo.value.message == BUDGET_MESSAGE
    rows = await _rows(db)
    assert len(rows) == 1
    refused = rows[0]
    assert refused.status == REFUSED_BUDGET
    assert (refused.token_in, refused.token_out) == (None, None)
    assert not refused.cost_estimate_usd
    assert (refused.provider, refused.model, refused.operation) == (
        "openai",
        "gpt-4o",
        "lesson_chat.answer",
    )
    assert refused.metadata_json["refusal_code"] == SPEND_QUOTA_CODE
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open, limits.requests_used) == (0, 0, 0)
    assert Decimal(str(limits.estimated_spend_usd)) == Decimal("0.99")


async def test_ten_concurrent_calls_only_three_worst_cases_fit(
    db: Db, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _price_fake_at_test_rate(monkeypatch)
    await _set_limits(db, spend_cap=str(WORST_USD * 3))
    inner = SlowFakeText()
    model = MeteredTextModel(inner, settings=settings)

    async def one() -> str:
        try:
            await model.generate_structured(_worst_case_request())
        except WorkspaceQuotaExceeded as exc:
            assert exc.code == SPEND_QUOTA_CODE
            return "refused"
        return "ran"

    async with _billed(db):
        outcomes = await asyncio.gather(*(one() for _ in range(10)))

    assert outcomes.count("ran") == 3
    assert outcomes.count("refused") == 7
    assert inner.calls == 3
    rows = await _rows(db)
    assert sum(r.status == "succeeded" for r in rows) == 3
    assert sum(r.status == REFUSED_BUDGET for r in rows) == 7
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open) == (0, 0)
    assert Decimal(str(limits.spend_reserved_usd)) == 0


async def test_settling_replaces_the_reservation_with_real_usage(
    db: Db, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _price_fake_at_test_rate(monkeypatch)
    await _set_limits(db)
    model = MeteredTextModel(FakeTextAdapter(), settings=settings)
    async with _billed(db):
        result = await model.generate_structured(_worst_case_request())

    rows = await _rows(db)
    assert [r.id for r in rows] == [result.usage.ledger_id]
    row = rows[0]
    real_tokens = (row.token_in or 0) + (row.token_out or 0)
    assert 0 < real_tokens < WORST_OUT_TOKENS  # used far less than it reserved
    limits = await _limits(db)
    assert limits.tokens_used == real_tokens
    assert Decimal(str(limits.estimated_spend_usd)) == pytest.approx(
        Decimal(str(row.cost_estimate_usd))
    )
    assert limits.tokens_reserved == 0
    assert Decimal(str(limits.spend_reserved_usd)) == 0
    assert limits.reservations_open == 0
    async with db.factory() as session:
        reservation = await session.scalar(select(UsageReservation))
        assert reservation is not None and reservation.released_at is not None
    assert row.idempotency_key == f"reservation:{reservation.id}"


async def test_open_reservation_stops_counting_after_ten_minutes_and_is_swept(
    db: Db, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    await _set_limits(db, tokens_cap=1_000)
    crashed = await _reserve(db, settings, provider="fake", model="fake", token_in=800)

    with pytest.raises(WorkspaceQuotaExceeded) as excinfo:
        await _reserve(db, settings, provider="fake", model="fake", token_in=300)
    assert excinfo.value.code == TOKEN_QUOTA_CODE
    assert excinfo.value.status_code == 429

    async with db.factory() as session:
        await session.execute(
            update(UsageReservation)
            .where(UsageReservation.id == crashed.id)
            .values(created_at=utcnow() - timedelta(minutes=11))
        )
        await session.commit()

    # The sweep ran on the first reserve and will not run again within the minute:
    # the check alone must ignore the stale hold.
    fresh = await _reserve(db, settings, provider="fake", model="fake", token_in=300)
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open) == (1_100, 2)

    caplog.set_level(logging.INFO, logger="app.services.usage_ledger")
    async with db.factory() as session:
        swept = await UsageLedger(session, settings).sweep_stale()
        await session.commit()
    assert swept == 1
    assert any(r.message == "usage_reservations_swept" for r in caplog.records)
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open) == (fresh.tokens, 1)
    async with db.factory() as session:
        stale = await session.get(UsageReservation, crashed.id)
        assert stale is not None and stale.released_at is not None

    async with db.factory() as session:
        assert await UsageLedger(session, settings).sweep_stale() == 0


async def test_settling_twice_adds_once(db: Db, settings: Settings) -> None:
    await _set_limits(db)
    reservation = await _reserve(
        db, settings, provider="openai", model="gpt-4o-mini", token_in=1_000, token_out=500
    )
    usage = {
        "user_id": db.user_id,
        "provider": "openai",
        "model": "gpt-4o-mini",
        "operation": "lesson_chat.answer",
        "request_hash": "h" * 64,
        "token_in": 120,
        "token_out": 30,
    }
    ids = []
    for _ in range(2):
        async with db.factory() as session:
            run = await UsageLedger(session, settings).settle(reservation, **usage)
            await session.commit()
            ids.append(run.id)

    assert ids[0] == ids[1]
    assert len(await _rows(db)) == 1
    limits = await _limits(db)
    assert (limits.tokens_used, limits.requests_used) == (150, 1)
    assert (limits.tokens_reserved, limits.reservations_open) == (0, 0)
    assert Decimal(str(limits.spend_reserved_usd)) == 0


async def test_settling_after_a_sweep_adds_usage_without_releasing_twice(
    db: Db, settings: Settings
) -> None:
    await _set_limits(db)
    reservation = await _reserve(db, settings, provider="fake", model="fake", token_in=400)
    async with db.factory() as session:
        await session.execute(
            update(UsageReservation).values(created_at=utcnow() - timedelta(minutes=11))
        )
        assert await UsageLedger(session, settings).sweep_stale() == 1
        await session.commit()
    async with db.factory() as session:
        await UsageLedger(session, settings).settle(
            reservation,
            provider="fake",
            model="fake",
            operation="lesson_chat.answer",
            request_hash="h",
            token_in=40,
            token_out=10,
        )
        await session.commit()
    limits = await _limits(db)
    assert (limits.tokens_used, limits.tokens_reserved, limits.reservations_open) == (50, 0, 0)


# --- contract details ----------------------------------------------------------------


async def test_unpriced_model_reserves_tokens_only_and_warns_once(
    db: Db, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    await _set_limits(db, spend_cap="1", spend_used="5")  # already over the spend cap
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        reservation = await _reserve(
            db, settings, provider="mystery-ai", model="m-1", token_in=100, token_out=50
        )
        assert reservation.price_status == "unpriced"
        assert reservation.spend_usd == 0
    limits = await _limits(db)
    assert limits.tokens_reserved == 300
    assert Decimal(str(limits.spend_reserved_usd)) == 0
    warnings = [r for r in caplog.records if r.message == "budget_reservation_unpriced_model"]
    assert len(warnings) == 1
    assert not [r for r in caplog.records if r.message == "cost_unpriced_provider"]

    await _set_limits_tokens(db, tokens_cap=350)
    with pytest.raises(WorkspaceQuotaExceeded) as excinfo:
        await _reserve(db, settings, provider="mystery-ai", model="m-1", token_in=100)
    assert excinfo.value.code == TOKEN_QUOTA_CODE


async def _set_limits_tokens(db: Db, *, tokens_cap: int) -> None:
    async with db.factory() as session:
        await session.execute(
            update(UsageLimit)
            .where(UsageLimit.workspace_id == db.workspace_id)
            .values(tokens_cap=tokens_cap)
        )
        await session.commit()


async def test_fake_provider_reserves_at_zero_cost(db: Db, settings: Settings) -> None:
    await _set_limits(db)
    request = sample_request()
    reservation = await _reserve(
        db,
        settings,
        provider="fake",
        model="fake",
        token_in=estimate_tokens(text_input_chars(request)),
        token_out=request.max_output_tokens,
    )
    assert reservation.spend_usd == 0
    assert reservation.price_status == "free"
    assert reservation.tokens == estimate_tokens(text_input_chars(request)) + 400


def test_worst_case_input_is_ceil_chars_over_four() -> None:
    assert [estimate_tokens(n) for n in (0, 1, 4, 5, 8, 9)] == [0, 1, 1, 2, 2, 3]
    request = sample_request()
    evidence = '[{"id": "seg_fixture_01", "text": "Fixture: clarify requirements."}]'
    assert text_input_chars(request) == (
        len(request.instructions) + len(request.user_input) + len(evidence)
    )


async def test_embedding_reserves_its_input_tokens_and_is_refused_before_the_adapter(
    db: Db, settings: Settings
) -> None:
    class CountingEmbed(FakeEmbeddingAdapter):
        calls = 0

        async def embed_documents_with_usage(self, texts: list[str]) -> EmbeddingResult:
            CountingEmbed.calls += 1
            return await super().embed_documents_with_usage(texts)

    await _set_limits(db, tokens_cap=10)
    model = MeteredEmbeddingModel(CountingEmbed(), settings=settings)
    async with _billed(db, "embed.query"):
        with pytest.raises(WorkspaceQuotaExceeded) as excinfo:
            await model.embed_query("x" * 100)  # 25 estimated tokens > 10
        assert excinfo.value.code == TOKEN_QUOTA_CODE
        assert CountingEmbed.calls == 0
        await model.embed_query("short")  # 2 tokens fit
    assert CountingEmbed.calls == 1
    statuses = [r.status for r in await _rows(db)]
    assert statuses == [REFUSED_BUDGET, "succeeded"]
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open) == (0, 0)


async def test_sweep_runs_at_most_once_a_minute(
    db: Db, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _set_limits(db)
    sweeps = 0
    original = UsageLedger.sweep_stale

    async def counting(self: UsageLedger, **kwargs: Any) -> int:
        nonlocal sweeps
        sweeps += 1
        return await original(self, **kwargs)

    monkeypatch.setattr(UsageLedger, "sweep_stale", counting)
    for _ in range(3):
        await _reserve(db, settings, provider="fake", model="fake", token_in=1)
    assert sweeps == 1
    assert usage_ledger._last_sweep_at is not None
    monkeypatch.setattr(usage_ledger, "_last_sweep_at", usage_ledger._last_sweep_at - 61)
    await _reserve(db, settings, provider="fake", model="fake", token_in=1)
    assert sweeps == 2


async def test_failed_and_cancelled_calls_release_their_reservation(
    db: Db, settings: Settings
) -> None:
    await _set_limits(db)

    class Boom(FakeTextAdapter):
        async def generate_structured(self, request: ModelRequest) -> ModelResult:
            raise RuntimeError("provider down")

    class Hang(FakeTextAdapter):
        async def generate_structured(self, request: ModelRequest) -> ModelResult:
            await asyncio.sleep(30)
            raise AssertionError("not reached")

    async with _billed(db):
        with pytest.raises(RuntimeError):
            await MeteredTextModel(Boom(), settings=settings).generate_structured(
                sample_request()
            )
        with anyio.move_on_after(0.2):
            await MeteredTextModel(Hang(), settings=settings).generate_structured(
                sample_request()
            )

    statuses = [(r.status, r.metadata_json.get("error_code")) for r in await _rows(db)]
    assert statuses == [("failed", "RuntimeError"), ("failed", "cancelled")]
    limits = await _limits(db)
    assert (limits.tokens_reserved, limits.reservations_open) == (0, 0)


def test_quota_error_status_codes() -> None:
    assert WorkspaceQuotaExceeded(SPEND_QUOTA_CODE, BUDGET_MESSAGE).status_code == 402
    assert WorkspaceQuotaExceeded(TOKEN_QUOTA_CODE, BUDGET_MESSAGE).status_code == 429
    assert WorkspaceQuotaExceeded("USAGE_QUOTA_EXCEEDED", "x").status_code == 429


# --- lesson chat route ---------------------------------------------------------------


def test_lesson_chat_question_refused_for_budget_returns_402_with_the_message(
    client: TestClient,
) -> None:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": "budget-chat@example.com", "password": "correct-horse-1", "name": "L"},
    )
    assert response.status_code == 201, response.text
    workspace_id = uuid.UUID(response.json()["workspace"]["id"])
    video_id = uuid.uuid4().hex[:11]
    saved = client.post(
        "/api/v1/learning-history",
        headers=auth_csrf_headers(client),
        json={
            "youtube_video_id": video_id,
            "title": "Lesson",
            "channel_title": "Known channel",
            "summary": "Summary",
            "key_points": ["Point"],
            "transcript": "Photosynthesis converts sunlight into glucose in leaves.",
            "source_url": f"https://www.youtube.com/watch?v={video_id}",
        },
    )
    assert saved.status_code == 200, saved.text
    lesson_id = saved.json()["video"]["id"]
    factory: async_sessionmaker[AsyncSession] = client.app.state.session_factory  # type: ignore[attr-defined]

    async def _exhaust() -> int:
        async with factory() as session:
            await UsageLedger(session, Settings())._ensure_period_row(
                workspace_id, current_period()
            )
            await session.execute(
                update(UsageLimit)
                .where(UsageLimit.workspace_id == workspace_id)
                .values(estimated_spend_usd=UsageLimit.spend_cap_usd + 1)
            )
            await session.commit()
            return len(
                (
                    await session.execute(
                        select(ProviderRun.id).where(ProviderRun.workspace_id == workspace_id)
                    )
                ).all()
            )

    before = anyio.run(_exhaust)
    for path, body in (
        (
            f"/api/v1/lesson-chat/videos/{lesson_id}/retrieve",
            {"question": "How is glucose made?", "external_search": False, "sources": []},
        ),
        (
            f"/api/v1/lesson-chat/videos/{lesson_id}/messages",
            {
                "question": "How is glucose made?",
                "explanation_mode": "standard",
                "external_search": False,
            },
        ),
    ):
        refused = client.post(path, headers=auth_csrf_headers(client), json=body)
        assert refused.status_code == 402, refused.text
        error = refused.json()["error"]
        assert error["code"] == SPEND_QUOTA_CODE
        assert error["message"] == BUDGET_MESSAGE

    async def _new_rows() -> list[ProviderRun]:
        async with factory() as session:
            rows = (
                await session.execute(
                    select(ProviderRun)
                    .where(ProviderRun.workspace_id == workspace_id)
                    .order_by(ProviderRun.created_at.asc())
                )
            ).scalars()
            return list(rows)[before:]

    new = anyio.run(_new_rows)
    assert new and all(r.status == REFUSED_BUDGET for r in new)


def test_quota_handler_maps_an_unhandled_refusal(client: TestClient) -> None:
    from app.core.errors import quota_exceeded_handler

    app = client.app
    assert app.exception_handlers[WorkspaceQuotaExceeded] is quota_exceeded_handler  # type: ignore[attr-defined]

