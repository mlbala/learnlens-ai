"""`make cost-smoke`: one small real call per paid path, then check each wrote ledger rows.

Spends real money, so it refuses (exit 2, before any import that can open a socket) unless
`ALLOW_PAID_SMOKE=1`. It also refuses a production Neon branch: `NEON_BRANCH` must name a
dev branch, and `DATABASE_URL` must point at it, for this script and for the API and web
servers it drives.

Needs the API (`make dev`, default http://127.0.0.1:8000) and the web dev server (default
http://127.0.0.1:3000) running with real keys against that branch. It signs in to the dev
workspace (`COST_SMOKE_EMAIL`/`COST_SMOKE_PASSWORD`, else the web's `WEB_WORKSPACE_*`
defaults) and runs, in order:

1. `summary`      — a rights-attested two-paragraph fixture transcript, ingested and summarized
2. `embed_index`  — lesson-chat retrieval over the same two-chunk fixture (embeds both chunks)
3. `lesson_chat`  — one lesson-chat question with web search on (web route)
4. `gemini_ask`   — one `gemini-ask` with web search on (web route; always calls Tavily)
5. `lesson_build` — one web lesson build of `VIDEO_URL`, else the shortest video already in
                    the workspace. With neither, it stops before any paid call and asks for one.

After each step it reads the workspace's new ledger rows and prints the running cost. Gemini
has no entry in the price file, so its rows are `unpriced`; the cap is checked against an
upper bound that prices unpriced tokens at the price file's most expensive token rates. When
that bound passes `COST_SMOKE_CAP_USD` (default 0.50) it stops (exit 3).

At the end it prints every new ledger row by `request_id` (operation, model, tokens, cost) and
fails (exit 1) if an expected operation has no row from a real provider. It prints ids, counts,
model names, and money only: never prompt, answer, or transcript text, and never keys.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TextIO

GUARD_ENV = "ALLOW_PAID_SMOKE"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_OVER_CAP = 3
EXIT_NEED_VIDEO = 4
DEFAULT_CAP_USD = Decimal("0.50")
PRODUCTION_BRANCHES = frozenset({"production", "prod", "main", "master"})
FIXTURE_YOUTUBE_ID = "LLcostSmk01"
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_URL = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
_MTOK = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class Step:
    name: str
    expected: tuple[str, ...]
    """Operations that must have a row. A value ending in ':' matches by prefix."""


STEPS: tuple[Step, ...] = (
    Step("summary", ("summary:",)),
    Step("embed_index", ("lesson_chat.embed_index",)),
    Step("lesson_chat", ("web.search_plan", "web.lesson_ask")),
    Step("gemini_ask", ("web.search_tavily", "web.lesson_ask")),
    Step("lesson_build", ("web.lesson_build",)),
)


def refusal(env: Mapping[str, str]) -> str | None:
    if env.get(GUARD_ENV, "") != "1":
        return f"cost-smoke: blocked (set {GUARD_ENV}=1 explicitly; makes paid provider calls)"
    return None


def branch_problem(env: Mapping[str, str]) -> str | None:
    branch = env.get("NEON_BRANCH", "").strip()
    if not branch:
        return (
            "cost-smoke: NEON_BRANCH is not set. Point DATABASE_URL (here and on the API and "
            "web servers) at a Neon dev branch and set NEON_BRANCH to its name."
        )
    if branch.lower() in PRODUCTION_BRANCHES:
        return (
            f"cost-smoke: NEON_BRANCH={branch} is a production branch. Run against a Neon dev "
            "branch: set DATABASE_URL and NEON_BRANCH to the dev branch for this script and "
            "both servers."
        )
    return None


def youtube_id(value: str) -> str | None:
    text = value.strip()
    if _YOUTUBE_ID.match(text):
        return text
    match = _YOUTUBE_URL.search(text)
    return match.group(1) if match else None


def shortest_video(items: Sequence[Mapping[str, Any]]) -> str | None:
    """The workspace's shortest imported YouTube video with a known duration."""
    candidates = [
        (int(item["duration_seconds"]), str(item["youtube_video_id"]))
        for item in items
        if item.get("duration_seconds")
        and _YOUTUBE_ID.match(str(item.get("youtube_video_id") or ""))
        and item.get("youtube_video_id") != FIXTURE_YOUTUBE_ID
        and not str(item.get("youtube_video_id")).startswith("vid")
    ]
    return min(candidates)[1] if candidates else None


