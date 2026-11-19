"""Token cost estimation. Prices are USD per one million tokens.

These are list prices at the time of writing; providers change them. Override or extend them
with AI_PRICING_OVERRIDES rather than editing code. Unknown models yield `None` (unknown cost)
instead of a guessed number.
"""

from __future__ import annotations

from decimal import Decimal

from app.ai.providers.base import TokenUsage
from app.core.config import ModelPrice

_MILLION = Decimal(1_000_000)


def _price(
    inp: str, out: str, cache_read: str | None = None, cache_write: str | None = None
) -> ModelPrice:
    return ModelPrice(
        input=Decimal(inp),
        output=Decimal(out),
        cache_read=Decimal(cache_read) if cache_read is not None else None,
        cache_write=Decimal(cache_write) if cache_write is not None else None,
    )


DEFAULT_PRICES: dict[str, ModelPrice] = {
    # Anthropic: cache writes (5-minute TTL) bill at 1.25x input.
    "claude-fable-5-2": _price("8", "40", "0.20", "10"),
    "claude-opus-5-5": _price("4", "20", "0.20", "5"),
    "claude-opus-5": _price("5", "25", "0.50", "6.25"),
    "claude-opus-4-8": _price("5", "25", "0.50", "6.25"),
    "claude-sonnet-5-5": _price("2", "10", "0.10", "2.50"),
    "claude-sonnet-5": _price("2", "10", "0.20", "2.50"),
    "claude-haiku-5-5": _price("0.10", "0.50", "0.01", "0.125"),
    # OpenAI: cached input is reported inside prompt tokens and billed at the cached rate.
    "gpt-5": _price("1.25", "10", "0.125"),
    "gpt-5-mini": _price("0.25", "2", "0.025"),
    "gpt-4.1": _price("2", "8", "0.50"),
    "gpt-4.1-mini": _price("0.40", "1.60", "0.10"),
    "gpt-4o": _price("2.50", "10", "1.25"),
    "gpt-4o-mini": _price("0.15", "0.60", "0.075"),
}


class PricingTable:
    def __init__(self, overrides: dict[str, ModelPrice] | None = None) -> None:
        self._prices = {**DEFAULT_PRICES, **(overrides or {})}

    def price_for(self, model: str) -> ModelPrice | None:
        if model in self._prices:
            return self._prices[model]
        # Served model names can carry a dated suffix (gpt-4.1-2025-04-14); match the longest
        # known prefix.
        candidates = [name for name in self._prices if model.startswith(f"{name}-")]
        return self._prices[max(candidates, key=len)] if candidates else None

    def estimate(self, model: str, usage: TokenUsage) -> Decimal | None:
        price = self.price_for(model)
        if price is None:
            return None
        cache_read_price = price.cache_read if price.cache_read is not None else price.input
        cache_write_price = price.cache_write if price.cache_write is not None else price.input
        total = (
            usage.input_tokens * price.input
            + usage.output_tokens * price.output
            + usage.cache_read_tokens * cache_read_price
            + usage.cache_write_tokens * cache_write_price
        ) / _MILLION
        return total.quantize(Decimal("0.000001"))
