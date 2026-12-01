"""Session 10 — one LLM call ledger: pricing, atomic totals, caps, idempotency (offline)."""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from pathlib import Path

import anyio
import pytest
from app.ai.metering import MeteredTextModel
from app.ai.text.fake import FakeTextAdapter
from app.core.observability.cost import PRICE_TABLE, estimate_provider_cost
from app.core.observability.llm_context import llm_call_context
from app.core.settings import Settings, clear_settings_cache
from app.db.models import Playlist, PlaylistItem, ProviderRun, Video
from app.db.models.usage import UsageLimit
from app.db.seed import seed_fixture_video
from app.services.playlist_synthesis import PlaylistSynthesisService
from app.services.summarization import SummarizationService
from app.services.tutor import TutorService
from app.services.usage import UsageService, WorkspaceQuotaExceeded, current_period
from app.services.usage_ledger import UsageLedger, ledger_idempotency_key
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth_helpers import TEST_PASSWORD, auth_csrf_headers

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "transcripts"
# Read before the `settings` fixture points DATABASE_URL at SQLite.
_POSTGRES_URL = os.environ.get("LEDGER_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL", "")


class PricedFakeText(FakeTextAdapter):
    """Offline fake whose usage is labelled as a priced model, so spend is non-zero."""

    provider = "openai"

    def __init__(self) -> None:
        super().__init__(model="gpt-4o-mini")


def _metered(settings: Settings) -> MeteredTextModel:
    """The priced fake behind the session 11 metering layer, as the factory wraps it."""
    return MeteredTextModel(PricedFakeText(), settings=settings)


def _billed_to(
    client: TestClient, workspace_id: uuid.UUID, user_id: uuid.UUID | None = None
):  # type: ignore[no-untyped-def]
    return llm_call_context(
        workspace_id=workspace_id,
        user_id=user_id,
        operation="test",
        session_factory=_factory(client),
    )


def _register(client: TestClient, email: str) -> tuple[uuid.UUID, uuid.UUID]:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": TEST_PASSWORD, "name": "Ledger"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return uuid.UUID(body["workspace"]["id"]), uuid.UUID(body["user"]["id"])


def _factory(client: TestClient) -> async_sessionmaker[AsyncSession]:
    return client.app.state.session_factory


def _totals(client: TestClient, workspace_id: uuid.UUID) -> tuple[int, Decimal, int]:
    async def _run() -> tuple[int, Decimal, int]:
        async with _factory(client)() as session:
            row = await session.scalar(
                select(UsageLimit).where(
                    UsageLimit.workspace_id == workspace_id,
                    UsageLimit.period == current_period(),
                )
            )
            if row is None:
                return 0, Decimal(0), 0
            return row.tokens_used, Decimal(str(row.estimated_spend_usd)), row.requests_used

    return anyio.run(_run)


def _runs(client: TestClient, workspace_id: uuid.UUID, operation_prefix: str) -> list[ProviderRun]:
    async def _run() -> list[ProviderRun]:
        async with _factory(client)() as session:
            result = await session.execute(
                select(ProviderRun).where(
                    ProviderRun.workspace_id == workspace_id,
                    ProviderRun.operation.startswith(operation_prefix),
                )
            )
            return list(result.scalars().all())

    return anyio.run(_run)


def _upload(client: TestClient, video_id: uuid.UUID, *, idem: str) -> None:
    raw = (FIXTURES / "long_fixture.srt").read_bytes()
    response = client.post(
        f"/api/v1/videos/{video_id}/transcripts",
        headers={**auth_csrf_headers(client), "Idempotency-Key": idem},
        data={"rights_attested": "true", "source_kind": "srt"},
        files={"file": ("long_fixture.srt", raw, "application/x-subrip")},
    )
    assert response.status_code == 202, response.text


def _seed_video(client: TestClient, settings: Settings, workspace_id: uuid.UUID) -> uuid.UUID:
    async def _run() -> uuid.UUID:
        async with _factory(client)() as session:
            video_id = await seed_fixture_video(
                session,
                settings,
                workspace_id=workspace_id,
                youtube_video_id=f"ledger{uuid.uuid4().hex[:8]}",
                title="Fixture video for ledger tests (synthetic)",
            )
            await session.commit()
            return video_id

    return anyio.run(_run)