# ---------------------------------------------------------------- ledger rows


@dataclass(frozen=True, slots=True)
class LedgerRow:
    created_at: datetime
    request_id: str | None
    trace_id: str | None
    operation: str
    provider: str
    model: str
    status: str
    token_in: int
    token_out: int
    token_cached: int
    token_thinking: int
    unit_count: int
    cost_usd: Decimal | None
    price_status: str | None


@dataclass(slots=True)
class Costs:
    priced_usd: Decimal = Decimal(0)
    bound_usd: Decimal = Decimal(0)
    unpriced_rows: int = 0


def cost_totals(rows: Sequence[LedgerRow], table: Any) -> Costs:
    """Priced cost, and an upper bound that prices unpriced tokens at the priciest rates."""
    max_in = max((m.input_per_mtok for m in table.token_models), default=Decimal(0))
    max_out = max((m.output_per_mtok for m in table.token_models), default=Decimal(0))
    costs = Costs()
    for row in rows:
        if row.cost_usd is None or row.price_status == "unpriced":
            costs.unpriced_rows += 1
            costs.bound_usd += (
                Decimal(row.token_in) * max_in
                + Decimal(row.token_out + row.token_thinking) * max_out
            ) / _MTOK
        else:
            costs.priced_usd += row.cost_usd
            costs.bound_usd += row.cost_usd
    return costs


def assign_steps(
    rows: Sequence[LedgerRow], starts: Sequence[tuple[str, datetime]]
) -> dict[str, list[LedgerRow]]:
    """Each row belongs to the last step that started at or before it was written."""
    out: dict[str, list[LedgerRow]] = {name: [] for name, _ in starts}
    for row in rows:
        owner = None
        for name, started in starts:
            if row.created_at >= started:
                owner = name
        if owner is not None:
            out[owner].append(row)
    return out


def _matches(operation: str, expected: str) -> bool:
    return operation.startswith(expected) if expected.endswith(":") else operation == expected


def missing_operations(
    by_step: Mapping[str, Sequence[LedgerRow]], steps: Sequence[Step] = STEPS
) -> list[str]:
    """`step: operation` for each expected operation with no row from a real provider."""
    missing: list[str] = []
    for step in steps:
        rows = [r for r in by_step.get(step.name, []) if r.provider != "fake"]
        for expected in step.expected:
            if not any(_matches(r.operation, expected) for r in rows):
                missing.append(f"{step.name}: {expected}")
    return missing


def _short(value: str | None, size: int = 16) -> str:
    if not value:
        return "-"
    return value if len(value) <= size else value[: size - 1] + "…"


