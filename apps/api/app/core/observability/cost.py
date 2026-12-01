"""Estimated LLM cost from a checked-in, versioned list-price file.

Prices come only from `model_prices.json`, never from a live vendor API. The file
is loaded and validated once at import, so a missing or malformed file fails at
startup instead of mid-request.

Token conventions for `estimate_provider_cost`:
- `token_in` is all input tokens, including any cached ones.
- `token_cached` is the part of `token_in` that hit the provider's prompt cache.
- `token_out` is visible output tokens, not counting thinking tokens.
- `token_thinking` is reasoning tokens billed on top of `token_out`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

PRICE_FILE = Path(__file__).with_name("model_prices.json")
FAKE_PROVIDER = "fake"
_MTOK = Decimal(1_000_000)

PriceStatus = Literal["priced", "fallback", "free", "unpriced"]


class _PriceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(min_length=1)
    source_url: str | None = None
    verified_on: date | None = None
    notes: str | None = None

    @model_validator(mode="after")
    def _real_prices_need_a_source(self) -> _PriceEntry:
        if self.provider != FAKE_PROVIDER and (
            not self.source_url
            or not self.source_url.startswith("https://")
            or self.verified_on is None
        ):
            msg = f"price entry for {self.provider} needs an https source_url and verified_on"
            raise ValueError(msg)
        return self


class TokenModelPrice(_PriceEntry):
    model: str = Field(min_length=1)
    input_per_mtok: Decimal = Field(ge=0)
    output_per_mtok: Decimal = Field(ge=0)
    cached_input_per_mtok: Decimal | None = Field(default=None, ge=0)
    thinking_per_mtok: Decimal | None = Field(default=None, ge=0)

    def rank(self) -> tuple[Decimal, Decimal]:
        """Sort key for "most expensive": output rate, then input rate."""
        return (self.output_per_mtok, self.input_per_mtok)


class PerRequestPrice(_PriceEntry):
    operation: str = Field(min_length=1)
    usd_per_request: Decimal = Field(ge=0)


class PriceTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1, max_length=64)
    currency: Literal["USD"]
    token_models: tuple[TokenModelPrice, ...]
    per_request: tuple[PerRequestPrice, ...] = ()

    @model_validator(mode="after")
    def _no_duplicates(self) -> PriceTable:
        token_keys = [(m.provider, m.model) for m in self.token_models]
        request_keys = [(r.provider, r.operation) for r in self.per_request]
        if len(set(token_keys)) != len(token_keys):
            raise ValueError("duplicate provider/model in token_models")
        if len(set(request_keys)) != len(request_keys):
            raise ValueError("duplicate provider/operation in per_request")
        return self

    def token_price(self, provider: str, model: str) -> TokenModelPrice | None:
        for entry in self.token_models:
            if entry.provider == provider and entry.model == model:
                return entry
        return None

    def priciest_token_model(self, provider: str) -> TokenModelPrice | None:
        entries = [m for m in self.token_models if m.provider == provider]
        return max(entries, key=TokenModelPrice.rank) if entries else None

    def request_price(self, provider: str, operation: str) -> PerRequestPrice | None:
        for entry in self.per_request:
            if entry.provider == provider and entry.operation == operation:
                return entry
        return None

    def priciest_request(self, provider: str) -> PerRequestPrice | None:
        entries = [r for r in self.per_request if r.provider == provider]
        return max(entries, key=lambda r: r.usd_per_request) if entries else None


@lru_cache(maxsize=4)
def load_price_table(path: Path = PRICE_FILE) -> PriceTable:
    """Read and validate the price file. Raises on a missing or malformed file."""
    return PriceTable.model_validate_json(path.read_bytes())


PRICE_TABLE = load_price_table()
COST_ESTIMATE_VERSION = PRICE_TABLE.version
COST_ESTIMATE_DISCLAIMER = (
    f"Estimated from list prices (version {COST_ESTIMATE_VERSION}). Not your provider invoice."
)


@dataclass(frozen=True, slots=True)
class CostEstimate:
    estimate_usd: float | None
    estimate_version: str
    is_estimate: bool
    tokens_in: int
    tokens_out: int
    provider: str
    model: str
    disclaimer: str
    price_status: PriceStatus
    token_cached: int = 0
    token_thinking: int = 0
    unit_count: int = 0

    @property
    def price_version(self) -> str:
        return self.estimate_version

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out + self.token_thinking

    def as_dict(self) -> dict[str, Any]:
        return {
            "estimate_usd": self.estimate_usd,
            "estimate_version": self.estimate_version,
            "price_version": self.price_version,
            "price_status": self.price_status,
            "is_estimate": self.is_estimate,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "token_cached": self.token_cached,
            "token_thinking": self.token_thinking,
            "unit_count": self.unit_count,
            "provider": self.provider,
            "model": self.model,
            "disclaimer": self.disclaimer,
        }


def _count(value: int | None) -> int:
    return max(0, int(value or 0))


def _token_cost(
    price: TokenModelPrice, *, tin: int, tout: int, cached: int, thinking: int
) -> Decimal:
    cached = min(cached, tin)
    cached_rate = (
        price.cached_input_per_mtok
        if price.cached_input_per_mtok is not None
        else price.input_per_mtok
    )
    thinking_rate = (
        price.thinking_per_mtok if price.thinking_per_mtok is not None else price.output_per_mtok
    )
    micro = (
        Decimal(tin - cached) * price.input_per_mtok
        + Decimal(cached) * cached_rate
        + Decimal(tout) * price.output_per_mtok
        + Decimal(thinking) * thinking_rate
    )
    return micro / _MTOK


def estimate_provider_cost(
    *,
    provider: str,
    model: str,
    token_in: int | None,
    token_out: int | None,
    token_cached: int | None = None,
    token_thinking: int | None = None,
    unit_count: int | None = None,
    table: PriceTable | None = None,
    warn_unpriced: bool = True,
) -> CostEstimate:
    """
    Price one provider call from the price file.

    - exact match → `priced`
    - unknown model of a known provider → `fallback` at that provider's priciest entry
    - unknown provider → `unpriced` with a null cost (tokens are still counted)
    - fake provider → `free`

    Per-request calls (for example a web search) pass `unit_count` and use the
    operation name (such as `search_basic`) as `model`.
    """
    prices = table or PRICE_TABLE
    key = provider.strip().lower()
    tin, tout = _count(token_in), _count(token_out)
    cached, thinking, units = _count(token_cached), _count(token_thinking), _count(unit_count)

    status: PriceStatus
    usd: Decimal | None
    if key == FAKE_PROVIDER:
        status, usd = "free", Decimal(0)
    else:
        request_price = prices.request_price(key, model) if units else None
        token_price = prices.token_price(key, model)
        if request_price is not None:
            status, usd = "priced", Decimal(units) * request_price.usd_per_request
        elif token_price is not None:
            status = "priced"
            usd = _token_cost(token_price, tin=tin, tout=tout, cached=cached, thinking=thinking)
        elif units and (fallback_request := prices.priciest_request(key)) is not None:
            status, usd = "fallback", Decimal(units) * fallback_request.usd_per_request
        elif (fallback_tokens := prices.priciest_token_model(key)) is not None:
            status = "fallback"
            usd = _token_cost(fallback_tokens, tin=tin, tout=tout, cached=cached, thinking=thinking)
        else:
            status, usd = "unpriced", None
            if warn_unpriced:
                logger.warning(
                    "cost_unpriced_provider",
                    extra={"provider": provider, "model": model},
                )

    return CostEstimate(
        estimate_usd=None if usd is None else float(round(usd, 8)),
        estimate_version=prices.version,
        is_estimate=True,
        tokens_in=tin,
        tokens_out=tout,
        provider=provider,
        model=model,
        disclaimer=COST_ESTIMATE_DISCLAIMER,
        price_status=status,
        token_cached=min(cached, tin),
        token_thinking=thinking,
        unit_count=units,
    )
