"""Session 15 — `make check-prices`: stale price entries and models with no price fail."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from app.core.observability.cost import PRICE_FILE, PriceTable
from app.ops import check_prices as cp

TODAY = date(2026, 12, 2)


def _price_file(tmp_path: Path, *, verified: date, models: tuple[str, ...]) -> Path:
    entries = [
        {"provider": "fake", "model": "fake-chat-v1", "input_per_mtok": 0.0,
         "output_per_mtok": 0.0, "source_url": None, "verified_on": None},
        *(
            {"provider": "openai", "model": model, "input_per_mtok": 0.15,
             "output_per_mtok": 0.60, "source_url": "https://example.com/pricing",
             "verified_on": verified.isoformat()}
            for model in models
        ),
    ]
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({
        "version": "test",
        "currency": "USD",
        "token_models": entries,
        "per_request": [
            {"provider": "tavily", "operation": "search_basic", "usd_per_request": 0.008,
             "source_url": "https://example.com/tavily", "verified_on": verified.isoformat()}
        ],
    }))
    return path


def _env_example(tmp_path: Path, allowlist: str) -> Path:
    path = tmp_path / ".env.example"
    path.write_text(
        "# comment\n"
        "AI_CHAT_MODEL=fake-chat-v1\n"
        f"AI_CHAT_MODEL_ALLOWLIST={allowlist}  # trailing comment\n"
        "OPENAI_API_KEY=\n"
    )
    return path


def _web_models(tmp_path: Path, *models: str) -> Path:
    path = tmp_path / "gemini-models.ts"
    quoted = ", ".join(f'"{m}"' for m in models)
    path.write_text(
        f"export const FALLBACK_LESSON_MODELS = [{quoted}] as const;\n"
        'export const LITE_LATEST_ALIAS = "gpt-4o-mini";\n'
    )
    return path


def _main(tmp_path: Path, prices: Path, *, allowlist: str = "fake-chat-v1,gpt-4o-mini",
          web: tuple[str, ...] = ("gpt-4o-mini",)) -> int:
    return cp.main([
        "--prices", str(prices),
        "--env-example", str(_env_example(tmp_path, allowlist)),
        "--web-models", str(_web_models(tmp_path, *web)),
        "--today", TODAY.isoformat(),
        "--no-env",
    ])


def test_current_prices_and_covered_models_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prices = _price_file(tmp_path, verified=TODAY - timedelta(days=90), models=("gpt-4o-mini",))
    assert _main(tmp_path, prices) == 0
    assert capsys.readouterr().out.startswith("check-prices: ok")


def test_a_91_day_old_entry_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    prices = _price_file(tmp_path, verified=TODAY - timedelta(days=91), models=("gpt-4o-mini",))
    assert _main(tmp_path, prices) == 1
    out = capsys.readouterr().out
    assert "stale: openai/gpt-4o-mini verified_on 2026-09-02 is 91 days old (max 90)" in out
    assert "stale: tavily/search_basic" in out
    assert "fake-chat-v1" not in out  # the fake entry has no date and never goes stale


def test_a_missing_allowlisted_model_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prices = _price_file(tmp_path, verified=TODAY, models=("gpt-4o-mini",))
    assert _main(tmp_path, prices, allowlist="fake-chat-v1,gpt-4o-mini,gpt-9-new") == 1
    out = capsys.readouterr().out
    assert "missing: gpt-9-new has no price entry (named in .env.example " \
           "AI_CHAT_MODEL_ALLOWLIST)" in out


def test_a_missing_web_lesson_chain_model_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prices = _price_file(tmp_path, verified=TODAY, models=("gpt-4o-mini",))
    assert _main(tmp_path, prices, web=("gemini-9-flash-lite", "gpt-4o-mini")) == 1
    assert "missing: gemini-9-flash-lite has no price entry (named in web lesson chain)" in (
        capsys.readouterr().out
    )


def test_the_running_environment_allowlist_is_checked(
    settings: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.core.settings import clear_settings_cache

    monkeypatch.setenv("AI_EMBED_MODEL_ALLOWLIST", "fake-embed-v1,embed-from-env")
    clear_settings_cache()
    prices = _price_file(tmp_path, verified=TODAY, models=("gpt-4o-mini", "fake-embed-v1"))
    code = cp.main([
        "--prices", str(prices),
        "--env-example", str(_env_example(tmp_path, "gpt-4o-mini")),
        "--web-models", str(_web_models(tmp_path, "gpt-4o-mini")),
        "--today", TODAY.isoformat(),
    ])
    assert code == 1
    assert "missing: embed-from-env has no price entry (named in env " \
           "AI_EMBED_MODEL_ALLOWLIST)" in capsys.readouterr().out


def test_the_real_web_lesson_chain_is_read() -> None:
    models = {m.model for m in cp.web_lesson_models(cp.WEB_LESSON_MODELS)}
    assert "gemini-flash-lite-latest" in models
    assert any(m.startswith("gemini-") and m.endswith("-flash-lite") for m in models)


def test_the_real_price_file_still_parses() -> None:
    table = PriceTable.model_validate_json(PRICE_FILE.read_bytes())
    assert table.token_models