def render_rows(by_step: Mapping[str, Sequence[LedgerRow]]) -> str:
    header = ("step", "request_id", "trace_id", "operation", "provider", "model", "status",
              "in", "out", "cached", "think", "units", "cost_usd", "price")
    body: list[tuple[str, ...]] = []
    for step, rows in by_step.items():
        for r in sorted(rows, key=lambda x: (x.request_id or "", x.created_at)):
            body.append((
                step, _short(r.request_id, 24), _short(r.trace_id), r.operation, r.provider,
                r.model, r.status, str(r.token_in), str(r.token_out), str(r.token_cached),
                str(r.token_thinking), str(r.unit_count),
                "-" if r.cost_usd is None else f"{r.cost_usd:.6f}", r.price_status or "-",
            ))
    widths = [max(len(c) for c in col) for col in zip(header, *body, strict=False)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True))]
    lines += ["  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)) for row in body]
    return "\n".join(lines)


async def fetch_rows(session: Any, workspace_id: Any, since: datetime) -> list[LedgerRow]:
    from sqlalchemy import select

    from app.db.models import ProviderRun

    bound: datetime = since
    if session.get_bind().dialect.name != "postgresql":
        bound = since.replace(tzinfo=None)
    result = await session.execute(
        select(ProviderRun)
        .where(ProviderRun.workspace_id == workspace_id, ProviderRun.created_at >= bound)
        .order_by(ProviderRun.created_at.asc())
    )
    rows: list[LedgerRow] = []
    for run in result.scalars().all():
        created = run.created_at if run.created_at.tzinfo else run.created_at.replace(tzinfo=UTC)
        rows.append(LedgerRow(
            created_at=created,
            request_id=run.request_id,
            trace_id=run.trace_id,
            operation=run.operation,
            provider=run.provider,
            model=run.model,
            status=run.status,
            token_in=int(run.token_in or 0),
            token_out=int(run.token_out or 0),
            token_cached=int(run.token_cached or 0),
            token_thinking=int(run.token_thinking or 0),
            unit_count=int(run.unit_count or 0),
            cost_usd=None if run.cost_estimate_usd is None else Decimal(str(run.cost_estimate_usd)),
            price_status=run.price_status,
        ))
    return rows


# ---------------------------------------------------------------- the live run


def fixture_transcript(marker: str) -> str:
    """Two short paragraphs, so the lesson splits into two chunks. A fresh marker per run
    keeps the summary cache and the vector index from reusing an earlier run's work."""
    return (
        "Photosynthesis lets plants turn light into chemical energy. Chlorophyll in the "
        "chloroplasts absorbs mostly red and blue light, and the light reactions split water "
        f"and release oxygen. Smoke run marker {marker}.\n\n"
        "The Calvin cycle then uses the ATP and NADPH made by the light reactions to fix "
        "carbon dioxide into sugars. The enzyme RuBisCO catalyses the first step of carbon "
        "fixation, and it is slow, so plants make a great deal of it."
    )


CHAT_QUESTION = (
    "How does the Calvin cycle use the products of the light reactions, and what recent "
    "research is trying to make RuBisCO faster?"
)
ASK_QUESTION = "What does RuBisCO do in the Calvin cycle?"


@dataclass(slots=True)
class Outcome:
    step: str
    statuses: list[str] = field(default_factory=list)


def _error_code(response: Any) -> str:
    """An error code from a JSON error body, never its message text."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code) else ""


def _status(response: Any) -> str:
    code = _error_code(response) if response.status_code >= 400 else ""
    return f"{response.status_code}{' ' + code if code else ''}"


class Smoke:
    def __init__(self, env: Mapping[str, str], out: TextIO) -> None:
        import httpx

        self.env = env
        self.out = out
        self.api_url = env.get("COST_SMOKE_API_URL", "http://127.0.0.1:8000").rstrip("/")
        self.web_url = env.get("COST_SMOKE_WEB_URL", "http://127.0.0.1:3000").rstrip("/")
        self.api = httpx.AsyncClient(base_url=self.api_url, timeout=240.0)
        self.web = httpx.AsyncClient(base_url=self.web_url, timeout=240.0)
        self.marker = secrets.token_hex(6)
        self.transcript = fixture_transcript(self.marker)
        self.workspace_id: str | None = None
        self.video_id: str | None = None

    async def close(self) -> None:
        await self.api.aclose()
        await self.web.aclose()

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)

    def _csrf(self) -> dict[str, str]:
        token = self.api.cookies.get("ll_csrf")
        return {"X-CSRF-Token": token} if token else {}

    def _web_headers(self) -> dict[str, str]:
        jar = "; ".join(f"{c.name}={c.value}" for c in self.api.cookies.jar)
        return {"cookie": jar, "origin": self.web_url, "content-type": "application/json"}

    async def preflight(self) -> str | None:
        try:
            live = await self.api.get("/health/live")
            web = await self.web.get("/api/backend-health")
        except Exception as exc:  # noqa: BLE001
            return f"cost-smoke: API or web server not reachable ({type(exc).__name__}). " \
                   "Start `make dev` and the web dev server first."
        if live.status_code != 200 or web.status_code >= 500:
            return (
                f"cost-smoke: servers not healthy (api {live.status_code}, "
                f"web {web.status_code})"
            )
        return None

    async def sign_in(self) -> str | None:
        email = self.env.get("COST_SMOKE_EMAIL") or self.env.get("WEB_WORKSPACE_EMAIL") \
            or "learner@example.com"
        password = self.env.get("COST_SMOKE_PASSWORD") or self.env.get("WEB_WORKSPACE_PASSWORD") \
            or "learnlens-local-1"
        creds = {"email": email.strip(), "password": password.strip()}
        response = await self.api.post("/api/v1/auth/login", json=creds)
        if response.status_code == 401:
            response = await self.api.post("/api/v1/auth/register", json=creds)
        if response.status_code not in (200, 201):
            return f"cost-smoke: sign-in failed ({_status(response)})"
        self.workspace_id = str(response.json()["workspace"]["id"])
        providers = await self.api.get("/api/v1/settings/providers")
        if providers.status_code == 200:
            body = providers.json()
            chat = body.get("chat", {}).get("provider")
            embed = body.get("embeddings", {}).get("provider")
            self.say(f"api providers: chat={chat} embed={embed}")
            if "fake" in (chat, embed):
                return "cost-smoke: the API server runs a fake provider; start it with real keys"
        return None

    async def pick_video(self) -> str | None:
        chosen = youtube_id(self.env.get("VIDEO_URL", "")) if self.env.get("VIDEO_URL") else None
        if self.env.get("VIDEO_URL") and chosen is None:
            return None
        if chosen:
            self.say(f"lesson build video: {chosen} (VIDEO_URL)")
            return chosen
        response = await self.api.get("/api/v1/videos")
        items = response.json().get("items", []) if response.status_code == 200 else []
        chosen = shortest_video(items)
        if chosen:
            self.say(f"lesson build video: {chosen} (shortest imported video)")
        return chosen

    async def step_summary(self) -> list[str]:
        saved = await self.api.post(
            "/api/v1/learning-history",
            headers=self._csrf(),
            json={
                "youtube_video_id": FIXTURE_YOUTUBE_ID,
                "title": "Cost smoke fixture (not a real lesson)",
                "transcript": self.transcript,
                "source_url": f"https://www.youtube.com/watch?v={FIXTURE_YOUTUBE_ID}",
            },
        )
        if saved.status_code != 200:
            return [f"save {_status(saved)}"]
        self.video_id = str(saved.json()["video"]["id"])
        ingest = await self.api.post(
            f"/api/v1/videos/{self.video_id}/transcripts",
            headers={**self._csrf(), "Idempotency-Key": f"cost-smoke-{self.marker}"},
            data={"rights_attested": "true", "paste_text": self.transcript},
        )
        summarize = await self.api.post(
            f"/api/v1/videos/{self.video_id}/summarize", headers=self._csrf()
        )
        return [f"save {_status(saved)}", f"ingest {_status(ingest)}",
                f"summarize {_status(summarize)}"]

    async def step_embed_index(self) -> list[str]:
        if not self.video_id:
            return ["skipped (no fixture video)"]
        base = f"/api/v1/lesson-chat/videos/{self.video_id}"
        prepare = await self.api.post(
            f"{base}/prepare", headers=self._csrf(), json={"external_search": False}
        )
        retrieve = await self.api.post(
            f"{base}/retrieve",
            headers=self._csrf(),
            json={"question": ASK_QUESTION, "external_search": False, "sources": []},
        )
        return [f"prepare {_status(prepare)}", f"retrieve {_status(retrieve)}"]

    async def step_lesson_chat(self) -> list[str]:
        if not self.video_id:
            return ["skipped (no fixture video)"]
        response = await self.web.post(
            "/api/lesson-chat",
            headers=self._web_headers(),
            json={
                "videoId": self.video_id,
                "question": CHAT_QUESTION,
                "transcript": self.transcript,
                "title": "Cost smoke fixture",
                "explanationMode": "standard",
                "externalSearch": True,
            },
        )
        return [f"lesson-chat {_status(response)}"]

    async def step_gemini_ask(self) -> list[str]:
        response = await self.web.post(
            "/api/gemini-ask",
            headers=self._web_headers(),
            json={
                "question": ASK_QUESTION,
                "transcript": self.transcript,
                "title": "Cost smoke fixture",
                "explanationMode": "simple",
                "externalSearch": True,
            },
        )
        return [f"gemini-ask {_status(response)}"]

    async def step_lesson_build(self, video: str) -> list[str]:
        response = await self.web.post(
            "/api/gemini-lesson", headers=self._web_headers(), json={"videoId": video}
        )
        return [f"gemini-lesson {_status(response)}"]


async def live_run(env: Mapping[str, str], out: TextIO) -> int:
    import uuid

    from app.core.observability.cost import PRICE_TABLE
    from app.core.settings import get_settings
    from app.db.session import create_engine, create_session_factory

    cap = Decimal(env.get("COST_SMOKE_CAP_USD", "") or DEFAULT_CAP_USD)
    settings = get_settings()
    if not settings.database_url:
        print("cost-smoke: DATABASE_URL is not set", file=out)
        return EXIT_FAILED
    smoke = Smoke(env, out)
    engine = create_engine(settings)
    factory = create_session_factory(engine)
    try:
        for check in (smoke.preflight, smoke.sign_in):
            problem = await check()
            if problem:
                print(problem, file=out)
                return EXIT_FAILED
        video = await smoke.pick_video()
        if video is None:
            print(
                "cost-smoke: no lesson video. Set VIDEO_URL to a short public YouTube video "
                "(or import one into the dev workspace) and rerun. No paid call was made.",
                file=out,
            )
            return EXIT_NEED_VIDEO
        assert smoke.workspace_id is not None
        workspace = uuid.UUID(smoke.workspace_id)
        started = datetime.now(UTC) - timedelta(seconds=1)
        smoke.say(f"workspace {workspace} · cap ${cap} · marker {smoke.marker}")

        runners = {
            "summary": smoke.step_summary,
            "embed_index": smoke.step_embed_index,
            "lesson_chat": smoke.step_lesson_chat,
            "gemini_ask": smoke.step_gemini_ask,
            "lesson_build": lambda: smoke.step_lesson_build(video),
        }
        starts: list[tuple[str, datetime]] = []
        rows: list[LedgerRow] = []
        over_cap = False
        for index, step in enumerate(STEPS, start=1):
            starts.append((step.name, datetime.now(UTC)))
            clock = time.monotonic()
            statuses = await runners[step.name]()
            async with factory() as session:
                rows = await fetch_rows(session, workspace, started)
            costs = cost_totals(rows, PRICE_TABLE)
            smoke.say(
                f"[{index}/{len(STEPS)}] {step.name}: {', '.join(statuses)} "
                f"({time.monotonic() - clock:.1f}s) · running cost ${costs.priced_usd:.6f} priced"
                f", ≤ ${costs.bound_usd:.6f} bound ({costs.unpriced_rows} unpriced rows)"
            )
            if costs.bound_usd > cap:
                smoke.say(f"cost-smoke: running cost bound ${costs.bound_usd:.6f} passed the "
                          f"cap ${cap}; stopping.")
                over_cap = True
                break

        by_step = assign_steps(rows, starts)
        smoke.say("")
        smoke.say("ledger rows by request_id:")
        smoke.say(render_rows(by_step))
        costs = cost_totals(rows, PRICE_TABLE)
        smoke.say(
            f"total: {len(rows)} rows · ${costs.priced_usd:.6f} priced · "
            f"≤ ${costs.bound_usd:.6f} upper bound · {costs.unpriced_rows} unpriced rows"
        )
        if over_cap:
            return EXIT_OVER_CAP
        missing = missing_operations(by_step)
        if missing:
            smoke.say("missing ledger rows: " + "; ".join(missing))
            return EXIT_FAILED
        smoke.say("cost-smoke: ok — every paid path wrote ledger rows")
        return EXIT_OK
    finally:
        await smoke.close()
        await engine.dispose()


def env_with_dotenv(environ: Mapping[str, str]) -> dict[str, str]:
    """The `.env` files Settings reads, overridden by the process environment."""
    from dotenv import dotenv_values

    from app.core.settings import Settings

    merged: dict[str, str] = {}
    for path in Settings.model_config.get("env_file") or ():
        merged.update({k: v for k, v in dotenv_values(str(path)).items() if v is not None})
    merged.update(environ)
    return merged


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None,
         out: TextIO | None = None) -> int:
    del argv  # no options: everything comes from the environment
    stream = out or sys.stdout
    # The paid-call flag must be set on the command line, never read from a file.
    blocked = refusal(os.environ if env is None else env)
    if blocked:
        print(blocked, file=stream)
        return EXIT_REFUSED
    environ = env_with_dotenv(os.environ) if env is None else env
    problem = branch_problem(environ)
    if problem:
        print(problem, file=stream)
        return EXIT_REFUSED
    import asyncio

    try:
        return asyncio.run(live_run(environ, stream))
    except Exception as exc:  # noqa: BLE001 — never echo a URL, key, or response text
        from app.ops.reconcile_costs import schema_hint

        print(f"cost-smoke: failed ({type(exc).__name__}){schema_hint(exc)}", file=stream)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
