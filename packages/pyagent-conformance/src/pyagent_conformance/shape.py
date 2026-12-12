"""Structural shape of an output: its types and keys, never its values.

A shape can be stored in evidence and compared across runtimes without
exposing what the model said. ``shape_problems`` checks one against the small
subset of JSON Schema that describes structure.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from pyagent_conformance.hashing import canonical_json

MAX_DEPTH = 64

#: JSON Schema keywords ``shape_problems`` understands. Others are rejected
#: up front rather than ignored, so a schema never silently checks less than
#: it says.
SUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {"type", "properties", "required", "items", "additionalProperties", "title", "description"}
)
_TYPES = frozenset({"string", "integer", "number", "boolean", "null", "object", "array"})


def output_shape(value: Any, _depth: int = 0) -> dict[str, Any]:
    """The shape of ``value`` as JSON-compatible data."""
    if _depth > MAX_DEPTH:
        raise ValueError(f"output is nested deeper than {MAX_DEPTH} levels")
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("output contains NaN or infinity")
        return {"type": "integer" if value.is_integer() else "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("output has a non-string key")
        return {
            "type": "object",
            "properties": {key: output_shape(item, _depth + 1) for key, item in value.items()},
        }
    if isinstance(value, (list, tuple)):
        distinct = {
            canonical_json(shape): shape for shape in (output_shape(i, _depth + 1) for i in value)
        }
        if not distinct:
            return {"type": "array"}
        shapes = [distinct[key] for key in sorted(distinct)]
        return {"type": "array", "items": shapes[0] if len(shapes) == 1 else {"anyOf": shapes}}
    raise TypeError(f"output contains a {type(value).__name__}, which is not JSON")


def schema_keyword_problems(schema: Any, path: str = "schema") -> list[str]:
    """Reasons ``schema`` cannot be checked structurally; empty means it can."""
    if not isinstance(schema, dict):
        return [f"{path}: must be an object"]
    problems = [
        f"{path}: keyword {key!r} is not supported (only structure is checked: "
        f"{', '.join(sorted(SUPPORTED_SCHEMA_KEYWORDS))})"
        for key in sorted(set(schema) - SUPPORTED_SCHEMA_KEYWORDS)
    ]
    declared = schema.get("type")
    if isinstance(declared, (str, list)):
        for name in [declared] if isinstance(declared, str) else declared:
            if name not in _TYPES:
                problems.append(f"{path}.type: unknown type {name!r}")
    elif declared is not None:
        problems.append(f"{path}.type: must be a string or a list of strings")
    properties = schema.get("properties", {})
    if isinstance(properties, dict):
        for name, sub in properties.items():
            problems += schema_keyword_problems(sub, f"{path}.properties.{name}")
    else:
        problems.append(f"{path}.properties: must be an object")
    if "items" in schema:
        problems += schema_keyword_problems(schema["items"], f"{path}.items")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        problems.append(f"{path}.required: must be a list of strings")
    extra = schema.get("additionalProperties", True)
    if not isinstance(extra, bool):
        problems.append(f"{path}.additionalProperties: must be true or false")
    return problems


def shape_problems(shape: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Ways ``shape`` fails ``schema``; empty means it conforms."""
    if isinstance(shape, dict) and "anyOf" in shape:
        return [
            p for alternative in shape["anyOf"] for p in shape_problems(alternative, schema, path)
        ]
    problems: list[str] = []
    kind = shape.get("type") if isinstance(shape, dict) else None
    declared = schema.get("type")
    if declared is not None:
        allowed = {declared} if isinstance(declared, str) else set(declared)
        if kind == "integer" and "number" in allowed:
            allowed.add("integer")
        if kind not in allowed:
            return [f"{path}: expected {' or '.join(sorted(allowed))}, found {kind}"]
    if kind == "object":
        properties = shape.get("properties", {})
        for name in schema.get("required", []):
            if name not in properties:
                problems.append(f"{path}.{name}: required but missing")
        declared_properties = schema.get("properties", {})
        for name, sub in declared_properties.items():
            if name in properties:
                problems += shape_problems(properties[name], sub, f"{path}.{name}")
        if schema.get("additionalProperties", True) is False:
            problems += [
                f"{path}.{n}: not allowed"
                for n in sorted(set(properties) - set(declared_properties))
            ]
    if kind == "array" and "items" in schema and "items" in shape:
        problems += shape_problems(shape["items"], schema["items"], f"{path}[]")
    return problems
