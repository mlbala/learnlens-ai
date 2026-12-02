"""Session 15 — `make cost-smoke` guard and report logic. No network, no paid calls."""

from __future__ import annotations

import io
import os
import shutil
import socket
import subprocess
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from app.core.observability.cost import PRICE_TABLE
from app.ops import cost_smoke as cs

REPO_ROOT = Path(__file__).resolve().parents[3]
KEYS = {
    "OPENAI_API_KEY": "sk-live-smoke-SECRET-1",
    "GEMINI_API_KEY": "AIzaSmokeSECRET2",
    "TAVILY_API_KEY": "tvly-smoke-SECRET-3",
    "DATABASE_URL": "postgresql://smoke:hunter2-SECRET@db.example/ledger",
}


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    attempts: list[object] = []

    def refuse(*args: object, **kwargs: object) -> None:
        attempts.append(args)
        raise AssertionError("cost-smoke opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return attempts


def test_refuses_without_allow_paid_smoke_and_makes_no_network_call(
    no_network: list[object],
) -> None:
    out = io.StringIO()
    code = cs.main([], env={**KEYS, "NEON_BRANCH": "dev"}, out=out)
    assert code == cs.EXIT_REFUSED
    assert no_network == []
    printed = out.getvalue()
    assert printed.startswith("cost-smoke: blocked (set ALLOW_PAID_SMOKE=1")
    for secret in KEYS.values():
        assert secret not in printed


@pytest.mark.parametrize("value", ["", "0", "true", "yes"])
def test_only_the_exact_value_1_unlocks(value: str, no_network: list[object]) -> None:
    code = cs.main([], env={"ALLOW_PAID_SMOKE": value}, out=io.StringIO())
    assert code == cs.EXIT_REFUSED
    assert no_network == []


@pytest.mark.parametrize("branch", ["production", "main", "Prod", ""])
def test_refuses_a_production_or_unnamed_neon_branch(
    branch: str, no_network: list[object]
) -> None:
    out = io.StringIO()
    code = cs.main([], env={**KEYS, "ALLOW_PAID_SMOKE": "1", "NEON_BRANCH": branch}, out=out)
    assert code == cs.EXIT_REFUSED
    assert no_network == []
    assert "dev branch" in out.getvalue()
    for secret in KEYS.values():
        assert secret not in out.getvalue()


def test_make_cost_smoke_refuses_without_the_flag() -> None:
    make = shutil.which("make")
    if make is None:
        pytest.skip("make is not installed")
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_PAID_SMOKE"}
    result = subprocess.run(
        [make, "-s", "-C", str(REPO_ROOT), "cost-smoke"],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert "cost-smoke: blocked" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?t=3", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://example.com/video", None),
    ],
)
def test_youtube_id(value: str, expected: str | None) -> None:
    assert cs.youtube_id(value) == expected


def test_shortest_video_skips_the_fixture_and_unknown_durations() -> None:
    items = [
        {"youtube_video_id": "aaaaaaaaaaa", "duration_seconds": 600},
        {"youtube_video_id": "bbbbbbbbbbb", "duration_seconds": 95},
        {"youtube_video_id": cs.FIXTURE_YOUTUBE_ID, "duration_seconds": 5},
        {"youtube_video_id": "ccccccccccc", "duration_seconds": None},
    ]
    assert cs.shortest_video(items) == "bbbbbbbbbbb"
    assert cs.shortest_video([]) is None


T0 = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def _row(operation: str, *, at: int, provider: str = "gemini", cost: str | None = None,
         tin: int = 1000, tout: int = 100, request_id: str = "req-1") -> cs.LedgerRow:
    return cs.LedgerRow(
        created_at=T0 + timedelta(seconds=at), request_id=request_id, trace_id="trace-1",
        operation=operation, provider=provider, model="gemini-3.5-flash-lite",
        status="succeeded", token_in=tin, token_out=tout, token_cached=0, token_thinking=0,
        unit_count=0, cost_usd=None if cost is None else Decimal(cost),
        price_status="unpriced" if cost is None else "priced",
    )


STARTS = [(step.name, T0 + timedelta(seconds=10 * i)) for i, step in enumerate(cs.STEPS)]


def _full_run() -> list[cs.LedgerRow]:
    return [
        _row("summary:video:short", at=1),
        _row("lesson_chat.embed_index", at=11),
        _row("web.search_plan", at=21),
        _row("web.lesson_ask", at=22),
        _row("web.search_tavily", at=31, provider="tavily", cost="0.008"),
        _row("web.lesson_ask", at=32),
        _row("web.lesson_build", at=41),
    ]


def test_every_expected_operation_present_passes() -> None:
    by_step = cs.assign_steps(_full_run(), STARTS)
    assert [r.operation for r in by_step["gemini_ask"]] == ["web.search_tavily", "web.lesson_ask"]
    assert cs.missing_operations(by_step) == []


def test_a_missing_operation_fails() -> None:
    rows = [r for r in _full_run() if r.operation != "web.search_tavily"]
    assert cs.missing_operations(cs.assign_steps(rows, STARTS)) == [
        "gemini_ask: web.search_tavily"
    ]


def test_fake_provider_rows_do_not_count() -> None:
    rows = [r for r in _full_run() if not r.operation.startswith("summary")]
    rows.append(_row("summary:video:short", at=1, provider="fake", cost="0"))
    assert cs.missing_operations(cs.assign_steps(rows, STARTS)) == ["summary: summary:"]


def test_unpriced_rows_are_bounded_at_the_priciest_rates() -> None:
    rows = [
        _row("web.lesson_ask", at=1, tin=1_000_000, tout=100_000),
        _row("web.search_tavily", at=2, provider="tavily", cost="0.008"),
    ]
    costs = cs.cost_totals(rows, PRICE_TABLE)
    max_in = max(m.input_per_mtok for m in PRICE_TABLE.token_models)
    max_out = max(m.output_per_mtok for m in PRICE_TABLE.token_models)
    assert costs.priced_usd == Decimal("0.008")
    assert costs.unpriced_rows == 1
    assert costs.bound_usd == Decimal("0.008") + max_in + max_out / 10


def test_row_table_prints_ids_counts_and_cost_only() -> None:
    table = cs.render_rows(cs.assign_steps(_full_run(), STARTS))
    lines = table.splitlines()
    assert lines[0].split() == [
        "step", "request_id", "trace_id", "operation", "provider", "model", "status", "in",
        "out", "cached", "think", "units", "cost_usd", "price",
    ]
    assert len(lines) == 1 + len(_full_run())
    assert "0.008000" in table
    assert "unpriced" in table
    for secret in KEYS.values():
        assert secret not in table


def test_fixture_transcript_is_two_chunks_with_a_fresh_marker() -> None:
    from app.services.lesson_history import split_transcript

    first, second = cs.fixture_transcript("aaa111"), cs.fixture_transcript("bbb222")
    assert len(split_transcript(first)) == 2
    assert first != second
