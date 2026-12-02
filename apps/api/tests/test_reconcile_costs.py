"""Session 15 — reconcile the ledger with billing exports (fixture exports only, offline)."""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anyio
import pytest
from app.core.settings import clear_settings_cache
from app.db.models import ProviderRun
from app.ops import reconcile_costs as rc
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

FIXTURES = Path(__file__).parent / "fixtures" / "billing"
PERIOD = "2026-11"
EXPORTS = [
    FIXTURES / "openai_costs.fixture.csv",
    FIXTURES / "google_billing.fixture.csv",
    FIXTURES / "deepseek_usage.fixture.csv",
    FIXTURES / "tavily_usage.fixture.csv",
]
SECRETS = ("sk-live-fixture-SECRET-123", "AIzaFixtureSECRET456", "tvly-fixture-SECRET-789")


def _workspace(client: TestClient) -> uuid.UUID:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": "ops@example.com", "password": "correct-horse-1", "name": "Ops"},
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["workspace"]["id"])


def _run(workspace_id: uuid.UUID, day: int, provider: str, model: str, cost: float | None,
         *, token_in: int = 100, token_out: int = 10, units: int | None = None,
         price_status: str = "priced") -> ProviderRun:
    return ProviderRun(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        provider=provider,
        model=model,
        operation="fixture.op",
        request_hash=uuid.uuid4().hex,
        prompt_version="",
        token_in=token_in,
        token_out=token_out,
        unit_count=units,
        cost_estimate_usd=cost,
        latency_ms=10,
        status="succeeded",
        price_status=price_status,
        source="api",
        attempt=1,
        metadata_json={"note": "metadata is never printed"},
        created_at=datetime(2026, 11, day, 12, 0, tzinfo=UTC),
    )


def _fixture_ledger(workspace_id: uuid.UUID) -> list[ProviderRun]:
    """Ledger rows matching the fixture exports exactly, plus rows the report must ignore."""
    last_october = _run(workspace_id, 1, "openai", "gpt-4o-mini", 9.0)
    last_october.created_at = datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
    return [
        _run(workspace_id, 3, "openai", "gpt-4o-mini", 2.5),
        _run(workspace_id, 3, "openai", "gpt-4o-mini", 2.5),
        _run(workspace_id, 4, "openai", "text-embedding-3-small", 0.4, token_out=0),
        _run(workspace_id, 3, "gemini", "gemini-3.5-flash-lite", 0.4),
        _run(workspace_id, 5, "deepseek", "deepseek-flash", 0.054),
        _run(workspace_id, 3, "tavily", "search_basic", 1.0, token_in=0, token_out=0, units=125),
        # Ignored: the fake provider, and a row outside the period.
        _run(workspace_id, 3, "fake", "fake-chat-v1", 0.0),
        last_october,
    ]


def _insert(client: TestClient, rows: list[ProviderRun]) -> None:
    factory: async_sessionmaker[AsyncSession] = client.app.state.session_factory

    async def _go() -> None:
        async with factory() as session:
            session.add_all(rows)
            await session.commit()

    anyio.run(_go)


def _reconcile(client: TestClient, files: list[Path], out_dir: Path) -> tuple[rc.Report, str]:
    buffer = io.StringIO()
    factory = client.app.state.session_factory

    async def _go() -> rc.Report:
        return await rc.run(files, PERIOD, factory, out_dir=out_dir, out=buffer)

    return anyio.run(_go), buffer.getvalue()


def _row(report: rc.Report, provider: str, model: str) -> rc.ReportRow:
    return next(r for r in report.rows if r.provider == provider and r.model == model)