async def _record(
    session: AsyncSession,
    settings: Settings,
    workspace_id: uuid.UUID,
    **overrides: object,
) -> ProviderRun:
    kwargs: dict[str, object] = {
        "workspace_id": workspace_id,
        "provider": "openai",
        "model": "gpt-4o-mini",
        "operation": "unit_test",
        "request_hash": uuid.uuid4().hex,
        "token_in": 1_000,
        "token_out": 500,
        "latency_ms": 5,
    }
    kwargs.update(overrides)
    return await UsageLedger(session, settings).record(**kwargs)  # type: ignore[arg-type]


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRANSCRIPT_STORAGE_PATH", str(tmp_path / "store"))
    clear_settings_cache()


# --- ledger row and pricing -------------------------------------------------------


def test_record_writes_priced_row_and_adds_to_totals(
    client: TestClient, settings: Settings
) -> None:
    workspace_id, user_id = _register(client, "ledger-row@example.com")
    expected = estimate_provider_cost(
        provider="openai", model="gpt-4o-mini", token_in=1_000, token_out=500
    )

    async def _run() -> ProviderRun:
        async with _factory(client)() as session:
            run = await _record(
                session,
                settings,
                workspace_id,
                user_id=user_id,
                request_id="req-ledger-1",
                trace_id="t" * 32,
                source="web",
                metadata_json={"hit_count": 3},
            )
            await session.commit()
            return run

    run = anyio.run(_run)
    assert run.price_status == "priced"
    assert run.price_version == PRICE_TABLE.version
    assert run.cost_estimate_usd == pytest.approx(expected.estimate_usd)
    assert run.user_id == user_id
    assert run.request_id == "req-ledger-1"
    assert run.source == "web"
    assert run.attempt == 1
    assert run.metadata_json is not None
    assert run.metadata_json["hit_count"] == 3
    assert "over_cap" not in run.metadata_json

    tokens, spend, requests = _totals(client, workspace_id)
    assert tokens == 1_500
    assert spend == pytest.approx(Decimal(str(expected.estimate_usd)), abs=Decimal("0.000001"))
    assert requests == 1


def test_fake_provider_is_free_and_unknown_provider_adds_tokens_not_spend(
    client: TestClient, settings: Settings
) -> None:
    workspace_id, _ = _register(client, "ledger-free@example.com")

    async def _run() -> tuple[ProviderRun, ProviderRun]:
        async with _factory(client)() as session:
            fake = await _record(session, settings, workspace_id, provider="fake", model="x")
            unknown = await _record(session, settings, workspace_id, provider="mystery", model="m")
            await session.commit()
            return fake, unknown

    fake, unknown = anyio.run(_run)
    assert fake.price_status == "free"
    assert fake.cost_estimate_usd == 0.0
    assert unknown.price_status == "unpriced"
    assert unknown.cost_estimate_usd is None
    tokens, spend, requests = _totals(client, workspace_id)
    assert tokens == 3_000
    assert spend == 0
    assert requests == 2


def test_failed_row_without_tokens_adds_a_request_only(
    client: TestClient, settings: Settings
) -> None:
    workspace_id, _ = _register(client, "ledger-failed@example.com")

    async def _run() -> None:
        async with _factory(client)() as session:
            await _record(
                session, settings, workspace_id, token_in=None, token_out=None, status="failed"
            )
            await session.commit()

    anyio.run(_run)
    assert _totals(client, workspace_id) == (0, Decimal(0), 1)


def test_same_idempotency_key_adds_once(client: TestClient, settings: Settings) -> None:
    workspace_id, _ = _register(client, "ledger-idem@example.com")
    key = ledger_idempotency_key(workspace_id, "unit_test", "hash-1")

    async def _run() -> tuple[uuid.UUID, uuid.UUID]:
        async with _factory(client)() as session:
            first = await _record(session, settings, workspace_id, idempotency_key=key)
            await session.commit()
        async with _factory(client)() as session:
            second = await _record(session, settings, workspace_id, idempotency_key=key)
            await session.commit()
        return first.id, second.id

    first_id, second_id = anyio.run(_run)
    assert first_id == second_id
    tokens, _, requests = _totals(client, workspace_id)
    assert tokens == 1_500
    assert requests == 1
    assert len(_runs(client, workspace_id, "unit_test")) == 1


# --- caps --------------------------------------------------------------------------


