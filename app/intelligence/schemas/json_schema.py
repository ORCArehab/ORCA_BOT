"""Convert Pydantic models into portable, "strict" JSON schemas for structured output.

The produced schema satisfies the common subset of:

* OpenAI Structured Outputs ``strict: true`` (all properties required, ``additionalProperties:
  false`` on every object, nullable via type arrays, no unsupported keywords);
* Anthropic ``output_config.format`` / strict tools (no ``minLength``/``maxLength``/numeric
  constraints, ``additionalProperties: false``, no recursion);
* Vertex AI / Gemini ``response_json_schema`` (subset incl. ``anyOf``, ``enum``, ``required``).

``$ref``/``$defs`` are inlined (our schemas are not recursive) to avoid provider differences.
"""

from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import BaseModel

NullableStyle = Literal["type_array", "any_of"]

# Keywords that at least one provider rejects or ignores in strict mode.
_DROP_KEYS = frozenset({
    "title", "default", "examples", "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "pattern", "format",
    "maxItems", "minItems", "uniqueItems", "minProperties", "maxProperties",
})


def strict_json_schema(
    model: type[BaseModel], *, nullable_style: NullableStyle = "type_array"
) -> dict[str, Any]:
    raw = model.model_json_schema(mode="validation")
    defs: dict[str, Any] = raw.pop("$defs", {})
    out = _transform(raw, defs, nullable_style, depth=0)
    if not isinstance(out, dict):  # pragma: no cover - defensive
        raise TypeError("schema root must be an object")
    return out


def _resolve(ref: str, defs: dict[str, Any]) -> dict[str, Any]:
    prefix = "#/$defs/"
    if not ref.startswith(prefix):
        raise ValueError("only local $defs references are supported")
    target = defs[ref[len(prefix):]]
    if not isinstance(target, dict):  # pragma: no cover - defensive
        raise TypeError("invalid $defs entry")
    return copy.deepcopy(target)


def _transform(node: Any, defs: dict[str, Any], style: NullableStyle, depth: int) -> Any:
    if depth > 32:
        raise ValueError("schema too deep or recursive")
    if isinstance(node, list):
        return [_transform(n, defs, style, depth + 1) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        merged = {**_resolve(node["$ref"], defs), **{k: v for k, v in node.items() if k != "$ref"}}
        return _transform(merged, defs, style, depth + 1)

    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROP_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {
                name: _transform(sub, defs, style, depth + 1) for name, sub in value.items()
            }
        elif key in ("items", "anyOf"):
            result[key] = _transform(value, defs, style, depth + 1)
        else:
            result[key] = value

    if "anyOf" in result:
        result = _collapse_nullable(result, style)

    if result.get("type") == "object" or "properties" in result:
        props = result.get("properties", {})
        result["type"] = "object"
        result["properties"] = props
        result["required"] = list(props.keys())
        result["additionalProperties"] = False
    return result


def _collapse_nullable(node: dict[str, Any], style: NullableStyle) -> dict[str, Any]:
    variants = node["anyOf"]
    non_null = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
    has_null = len(non_null) != len(variants)
    if not has_null or len(non_null) != 1:
        return node
    inner = dict(non_null[0])
    description = node.get("description")
    if style == "any_of":
        out: dict[str, Any] = {"anyOf": [inner, {"type": "null"}]}
        if description:
            out["description"] = description
        return out
    inner_type = inner.get("type")
    if isinstance(inner_type, str):
        inner["type"] = [inner_type, "null"]
        if "enum" in inner:
            inner["enum"] = [*inner["enum"], None]
        if description:
            inner["description"] = description
        return inner
    return node
