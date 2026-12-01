"""Session 14 — every metered call is one `gen_ai.call` span; optional OTLP export."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
import requests
from app.ai.errors import ProviderTemporarilyUnavailable
from app.ai.metering import GEN_AI_SPAN, MeteredTextModel
from app.ai.text.fake import FakeTextAdapter
from app.ai.text.openai_adapter import OpenAITextAdapter
from app.core.observability.llm_context import llm_call_context
from app.core.observability.otlp import (
    configure_otlp_export,
    otlp_export_enabled,
    otlp_traces_url,
    parse_otlp_headers,
    shutdown_otlp_export,
)
from app.core.observability.sanitize import sanitize_span_attributes
from app.core.observability.tracing import (
    Span,
    set_span_export_hook,
    span_export_hook,
    start_span,
)
from app.core.settings import Settings
from app.db.models import ProviderRun
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ai_helpers import sample_request
from auth_helpers import auth_csrf_headers
from test_metering import Ledger, _openai_client, ledger_db  # noqa: F401 — fixture reuse

API_ROOT = Path(__file__).resolve().parents[1]
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"
QUESTION = "How do leaves use sunlight?"
TRANSCRIPT = (
    "Chlorophyll in plant leaves absorbs sunlight.\n\n"
    "Leaves turn sunlight, water, and carbon dioxide into sugar."
)
SNIPPET = "Chlorophyll in plant leaves absorbs sunlight so leaves can make sugar."


@pytest.fixture
def captured() -> Iterator[list[Span]]:
    """Every span finished while the test runs (through the export hook, no exporter)."""
    spans: list[Span] = []
    previous = span_export_hook()
    set_span_export_hook(spans.append)
    try:
        yield spans
    finally:
        set_span_export_hook(previous)


def _gen_ai(spans: list[Span]) -> list[Span]:
    return [span for span in spans if span.name == GEN_AI_SPAN]


def _register(client: TestClient, email: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "correct-horse-1", "name": "Learner"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _rows(client: TestClient, workspace_id: uuid.UUID) -> list[ProviderRun]:
    factory: async_sessionmaker[AsyncSession] = client.app.state.session_factory

    async def _run() -> list[ProviderRun]:
        async with factory() as session:
            result = await session.execute(
                select(ProviderRun).where(ProviderRun.workspace_id == workspace_id)
            )
            return list(result.scalars().all())

    return anyio.run(_run)


def test_one_lesson_question_is_one_trace_with_a_span_per_ledger_row(
    client: TestClient, captured: list[Span]
) -> None:
    from app.ai.factory import build_text_model
    from app.services.session_judge import ModelSessionJudge

    owner = _register(client, "spans-lesson@example.com")
    workspace_id = uuid.UUID(owner["workspace"]["id"])
    saved = client.post(
        "/api/v1/learning-history",
        headers=auth_csrf_headers(client),
        json={
            "youtube_video_id": "photosyn014",
            "title": "Photosynthesis in plant leaves",
            "channel_title": "Known channel",
            "summary": "How chlorophyll in plant leaves turns sunlight into sugar.",
            "key_points": ["Chlorophyll absorbs sunlight", "Leaves make sugar"],
            "transcript": TRANSCRIPT,
            "source_url": "https://www.youtube.com/watch?v=photosyn014",
        },
    )
    assert saved.status_code == 200, saved.text
    video_id = saved.json()["video"]["id"]
    client.app.state.session_judge = ModelSessionJudge(build_text_model(client.app.state.settings))
    captured.clear()

    # The web sends one traceparent for every API call of one question.
    headers = {**auth_csrf_headers(client), "traceparent": TRACEPARENT}
    retrieved = client.post(
        f"/api/v1/lesson-chat/videos/{video_id}/retrieve",
        headers=headers,
        json={
            "question": QUESTION,
            "external_search": True,
            "sources": [
                {
                    "title": "Chlorophyll and photosynthesis in leaves",
                    "url": "https://doi.org/10.1000/paper-14",
                    "snippet": SNIPPET,
                    "kind": "paper",
                    "provider": "semantic_scholar",
                }
            ],
        },
    )
    assert retrieved.status_code == 200, retrieved.text
    posted = client.post(
        f"/api/v1/lesson-chat/videos/{video_id}/messages",
        headers=headers,
        json={"question": QUESTION, "explanation_mode": "standard", "external_search": True},
    )
    assert posted.status_code == 200, posted.text
    answer_text = json.dumps(posted.json()["assistant_message"]["content_json"])

    rows = _rows(client, workspace_id)
    spans = _gen_ai(captured)
    assert rows and len(spans) == len(rows)
    # One trace: every span and every ledger row carries the incoming trace id.
    assert {span.context.trace_id for span in spans} == {TRACE_ID}
    assert {row.trace_id for row in rows} == {TRACE_ID}
    # Each span names its row.
    by_id = {str(row.id): row for row in rows}
    assert {span.attributes["learnlens.ledger_id"] for span in spans} == set(by_id)
    for span in spans:
        row = by_id[span.attributes["learnlens.ledger_id"]]
        attrs = span.attributes
        assert attrs["gen_ai.system"] == row.provider == "fake"
        assert attrs["gen_ai.request.model"] == row.model
        assert attrs["gen_ai.operation.name"] == row.operation
        assert attrs["learnlens.cost_usd"] == float(row.cost_estimate_usd or 0.0)
        assert attrs["learnlens.price_status"] == row.price_status == "free"
        assert attrs["learnlens.attempt"] == row.attempt
        if row.token_in is not None:
            assert attrs["gen_ai.usage.input_tokens"] == row.token_in
        if row.token_out is not None:
            assert attrs["gen_ai.usage.output_tokens"] == row.token_out
        if row.status == "failed":
            assert span.status == "error"
            assert span.error_code == row.metadata_json["error_code"]
        else:
            assert span.status == "ok"
        # Rows also name the request's outermost operation.
        assert row.metadata_json["root_operation"] == "lesson_chat"
    assert any(span.attributes.get("gen_ai.usage.input_tokens") for span in spans)

    # No question, answer, transcript, or search text in any span of the trace.
    blob = json.dumps(
        [
            {"attrs": span.attributes, "error": span.error_code, "name": span.name}
            for span in captured
        ],
        default=str,
    )
    for text in (
        QUESTION,
        "leaves use sunlight",
        "Chlorophyll in plant leaves absorbs sunlight",
        "carbon dioxide into sugar",
        SNIPPET,
    ):
        assert text not in blob
    for section in posted.json()["assistant_message"]["content_json"]["lesson"]:
        assert section["body"] not in blob
    assert answer_text  # the answer exists, and none of it reached a span


async def test_failed_call_records_the_error_code_not_the_message(
    ledger_db: Ledger,  # noqa: F811 — fixture from test_metering
    settings: Settings,
    captured: list[Span],
) -> None:
    class TimeoutErr(Exception):
        pass

    leaked = "timeout while answering: what does chlorophyll do"
    client = _openai_client(side_effect=TimeoutErr(leaked))
    model = MeteredTextModel(
        OpenAITextAdapter(api_key="sk", model="gpt-4o-mini", client=client, max_retries=0),
        settings=settings,
    )
    async with llm_call_context(
        ledger_db.workspace_id,
        ledger_db.user_id,
        "grounded_qa",
        trace_id=TRACE_ID,
        session_factory=ledger_db.factory,
    ):
        with pytest.raises(ProviderTemporarilyUnavailable):
            await model.generate_structured(sample_request())
    (span,) = _gen_ai(captured)
    assert span.status == "error"
    assert span.error_code == "PROVIDER_TEMPORARILY_UNAVAILABLE"
    assert span.attributes["gen_ai.system"] == "openai"
    assert span.attributes["learnlens.price_status"] == "priced"
    assert "error.message" not in span.attributes
    assert leaked not in json.dumps(span.attributes)
    # Without a request span, the call keeps the context's trace id, as does its row.
    assert span.context.trace_id == TRACE_ID
    async with ledger_db.factory() as session:
        row = (await session.execute(select(ProviderRun))).scalar_one()
    assert row.trace_id == TRACE_ID
    assert span.attributes["learnlens.ledger_id"] == str(row.id)


async def test_calls_inside_a_request_span_share_its_trace(
    ledger_db: Ledger,  # noqa: F811
    settings: Settings,
    captured: list[Span],
) -> None:
    model = MeteredTextModel(FakeTextAdapter(), settings=settings)
    with start_span("http.request") as request_span:
        async with llm_call_context(
            ledger_db.workspace_id,
            ledger_db.user_id,
            "lesson_chat",
            session_factory=ledger_db.factory,
        ):
            await model.generate_structured(sample_request())
            await model.generate_structured(sample_request())
    spans = _gen_ai(captured)
    assert len(spans) == 2
    trace = request_span.context.trace_id
    assert {span.context.trace_id for span in spans} == {trace}
    assert {span.context.parent_span_id for span in spans} == {request_span.context.span_id}
    async with ledger_db.factory() as session:
        rows = (await session.execute(select(ProviderRun))).scalars().all()
    assert {row.trace_id for row in rows} == {trace}


def test_sanitizer_keeps_genai_counts_only_as_integers() -> None:
    safe = sanitize_span_attributes(
        {
            "gen_ai.usage.input_tokens": 120,
            "gen_ai.usage.output_tokens": "a sentence pretending to be a count",
            "access_token": "secret-value",
            "prompt": "What does chlorophyll do?",
            "learnlens.cost_usd": 0.0012,
        }
    )
    assert safe == {"gen_ai.usage.input_tokens": 120, "learnlens.cost_usd": 0.0012}


# --- OTLP export ------------------------------------------------------------------------


def test_otlp_unset_creates_no_exporter_and_imports_nothing() -> None:
    assert configure_otlp_export("") is None
    assert configure_otlp_export(None) is None
    assert not otlp_export_enabled()
    assert span_export_hook() is None
    # A fresh interpreter: building the app with the variable unset never loads the SDK.
    script = (
        "import sys\n"
        "from app.core.settings import Settings\n"
        "from app.main import create_app\n"
        "from fastapi.testclient import TestClient\n"
        "settings = Settings(_env_file=None, DATABASE_URL='', OTEL_EXPORTER_OTLP_ENDPOINT='')\n"
        "with TestClient(create_app(settings)):\n"
        "    pass\n"
        "loaded = [m for m in sys.modules if m.startswith(('opentelemetry.sdk',"
        " 'opentelemetry.exporter'))]\n"
        "print('LOADED=' + ','.join(loaded))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=API_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": "/usr/bin:/bin", "OTEL_EXPORTER_OTLP_ENDPOINT": "", "ENVIRONMENT": "test"},
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "LOADED=\n" in result.stdout or result.stdout.strip().endswith("LOADED=")


class _Collector(requests.Session):
    """A mocked OTLP endpoint: records each POST and answers 200. No network."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.posts.append({"method": method, "url": url, **kwargs})
        response = requests.Response()
        response.status_code = 200
        response.reason = "OK"
        response._content = b""
        return response


