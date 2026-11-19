"""Convert Pydantic models into the strict JSON Schema subset both providers' structured-output
modes accept: no $refs, every object closed (additionalProperties: false) with all properties
required, and no validation keywords the providers reject (lengths, bounds, patterns, formats).
Pydantic re-validates the parsed output afterwards, so stripped constraints are still enforced.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "default",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "pattern",
        "format",
        "minItems",
        "maxItems",
        "uniqueItems",
        "examples",
        "title",
    }
)


def _inline(node: Any, definitions: dict[str, Any], stack: tuple[str, ...] = ()) -> Any:
    if isinstance(node, list):
        return [_inline(item, definitions, stack) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[-1]
        if name in stack:
            raise ValueError(f"recursive schema '{name}' is not supported for structured output")
        merged = {**definitions[name], **{k: v for k, v in node.items() if k != "$ref"}}
        return _inline(merged, definitions, (*stack, name))
    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in _UNSUPPORTED_KEYWORDS or key == "$defs":
            continue
        if key == "properties":
            result[key] = {name: _inline(prop, definitions, stack) for name, prop in value.items()}
        else:
            result[key] = _inline(value, definitions, stack)
    if result.get("type") == "object" and "properties" in result:
        result["additionalProperties"] = False
        result["required"] = list(result["properties"].keys())
    return result


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    definitions = raw.get("$defs", {})
    schema: dict[str, Any] = _inline(raw, definitions)
    return schema


def tool_input_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Tool argument schemas keep their constraints and defaults (they guide the model) but are
    flattened so every provider can read them."""
    raw = model.model_json_schema()
    definitions = raw.get("$defs", {})

    def inline_refs(node: Any, stack: tuple[str, ...] = ()) -> Any:
        if isinstance(node, list):
            return [inline_refs(item, stack) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            merged = {**definitions[name], **{k: v for k, v in node.items() if k != "$ref"}}
            return inline_refs(merged, (*stack, name))
        result: dict[str, Any] = {}
        for key, value in node.items():
            if key in ("$defs", "title"):
                continue
            if key == "properties":  # property names are data, not keywords
                result[key] = {name: inline_refs(prop, stack) for name, prop in value.items()}
            else:
                result[key] = inline_refs(value, stack)
        return result

    schema: dict[str, Any] = inline_refs(raw)
    schema.setdefault("properties", {})
    schema["type"] = "object"
    return schema
