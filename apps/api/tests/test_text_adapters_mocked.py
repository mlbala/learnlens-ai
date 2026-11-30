"""Mocked OpenAI / Gemini / DeepSeek text adapters — no paid network calls."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from app.ai.errors import (
    ProviderConfigurationError,
    ProviderRefused,
    ProviderResponseInvalid,
    ProviderTemporarilyUnavailable,
)
from app.ai.text.deepseek_adapter import DeepSeekTextAdapter
from app.ai.text.gemini_adapter import GeminiTextAdapter
from app.ai.text.openai_adapter import OpenAITextAdapter

from ai_helpers import (
    GROUNDED_QA_PAYLOAD,
    FakeHTTPStatusError,
    chat_completion_response,
    gemini_response,
    openai_response,
    sample_request,
)


@pytest.mark.asyncio
async def test_openai_text_parses_structured_json() -> None:
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(return_value=openai_response(json.dumps(GROUNDED_QA_PAYLOAD)))
        )
    )
    adapter = OpenAITextAdapter(api_key="sk-test", model="allowlisted-chat", client=client)
    result = await adapter.generate_structured(sample_request())
    assert result.parsed["answer"].startswith("Clarify")
    assert result.usage.provider == "openai"
    client.responses.create.assert_awaited()


@pytest.mark.asyncio
async def test_gemini_text_parses_structured_json() -> None:
    generate = AsyncMock(return_value=gemini_response(json.dumps(GROUNDED_QA_PAYLOAD)))
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    adapter = GeminiTextAdapter(api_key="gem-test", model="allowlisted-chat", client=client)
    result = await adapter.generate_structured(sample_request())
    assert result.parsed["unsupported"] is False
    assert result.usage.provider == "gemini"


@pytest.mark.asyncio
async def test_deepseek_text_parses_structured_json() -> None:
    create = AsyncMock(
        return_value=chat_completion_response(json.dumps(GROUNDED_QA_PAYLOAD))
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="ds-test", model="allowlisted-chat", client=client)
    result = await adapter.generate_structured(sample_request())
    assert result.parsed["confidence_label"] == "supported"
    assert result.usage.provider == "deepseek"
    # JSON mode requested
    kwargs = create.await_args.kwargs
    assert kwargs["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_factory", "status", "exc_type"),
    [
        (
            lambda client: OpenAITextAdapter(api_key="x", model="m", client=client, max_retries=0),
            401,
            ProviderConfigurationError,
        ),
        (
            lambda client: OpenAITextAdapter(api_key="x", model="m", client=client, max_retries=0),
            429,
            ProviderTemporarilyUnavailable,
        ),
        (
            lambda client: DeepSeekTextAdapter(
                api_key="x", model="m", client=client, max_retries=0
            ),
            503,
            ProviderTemporarilyUnavailable,
        ),
    ],
)
async def test_text_adapters_map_http_errors(
    adapter_factory: Any,
    status: int,
    exc_type: type[Exception],
) -> None:
    failing = AsyncMock(side_effect=FakeHTTPStatusError(status))
    if status == 503:
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=failing))
        )
    else:
        client = SimpleNamespace(responses=SimpleNamespace(create=failing))
    adapter = adapter_factory(client)
    with pytest.raises(exc_type):
        await adapter.generate_structured(sample_request())


@pytest.mark.asyncio
async def test_openai_timeout_maps_to_temporarily_unavailable() -> None:
    class TimeoutErr(Exception):
        pass

    client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock(side_effect=TimeoutErr("timeout waiting")))
    )
    adapter = OpenAITextAdapter(api_key="x", model="m", client=client, max_retries=0)
    with pytest.raises(ProviderTemporarilyUnavailable) as excinfo:
        await adapter.generate_structured(sample_request())
    assert excinfo.value.details["error_kind"] == "timeout"


@pytest.mark.asyncio
async def test_gemini_refusal_maps() -> None:
    class SafetyError(Exception):
        status_code = 400

        def __str__(self) -> str:
            return "blocked by safety filters"

    generate = AsyncMock(side_effect=SafetyError())
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    adapter = GeminiTextAdapter(api_key="x", model="m", client=client, max_retries=0)
    with pytest.raises(ProviderRefused):
        await adapter.generate_structured(sample_request())


@pytest.mark.asyncio
async def test_deepseek_blank_json_clarifies_once_then_fails() -> None:
    create = AsyncMock(
        side_effect=[
            chat_completion_response(""),
            chat_completion_response(""),
        ]
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="x", model="m", client=client, max_retries=1)
    with pytest.raises(ProviderResponseInvalid):
        await adapter.generate_structured(sample_request())
    assert create.await_count == 2


@pytest.mark.asyncio
async def test_deepseek_malformed_then_valid_on_clarify() -> None:
    create = AsyncMock(
        side_effect=[
            chat_completion_response("not-json{{{"),
            chat_completion_response(json.dumps(GROUNDED_QA_PAYLOAD)),
        ]
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="x", model="m", client=client, max_retries=1)
    result = await adapter.generate_structured(sample_request())
    assert result.parsed["unsupported"] is False
    assert create.await_count == 2


def test_missing_keys_fail_closed() -> None:
    with pytest.raises(ProviderConfigurationError):
        OpenAITextAdapter(api_key="", model="m")
    with pytest.raises(ProviderConfigurationError):
        GeminiTextAdapter(api_key="", model="m")
    with pytest.raises(ProviderConfigurationError):
        DeepSeekTextAdapter(api_key="", model="m")


# --- Session 11: usage on every attempt ---------------------------------------------


@pytest.mark.asyncio
async def test_openai_reports_cached_and_reasoning_tokens() -> None:
    response = openai_response(json.dumps(GROUNDED_QA_PAYLOAD))
    response.usage = SimpleNamespace(
        input_tokens=100,
        output_tokens=40,
        input_tokens_details=SimpleNamespace(cached_tokens=64),
        output_tokens_details=SimpleNamespace(reasoning_tokens=12),
    )
    client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=response)))
    adapter = OpenAITextAdapter(api_key="sk-test", model="m", client=client)
    usage = (await adapter.generate_structured(sample_request())).usage
    assert (usage.input_tokens, usage.output_tokens) == (100, 40)
    assert (usage.cached_tokens, usage.thinking_tokens, usage.attempts) == (64, 12, 1)
    assert usage.ledger_id is None  # set only by the metering layer


@pytest.mark.asyncio
async def test_gemini_reports_cached_and_thinking_tokens() -> None:
    response = gemini_response(json.dumps(GROUNDED_QA_PAYLOAD))
    response.usage_metadata = SimpleNamespace(
        prompt_token_count=90,
        candidates_token_count=30,
        cached_content_token_count=50,
        thoughts_token_count=7,
    )
    client = SimpleNamespace(
        models=SimpleNamespace(generate_content=AsyncMock(return_value=response))
    )
    adapter = GeminiTextAdapter(api_key="gem", model="m", client=client)
    usage = (await adapter.generate_structured(sample_request())).usage
    assert (usage.input_tokens, usage.output_tokens) == (90, 30)
    assert (usage.cached_tokens, usage.thinking_tokens) == (50, 7)


@pytest.mark.asyncio
async def test_deepseek_reports_prompt_cache_hits() -> None:
    response = chat_completion_response(json.dumps(GROUNDED_QA_PAYLOAD))
    response.usage = SimpleNamespace(
        prompt_tokens=80, completion_tokens=20, prompt_cache_hit_tokens=48
    )
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="ds", model="m", client=client)
    usage = (await adapter.generate_structured(sample_request())).usage
    assert (usage.cached_tokens, usage.thinking_tokens) == (48, None)


@pytest.mark.asyncio
async def test_malformed_then_valid_adds_both_attempts_tokens() -> None:
    create = AsyncMock(
        side_effect=[
            chat_completion_response("not-json{{{"),
            chat_completion_response(json.dumps(GROUNDED_QA_PAYLOAD)),
        ]
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="x", model="m", client=client, max_retries=1)
    usage = (await adapter.generate_structured(sample_request())).usage
    # The malformed reply was billed: 11/22 tokens per call, two calls.
    assert (usage.attempts, usage.input_tokens, usage.output_tokens) == (2, 22, 44)


@pytest.mark.asyncio
async def test_failed_clarification_carries_attempts_and_billed_tokens() -> None:
    create = AsyncMock(
        side_effect=[chat_completion_response(""), chat_completion_response("")]
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    adapter = DeepSeekTextAdapter(api_key="x", model="m", client=client, max_retries=1)
    with pytest.raises(ProviderResponseInvalid) as excinfo:
        await adapter.generate_structured(sample_request())
    assert excinfo.value.attempts == 2  # type: ignore[attr-defined]
    billed = excinfo.value.billed_usage  # type: ignore[attr-defined]
    assert (billed.input_tokens, billed.output_tokens) == (22, 44)


@pytest.mark.asyncio
async def test_timeout_retry_counts_an_attempt_with_no_tokens() -> None:
    from app.core.observability.circuit_breaker import configure_circuit_breaker

    configure_circuit_breaker()

    class TimeoutErr(Exception):
        pass

    create = AsyncMock(
        side_effect=[
            TimeoutErr("timeout waiting"),
            openai_response(json.dumps(GROUNDED_QA_PAYLOAD)),
        ]
    )
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    adapter = OpenAITextAdapter(api_key="x", model="m", client=client, max_retries=1)
    usage = (await adapter.generate_structured(sample_request())).usage
    assert (usage.attempts, usage.input_tokens, usage.output_tokens) == (2, 10, 20)
    configure_circuit_breaker()