def _exported(collector: _Collector) -> list[Any]:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    spans = []
    for post in collector.posts:
        data = post["data"]
        if (post.get("headers") or {}).get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        message = ExportTraceServiceRequest()
        message.ParseFromString(data)
        for resource_spans in message.resource_spans:
            for scope_spans in resource_spans.scope_spans:
                spans.extend(scope_spans.spans)
    return spans


async def test_otlp_set_sends_finished_spans_to_the_endpoint(
    ledger_db: Ledger,  # noqa: F811
    settings: Settings,
) -> None:
    collector = _Collector()
    processor = configure_otlp_export(
        "http://127.0.0.1:4318/",
        headers="x-api-key=abc%3D",
        service_name="learnlens-test",
        session=collector,
    )
    try:
        assert processor is not None and otlp_export_enabled()
        model = MeteredTextModel(FakeTextAdapter(), settings=settings)
        async with llm_call_context(
            ledger_db.workspace_id,
            ledger_db.user_id,
            "lesson_chat",
            trace_id=TRACE_ID,
            session_factory=ledger_db.factory,
        ):
            await model.generate_structured(sample_request())
        assert processor.force_flush(10_000)
    finally:
        shutdown_otlp_export()
    assert span_export_hook() is None

    assert collector.posts, "no OTLP request was sent"
    post = collector.posts[0]
    assert post["method"] == "POST"
    assert post["url"] == "http://127.0.0.1:4318/v1/traces"
    assert post["headers"]["x-api-key"] == "abc="
    (span,) = [s for s in _exported(collector) if s.name == GEN_AI_SPAN]
    assert span.trace_id.hex() == TRACE_ID
    attrs = {a.key: a.value for a in span.attributes}
    assert attrs["gen_ai.system"].string_value == "fake"
    assert attrs["gen_ai.operation.name"].string_value == "lesson_chat"
    assert attrs["gen_ai.usage.input_tokens"].int_value > 0
    assert attrs["learnlens.price_status"].string_value == "free"
    assert uuid.UUID(attrs["learnlens.ledger_id"].string_value)


def test_otlp_url_and_header_parsing() -> None:
    assert otlp_traces_url("https://cloud.langfuse.com/api/public/otel") == (
        "https://cloud.langfuse.com/api/public/otel/v1/traces"
    )
    assert otlp_traces_url("http://localhost:4318/v1/traces") == "http://localhost:4318/v1/traces"
    assert parse_otlp_headers("Authorization=Basic%20abc,x-team = one ,broken") == {
        "Authorization": "Basic abc",
        "x-team": "one",
    }