def test_fixture_exports_match_fixture_ledger_with_zero_drift(
    client: TestClient, tmp_path: Path
) -> None:
    _insert(client, _fixture_ledger(_workspace(client)))
    report, printed = _reconcile(client, EXPORTS, tmp_path)

    assert {(r.provider, r.model) for r in report.rows} == {
        ("openai", "gpt-4o-mini"),
        ("openai", "text-embedding-3-small"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("deepseek", "deepseek-flash"),
        ("tavily", "search_basic"),
    }
    for row in report.rows:
        assert row.diff_usd == 0, row
        assert row.diff_pct == 0, row
        assert "drift" not in row.flags
    assert _row(report, "openai", "gpt-4o-mini").billed_usd == Decimal("5.00")
    assert _row(report, "tavily", "search_basic").billed_usd == Decimal("1.000")
    gemini = _row(report, "gemini", "gemini-3.5-flash-lite")
    assert (gemini.billed_tokens_in, gemini.billed_tokens_out) == (2_000_000, 500_000)
    # Gemini has no entry in the price file: flagged, but not as drift.
    assert gemini.flags == ["unpriced"]

    assert "drift rows (>10% and >$0.50): 0" in printed
    assert "billed models missing from the price file: 1 — gemini/gemini-3.5-flash-lite" in printed
    assert "google_cloud_billing_csv, 2 rows (1 skipped)" in printed  # Cloud Storage row
    assert "+0.0000" in printed

    saved = json.loads((tmp_path / f"{PERIOD}.json").read_text())
    assert saved["period"] == PERIOD
    assert len(saved["rows"]) == 5
    assert all(r["diff_usd"] == 0 for r in saved["rows"])
    assert saved["providers_reconciled"] == ["deepseek", "gemini", "openai", "tavily"]


def test_a_row_changed_by_twenty_percent_is_flagged(client: TestClient, tmp_path: Path) -> None:
    _insert(client, _fixture_ledger(_workspace(client)))
    changed = tmp_path / "openai_changed.fixture.csv"
    text = (FIXTURES / "openai_costs.fixture.csv").read_text()
    # gpt-4o-mini on 2026-11-03: billed 5.00 -> 6.00 (+20%), ledger stays 5.00.
    changed.write_text(text.replace('output",3.80', 'output",4.80'))
    files = [changed, *EXPORTS[1:]]

    report, printed = _reconcile(client, files, tmp_path)

    row = _row(report, "openai", "gpt-4o-mini")
    assert row.diff_usd == Decimal("-1.00")
    assert row.flags == ["drift"]
    assert [r for r in report.rows if "drift" in r.flags] == [row]
    assert "drift rows (>10% and >$0.50): 1 — 2026-11-03 openai/gpt-4o-mini" in printed


def test_large_percent_but_small_dollar_drift_is_not_flagged(
    client: TestClient, tmp_path: Path
) -> None:
    workspace = _workspace(client)
    _insert(client, [_run(workspace, 4, "openai", "text-embedding-3-small", 0.2)])
    report, _ = _reconcile(client, [FIXTURES / "openai_costs.fixture.csv"], tmp_path)
    row = _row(report, "openai", "text-embedding-3-small")
    assert row.diff_pct == Decimal("-50")
    assert "drift" not in row.flags  # 50% off, but only $0.20


def test_billed_cost_with_no_ledger_rows_is_flagged(client: TestClient, tmp_path: Path) -> None:
    _workspace(client)
    report, _ = _reconcile(client, [FIXTURES / "openai_costs.fixture.csv"], tmp_path)
    row = _row(report, "openai", "gpt-4o-mini")
    assert row.ledger_usd == 0
    assert row.diff_pct == Decimal("-100")
    assert row.flags == ["drift"]


def test_providers_without_an_export_are_listed_as_not_reconciled(
    client: TestClient, tmp_path: Path
) -> None:
    _insert(client, _fixture_ledger(_workspace(client)))
    report, printed = _reconcile(client, [FIXTURES / "tavily_usage.fixture.csv"], tmp_path)
    assert report.providers_reconciled == ["tavily"]
    assert set(report.providers_not_reconciled) == {"openai", "gemini", "deepseek"}
    assert "not reconciled: gemini (no billing export given)" in printed
    assert {r.provider for r in report.rows} == {"tavily"}


def test_unrecognised_export_fails_listing_expected_columns() -> None:
    with pytest.raises(rc.ReconcileError) as caught:
        rc.read_export(FIXTURES / "unrecognised.fixture.csv")
    message = str(caught.value)
    assert message.startswith("unrecognised.fixture.csv: billing export not recognised.")
    for layout in rc.LAYOUTS:
        assert layout.name in message
    assert "line_item (line_item | line_item_name)" in message
    assert "sku (sku_description | sku | sku_name)" in message
    assert "credits (credits | api_credits | credits_used | total_credits)" in message
    assert "Found columns: when, what, how_much" in message
    assert "something" not in message  # data rows are never echoed


def test_unrecognised_export_exits_non_zero_from_the_cli(
    settings: object, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code = rc.main(
        ["--period", PERIOD, "--out", str(tmp_path), str(FIXTURES / "unrecognised.fixture.csv")]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "billing export not recognised" in err
    assert "openai_costs_csv [openai]" in err


def test_non_usd_export_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "deepseek_cny.fixture.csv"
    path.write_text((FIXTURES / "deepseek_usage.fixture.csv").read_text().replace(",USD", ",CNY"))
    with pytest.raises(rc.ReconcileError, match="line 3: currency CNY is not USD"):
        rc.read_export(path)


def test_bad_period_is_refused() -> None:
    with pytest.raises(rc.ReconcileError, match="YYYY-MM"):
        rc.period_bounds("2026-13")


@pytest.mark.parametrize(
    ("sku", "model"),
    [
        ("Gemini 3.5 Flash Lite input token count", "gemini-3.5-flash-lite"),
        ("Generate content output token count Gemini 2.5 Flash-Lite", "gemini-2.5-flash-lite"),
        ("Gemini Embedding 001 input tokens", "gemini-embedding-001"),
        ("Gemini 2.5 Pro long context output", "gemini-2.5-pro"),
    ],
)
def test_gemini_model_from_sku(sku: str, model: str) -> None:
    assert rc.gemini_model_from_sku(sku) == model


def test_model_ids_drop_snapshot_dates() -> None:
    assert rc.norm_model("gpt-4o-mini-2024-07-18") == "gpt-4o-mini"
    assert rc.norm_model("models/Gemini-3.5-Flash-Lite") == "gemini-3.5-flash-lite"
    assert rc.norm_model("text-embedding-3-small") == "text-embedding-3-small"


def test_output_never_contains_keys_or_connection_secrets(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in zip(
        ("OPENAI_API_KEY", "GEMINI_API_KEY", "TAVILY_API_KEY"), SECRETS, strict=True
    ):
        monkeypatch.setenv(name, value)
    _insert(client, _fixture_ledger(_workspace(client)))
    _, printed = _reconcile(client, EXPORTS, tmp_path)
    written = (tmp_path / f"{PERIOD}.json").read_text()
    for secret in SECRETS:
        assert secret not in printed
        assert secret not in written
    assert "metadata is never printed" not in printed + written

    # A database that cannot be reached: the error names the failure, never the URL.
    monkeypatch.setenv("DATABASE_URL", "postgresql://ops:hunter2-SECRET@127.0.0.1:1/ledger")
    clear_settings_cache()
    code = rc.main(["--period", PERIOD, "--out", str(tmp_path), *map(str, EXPORTS)])
    captured = capsys.readouterr()
    assert code == 1
    assert "hunter2-SECRET" not in captured.out + captured.err
    for secret in SECRETS:
        assert secret not in captured.out + captured.err
    assert captured.err.startswith("reconcile-costs: failed (")
