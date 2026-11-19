from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.ai.providers.base import TokenUsage
from app.ai.providers.pricing import PricingTable
from app.ai.providers.schema import strict_json_schema, tool_input_schema
from app.core.config import ModelPrice


def test_anthropic_cost_includes_cache_reads_and_writes() -> None:
    usage = TokenUsage(
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_tokens=2_000_000,
        cache_write_tokens=200_000,
    )

    # 1M*$4 + 0.1M*$20 + 2M*$0.20 + 0.2M*$5
    assert PricingTable().estimate("claude-opus-5-5", usage) == Decimal("7.400000")


def test_dated_model_names_resolve_to_the_base_price_and_unknown_models_have_no_price() -> None:
    usage = TokenUsage(input_tokens=1_000_000)

    assert PricingTable().estimate("gpt-4.1-2025-04-14", usage) == Decimal("2.000000")
    assert PricingTable().estimate("some-new-model", usage) is None


def test_pricing_overrides_take_precedence() -> None:
    table = PricingTable({"claude-opus-5-5": ModelPrice(input=Decimal(1), output=Decimal(1))})

    assert table.estimate("claude-opus-5-5", TokenUsage(cache_read_tokens=1_000_000)) == Decimal(
        "1.000000"
    )


class Child(BaseModel):
    kind: Literal["a", "b"]
    note: str | None = None


class Parent(BaseModel):
    title: str = Field(min_length=3, max_length=50)
    children: list[Child] = Field(max_length=5)
    count: int = Field(default=1, ge=0)


def test_strict_schema_inlines_refs_closes_objects_and_strips_constraints() -> None:
    schema = strict_json_schema(Parent)

    assert "$defs" not in schema and "$ref" not in str(schema)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["title", "children", "count"]
    assert "minLength" not in schema["properties"]["title"]
    child = schema["properties"]["children"]["items"]
    assert child["additionalProperties"] is False
    assert child["required"] == ["kind", "note"]
    assert child["properties"]["kind"]["enum"] == ["a", "b"]


def test_tool_schema_keeps_guidance_but_inlines_refs() -> None:
    schema = tool_input_schema(Parent)

    assert schema["type"] == "object"
    assert schema["properties"]["title"]["minLength"] == 3
    assert schema["properties"]["count"]["default"] == 1
    assert "$ref" not in str(schema)