def _set_caps(
    client: TestClient,
    settings: Settings,
    workspace_id: uuid.UUID,
    *,
    tokens_cap: int | None = None,
    spend_cap: Decimal | None = None,
) -> None:
    async def _run() -> None:
        async with _factory(client)() as session:
            row = await UsageService(session, settings)._row(workspace_id)
            if tokens_cap is not None:
                row.tokens_cap = tokens_cap
            if spend_cap is not None:
                row.spend_cap_usd = spend_cap
            await session.commit()

    anyio.run(_run)


def test_record_over_token_cap_keeps_usage_flags_row_and_raises(
    client: TestClient, settings: Settings
) -> None:
    workspace_id, _ = _register(client, "ledger-cap@example.com")
    _set_caps(client, settings, workspace_id, tokens_cap=2_000)

    async def _run() -> str:
        async with _factory(client)() as session:
            await _record(session, settings, workspace_id, request_hash="under")
            await session.commit()
        async with _factory(client)() as session:
            with pytest.raises(WorkspaceQuotaExceeded) as exc:
                await _record(session, settings, workspace_id, request_hash="over")
            # The caller rolls back after the error; billed usage must survive.
            await session.rollback()
            return exc.value.code

    assert anyio.run(_run) == "WORKSPACE_TOKEN_QUOTA_EXCEEDED"
    tokens, _, requests = _totals(client, workspace_id)
    assert tokens == 3_000
    assert requests == 2
    runs = {r.request_hash: r for r in _runs(client, workspace_id, "unit_test")}
    assert runs["over"].metadata_json is not None
    assert runs["over"].metadata_json.get("over_cap") is True
    assert not (runs["under"].metadata_json or {}).get("over_cap")


def test_record_over_spend_cap_raises_spend_code(client: TestClient, settings: Settings) -> None:
    workspace_id, _ = _register(client, "ledger-spend@example.com")
    _set_caps(client, settings, workspace_id, spend_cap=Decimal("0.000001"))

    async def _run() -> str:
        async with _factory(client)() as session:
            with pytest.raises(WorkspaceQuotaExceeded) as exc:
                await _record(session, settings, workspace_id)
            return exc.value.code

    assert anyio.run(_run) == "WORKSPACE_SPEND_QUOTA_EXCEEDED"
    _, spend, _ = _totals(client, workspace_id)
    assert spend > 0

    async def _blocked() -> None:
        async with _factory(client)() as session:
            with pytest.raises(WorkspaceQuotaExceeded) as exc:
                await UsageService(session, settings).check_request_allowed(workspace_id)
            assert exc.value.code == "WORKSPACE_SPEND_QUOTA_EXCEEDED"

    anyio.run(_blocked)


# --- concurrency ---------------------------------------------------------------------


async def _record_concurrently(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    workspace_id: uuid.UUID,
    count: int,
) -> None:
    async def _one(index: int) -> None:
        async with factory() as session:
            await _record(
                session,
                settings,
                workspace_id,
                request_hash=f"concurrent-{index}",
                token_in=100 + index,
                token_out=10,
            )
            await session.commit()

    async with anyio.create_task_group() as group:
        for index in range(count):
            group.start_soon(_one, index)


def _expected_concurrent(count: int) -> tuple[int, Decimal]:
    tokens = sum(100 + i + 10 for i in range(count))
    spend = sum(
        Decimal(
            str(
                estimate_provider_cost(
                    provider="openai", model="gpt-4o-mini", token_in=100 + i, token_out=10
                ).estimate_usd
            )
        )
        for i in range(count)
    )
    return tokens, spend


