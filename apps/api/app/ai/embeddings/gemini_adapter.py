"""Gemini embedding adapter — google-genai embed_content."""

from __future__ import annotations

import asyncio
import math
from typing import Any

from app.ai.allowlist import embedding_profile_id
from app.ai.contracts import EmbeddingResult, EmbeddingUsage, ModelCapabilities
from app.ai.embeddings.validate import assert_vector
from app.ai.errors import ProviderConfigurationError
from app.ai.retry import with_bounded_retry
from app.ai.status_map import map_sdk_exception


class GeminiEmbeddingAdapter:
    provider = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        dimensions: int,
        max_retries: int = 2,
        client: Any | None = None,
    ) -> None:
        if not api_key and client is None:
            raise ProviderConfigurationError(
                "GEMINI_API_KEY is not configured.",
                provider=self.provider,
                details={"error_kind": "missing_key"},
            )
        self.model = model
        self._dimensions = dimensions
        self.max_retries = max_retries
        self.profile_id = embedding_profile_id(self.provider, model, dimensions)
        self.capabilities = ModelCapabilities(
            supports_json_schema=False,
            supports_stream=False,
            supports_vision=False,
            supports_batch=True,
            max_context_tokens=8_192,
        )
        if client is not None:
            self._client = client
        else:
            from google import genai

            self._client = genai.Client(api_key=api_key)

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed_documents_with_usage(self, texts: list[str]) -> EmbeddingResult:
        async def _once() -> EmbeddingResult:
            vectors = [await self._embed_one(text) for text in texts]
            return EmbeddingResult(
                vectors=vectors,
                usage=EmbeddingUsage(
                    provider=self.provider,
                    model=self.model,
                    # embed_content reports no token count: estimate ~4 characters a token.
                    input_tokens=estimate_tokens(texts),
                    tokens_estimated=True,
                ),
            )

        return await with_bounded_retry(
            _once, max_retries=self.max_retries, provider=self.provider
        )

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return (await self.embed_documents_with_usage(texts)).vectors

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed_documents([text])
        return vectors[0]

    async def _embed_one(self, text: str) -> list[float]:
        models = getattr(self._client, "models", self._client)
        embed = models.embed_content
        kwargs: dict[str, Any] = {
            "model": self.model,
            "contents": text,
            "config": {"output_dimensionality": self._dimensions},
        }
        try:
            if asyncio.iscoroutinefunction(embed):
                response = await embed(**kwargs)
            else:
                response = await asyncio.to_thread(embed, **kwargs)
        except TypeError:
            # Some SDK versions use `content=` / no config.
            fallback = {"model": self.model, "content": text}
            try:
                if asyncio.iscoroutinefunction(embed):
                    response = await embed(**fallback)
                else:
                    response = await asyncio.to_thread(embed, **fallback)
            except Exception as exc:  # noqa: BLE001
                raise map_sdk_exception(exc, provider=self.provider) from exc
        except Exception as exc:  # noqa: BLE001
            raise map_sdk_exception(exc, provider=self.provider) from exc

        values = _embedding_values(response)
        return assert_vector(
            values, expected_dimensions=self._dimensions, provider=self.provider
        )

    async def health(self) -> dict[str, str]:
        return {
            "status": "configured",
            "provider": self.provider,
            "model": self.model,
            "profile_id": self.profile_id,
        }


def estimate_tokens(texts: list[str]) -> int:
    """ceil(characters / 4) over the whole batch."""
    return math.ceil(sum(len(text) for text in texts) / 4)


def _embedding_values(response: Any) -> list[float]:
    emb = getattr(response, "embedding", None)
    if emb is not None:
        values = getattr(emb, "values", None)
        if values is not None:
            return list(values)
        if isinstance(emb, list):
            return list(emb)
    embeddings = getattr(response, "embeddings", None)
    if embeddings:
        first = embeddings[0]
        values = getattr(first, "values", None)
        if values is not None:
            return list(values)
        if isinstance(first, list):
            return list(first)
    return []
