"""`make check-prices`: fail when the price file is stale or misses a model the app can use.

Checks `model_prices.json`:
- every real entry's `verified_on` is at most `MAX_AGE_DAYS` (90) days old;
- every model the app can call has a token price: the chat and embed model allowlists and
  defaults (from the environment and from `.env.example`) and the web lesson model chain
  in `apps/web/lib/lesson/gemini-models.ts`.

Exits 1 with one line per problem, 0 when the file is current. CI runs it as a warning.
To fix: edit `model_prices.json` from the vendor's pricing page, bump `version`, rerun.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from app.core.observability.cost import PRICE_FILE, PriceTable

MAX_AGE_DAYS = 90
REPO_ROOT = Path(__file__).resolve().parents[4]
ENV_EXAMPLE = REPO_ROOT / ".env.example"
WEB_LESSON_MODELS = REPO_ROOT / "apps" / "web" / "lib" / "lesson" / "gemini-models.ts"
_ENV_KEYS = (
    "AI_CHAT_MODEL",
    "AI_EMBED_MODEL",
    "AI_CHAT_MODEL_ALLOWLIST",
    "AI_EMBED_MODEL_ALLOWLIST",
)


@dataclass(frozen=True, slots=True)
class RequiredModel:
    model: str
    source: str


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def env_example_models(path: Path) -> list[RequiredModel]:
    """Models named by the chat/embed model and allowlist keys in an env file."""
    if not path.is_file():
        return []
    found: list[RequiredModel] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().partition("=")
        if key in _ENV_KEYS:
            value = value.split("#", 1)[0].strip().strip('"').strip("'")
            found.extend(RequiredModel(m, f"{path.name} {key}") for m in _split(value))
    return found


def settings_models() -> list[RequiredModel]:
    """Models named by the running environment (`.env` plus process env)."""
    from app.core.settings import get_settings

    settings = get_settings()
    values = {
        "AI_CHAT_MODEL": settings.ai_chat_model,
        "AI_EMBED_MODEL": settings.ai_embed_model,
        "AI_CHAT_MODEL_ALLOWLIST": settings.ai_chat_model_allowlist,
        "AI_EMBED_MODEL_ALLOWLIST": settings.ai_embed_model_allowlist,
    }
    return [
        RequiredModel(model, f"env {key}")
        for key, value in values.items()
        for model in _split(value)
    ]


def web_lesson_models(path: Path) -> list[RequiredModel]:
    """`FALLBACK_LESSON_MODELS` and `LITE_LATEST_ALIAS` from the web lesson chain."""
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    found: list[RequiredModel] = []
    chain = re.search(r"FALLBACK_LESSON_MODELS\s*=\s*\[([^\]]*)\]", text)
    if chain:
        found.extend(
            RequiredModel(m, "web lesson chain") for m in re.findall(r'"([^"]+)"', chain.group(1))
        )
    alias = re.search(r'LITE_LATEST_ALIAS\s*=\s*"([^"]+)"', text)
    if alias:
        found.append(RequiredModel(alias.group(1), "web lesson chain alias"))
    return found


def check(
    table: PriceTable, required: Iterable[RequiredModel], *, today: date
) -> list[str]:
    problems: list[str] = []
    entries = [*table.token_models, *table.per_request]
    for entry in entries:
        name = getattr(entry, "model", None) or getattr(entry, "operation", "?")
        if entry.verified_on is None:
            continue  # the fake provider; real entries are validated to have a date
        age = (today - entry.verified_on).days
        if age > MAX_AGE_DAYS:
            problems.append(
                f"stale: {entry.provider}/{name} verified_on {entry.verified_on} "
                f"is {age} days old (max {MAX_AGE_DAYS})"
            )
    priced = {entry.model for entry in table.token_models}
    missing: dict[str, list[str]] = {}
    for item in required:
        if item.model not in priced:
            missing.setdefault(item.model, [])
            if item.source not in missing[item.model]:
                missing[item.model].append(item.source)
    for model, sources in sorted(missing.items()):
        problems.append(f"missing: {model} has no price entry (named in {', '.join(sources)})")
    return problems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="check-prices", description=__doc__.splitlines()[0])
    parser.add_argument("--prices", type=Path, default=PRICE_FILE)
    parser.add_argument("--env-example", type=Path, default=ENV_EXAMPLE)
    parser.add_argument("--web-models", type=Path, default=WEB_LESSON_MODELS)
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    parser.add_argument(
        "--no-env", action="store_true", help="Ignore the running environment's model settings"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        table = PriceTable.model_validate_json(args.prices.read_bytes())
    except Exception as exc:  # noqa: BLE001
        print(f"check-prices: cannot read {args.prices.name} ({type(exc).__name__})")
        return 1
    required = [*env_example_models(args.env_example), *web_lesson_models(args.web_models)]
    if not args.no_env:
        required.extend(settings_models())
    today = args.today or datetime.now(UTC).date()
    problems = check(table, required, today=today)
    if problems:
        print(f"check-prices: {len(problems)} problem(s) in {args.prices.name} "
              f"(version {table.version})")
        for line in problems:
            print(f"  {line}")
        return 1
    print(f"check-prices: ok ({args.prices.name} version {table.version}, "
          f"{len({r.model for r in required})} models checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