def test_twenty_concurrent_records_lose_no_increments_sqlite(settings: Settings) -> None:
    """
    SQLite with one shared connection — the offline variant.

    All sessions join one outer transaction on the shared connection, so the 20
    records interleave at every await. aiosqlite cannot commit while another
    task's statement is mid-fetch, so the outer transaction commits once at the end.
    """
    from app.db.base import Base
    from app.db.models import User, Workspace
    from app.db.session import create_engine

    async def _run() -> tuple[int, Decimal, int, int]:
        engine = create_engine(settings, url="sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with engine.connect() as conn:
                await conn.begin()

                def factory() -> AsyncSession:
                    return AsyncSession(bind=conn, join_transaction_mode="rollback_only")

                async with factory() as session:
                    user = User(email="ledger-concurrent@example.com", password_hash="x")
                    session.add(user)
                    await session.flush()
                    workspace = Workspace(name="ledger concurrency", owner_user_id=user.id)
                    session.add(workspace)
                    await session.flush()
                    workspace_id = workspace.id
                    await session.commit()
                await _record_concurrently(factory, settings, workspace_id, 20)  # type: ignore[arg-type]
                await conn.commit()
            async with AsyncSession(engine) as session:
                row = await session.scalar(
                    select(UsageLimit).where(UsageLimit.workspace_id == workspace_id)
                )
                assert row is not None
                run_count = await session.scalar(
                    select(func.count())
                    .select_from(ProviderRun)
                    .where(ProviderRun.workspace_id == workspace_id)
                )
                return (
                    row.tokens_used,
                    Decimal(str(row.estimated_spend_usd)),
                    row.requests_used,
                    int(run_count or 0),
                )
        finally:
            await engine.dispose()

    tokens, spend, requests, run_count = anyio.run(_run)
    expected_tokens, expected_spend = _expected_concurrent(20)
    assert requests == 20
    assert run_count == 20
    assert tokens == expected_tokens
    assert spend == pytest.approx(expected_spend, abs=Decimal("0.00002"))


@pytest.mark.integration
def test_twenty_concurrent_records_lose_no_increments_postgres(settings: Settings) -> None:
    """Runs against a migrated Postgres when DATABASE_URL points at one."""
    url = _POSTGRES_URL
    if not url.startswith(("postgres://", "postgresql://", "postgresql+asyncpg://")):
        pytest.skip("Postgres DATABASE_URL not available for the ledger concurrency test")

    from app.db.models import User, Workspace
    from app.db.session import create_engine, create_session_factory

    async def _run() -> tuple[int, Decimal, int]:
        engine = create_engine(settings, url=url)
        factory = create_session_factory(engine)
        try:
            async with factory() as session:
                user = User(email=f"ledger-{uuid.uuid4().hex}@example.com", password_hash="x")
                session.add(user)
                await session.flush()
                workspace = Workspace(name="ledger concurrency", owner_user_id=user.id)
                session.add(workspace)
                await session.flush()
                workspace_id, user_id = workspace.id, user.id
                await session.commit()
            try:
                await _record_concurrently(factory, settings, workspace_id, 20)
                async with factory() as session:
                    row = await session.scalar(
                        select(UsageLimit).where(UsageLimit.workspace_id == workspace_id)
                    )
                    assert row is not None
                    return (
                        row.tokens_used,
                        Decimal(str(row.estimated_spend_usd)),
                        row.requests_used,
                    )
            finally:
                async with factory() as session:
                    await session.delete(await session.get(Workspace, workspace_id))
                    await session.delete(await session.get(User, user_id))
                    await session.commit()
        finally:
            await engine.dispose()

    tokens, spend, requests = anyio.run(_run)
    expected_tokens, expected_spend = _expected_concurrent(20)
    assert requests == 20
    assert tokens == expected_tokens
    assert spend == pytest.approx(expected_spend, abs=Decimal("0.00002"))


# --- the three services that were not counted before ---------------------------------


def test_summaries_now_count_tokens_and_spend(
    client: TestClient, settings: Settings, storage: None
) -> None:
    workspace_id, _ = _register(client, "ledger-summary@example.com")
    video_id = _seed_video(client, settings, workspace_id)
    _upload(client, video_id, idem="ledger-summary-1")
    before_tokens, before_spend, _ = _totals(client, workspace_id)

    async def _run() -> None:
        async with _billed_to(client, workspace_id), _factory(client)() as session:
            await SummarizationService(
                session, settings, text_model=_metered(settings)
            ).summarize_video(workspace_id=workspace_id, video_id=video_id)
            await session.commit()

    anyio.run(_run)
    after_tokens, after_spend, _ = _totals(client, workspace_id)
    assert after_tokens > before_tokens
    assert after_spend > before_spend
    priced = [
        r for r in _runs(client, workspace_id, "summary:") if r.model == "gpt-4o-mini"
    ]
    assert priced and all(r.price_status == "priced" for r in priced)
    assert all(r.tokens_estimated for r in priced)
    # One row per model call, written by the metering layer: keyed by its budget
    # reservation (session 12), never by a service-level key.
    assert all(
        (r.idempotency_key or "").startswith("reservation:") and r.status == "succeeded"
        for r in priced
    )

    # Re-running hits the summary cache: no new calls and no added usage.
    anyio.run(_run)
    assert _totals(client, workspace_id)[:2] == (after_tokens, after_spend)


def test_tutor_now_counts_tokens_spend_user_and_latency(
    client: TestClient, settings: Settings, storage: None
) -> None:
    workspace_id, user_id = _register(client, "ledger-tutor@example.com")
    video_id = _seed_video(client, settings, workspace_id)
    _upload(client, video_id, idem="ledger-tutor-1")
    before_tokens, before_spend, _ = _totals(client, workspace_id)

    async def _run() -> None:
        async with _billed_to(client, workspace_id, user_id), _factory(client)() as session:
            await TutorService(session, settings, text_model=_metered(settings)).generate_deck(
                workspace_id=workspace_id, user_id=user_id, video_id=video_id
            )
            await session.commit()

    anyio.run(_run)
    after_tokens, after_spend, _ = _totals(client, workspace_id)
    assert after_tokens > before_tokens
    assert after_spend > before_spend
    runs = _runs(client, workspace_id, "tutor_quiz")
    assert len(runs) == 1
    assert runs[0].user_id == user_id
    assert runs[0].price_status == "priced"
    assert runs[0].latency_ms is not None and runs[0].latency_ms >= 0


def test_playlist_synthesis_now_counts_tokens_and_spend(
    client: TestClient, settings: Settings, storage: None
) -> None:
    workspace_id, _ = _register(client, "ledger-playlist@example.com")

    async def _seed() -> tuple[uuid.UUID, list[uuid.UUID]]:
        async with _factory(client)() as session:
            playlist = Playlist(
                workspace_id=workspace_id,
                youtube_playlist_id="PLfixtureLedger",
                title="Fixture ledger course (synthetic)",
                status="imported",
                total_items=2,
            )
            session.add(playlist)
            await session.flush()
            video_ids = []
            for idx in range(2):
                video = Video(
                    workspace_id=workspace_id,
                    youtube_video_id=f"ledgerVid{idx:02d}",
                    title=f"Fixture ledger lecture {idx + 1} (synthetic)",
                    channel_title="LearnLens Fixtures",
                    duration_seconds=300,
                    source_url=f"https://www.youtube.com/watch?v=ledgerVid{idx:02d}",
                    status="needs_transcript",
                    metadata_json={"fixture_data": True},
                )
                session.add(video)
                await session.flush()
                video_ids.append(video.id)
                session.add(
                    PlaylistItem(
                        playlist_id=playlist.id,
                        video_id=video.id,
                        playlist_position=idx,
                        youtube_video_id=video.youtube_video_id,
                        state="needs_transcript",
                    )
                )
            await session.commit()
            return playlist.id, video_ids

    playlist_id, video_ids = anyio.run(_seed)
    for idx, video_id in enumerate(video_ids):
        _upload(client, video_id, idem=f"ledger-playlist-{idx}")
    before_tokens, before_spend, _ = _totals(client, workspace_id)

    async def _run() -> None:
        async with _billed_to(client, workspace_id), _factory(client)() as session:
            await PlaylistSynthesisService(
                session, settings, text_model=_metered(settings)
            ).synthesize(workspace_id=workspace_id, playlist_id=playlist_id)
            await session.commit()

    anyio.run(_run)
    after_tokens, after_spend, _ = _totals(client, workspace_id)
    assert after_tokens > before_tokens
    assert after_spend > before_spend
    runs = _runs(client, workspace_id, "summary:playlist:course")
    assert len(runs) == 1
    assert runs[0].price_status == "priced"
    assert runs[0].metadata_json["playlist_id"] == str(playlist_id)
    assert "coverage_label" in runs[0].metadata_json


def test_usage_endpoint_reports_price_version(client: TestClient) -> None:
    _register(client, "ledger-usage@example.com")
    response = client.get("/api/v1/usage")
    assert response.status_code == 200, response.text
    assert response.json()["estimated_cost"]["estimate_version"] == PRICE_TABLE.version


def test_provider_run_count_matches_rows(client: TestClient, settings: Settings) -> None:
    workspace_id, _ = _register(client, "ledger-count@example.com")

    async def _run() -> int:
        async with _factory(client)() as session:
            await _record(session, settings, workspace_id)
            await _record(session, settings, workspace_id)
            await session.commit()
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(ProviderRun)
                    .where(ProviderRun.workspace_id == workspace_id)
                )
                or 0
            )

    assert anyio.run(_run) == 2
    assert client.get("/api/v1/usage").json()["counts"]["provider_runs"] == 2
