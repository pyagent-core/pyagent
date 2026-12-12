from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.shape import (
    MAX_DEPTH,
    output_shape,
    schema_keyword_problems,
    shape_problems,
)


def test_shapes_hold_types_and_keys_but_never_values() -> None:
    shape = output_shape({"name": "secret-name", "n": 3, "ok": True, "x": None, "r": 1.5})
    assert shape == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "n": {"type": "integer"},
            "ok": {"type": "boolean"},
            "x": {"type": "null"},
            "r": {"type": "number"},
        },
    }
    assert "secret-name" not in repr(shape)


def test_integral_floats_are_integers_like_canonical_json() -> None:
    assert output_shape(2.0) == output_shape(2)


def test_array_shapes_merge_identical_elements_in_a_stable_order() -> None:
    assert output_shape([]) == {"type": "array"}
    assert output_shape(["a", "b"]) == {"type": "array", "items": {"type": "string"}}
    mixed = output_shape([1, "a"])
    assert mixed == output_shape(["a", 1])
    assert len(mixed["items"]["anyOf"]) == 2


@pytest.mark.parametrize(
    ("value", "error"),
    [(float("nan"), ValueError), ({1: "a"}, TypeError), (object(), TypeError), (b"x", TypeError)],
)
def test_non_json_output_is_rejected(value: Any, error: type[Exception]) -> None:
    with pytest.raises(error):
        output_shape(value)


def test_absurdly_deep_output_is_rejected() -> None:
    value: Any = "x"
    for _ in range(MAX_DEPTH + 2):
        value = [value]
    with pytest.raises(ValueError, match="deeper"):
        output_shape(value)


@pytest.mark.parametrize(
    ("output", "schema", "ok"),
    [
        ("text", {"type": "string"}, True),
        (3, {"type": "string"}, False),
        (3, {"type": "number"}, True),
        (3.5, {"type": "integer"}, False),
        (None, {"type": ["string", "null"]}, True),
        ({"a": 1}, {"type": "object", "required": ["a"]}, True),
        ({"a": 1}, {"type": "object", "required": ["b"]}, False),
        ({"a": 1}, {"properties": {"a": {"type": "string"}}}, False),
        ({"a": 1, "z": 2}, {"properties": {"a": {}}, "additionalProperties": False}, False),
        ({"a": 1}, {"properties": {"a": {}}, "additionalProperties": False}, True),
        (["a", "b"], {"type": "array", "items": {"type": "string"}}, True),
        (["a", 1], {"type": "array", "items": {"type": "string"}}, False),
        ([], {"type": "array", "items": {"type": "string"}}, True),
        ({"a": [{"b": 1}]}, {"properties": {"a": {"items": {"required": ["b"]}}}}, True),
    ],
)
def test_shape_problems(output: Any, schema: dict[str, Any], ok: bool) -> None:
    assert (shape_problems(output_shape(output), schema) == []) is ok


def test_problems_say_where() -> None:
    problems = shape_problems(
        output_shape({"a": {"b": 1}}),
        {"properties": {"a": {"properties": {"b": {"type": "string"}}}}},
    )
    assert problems == ["$.a.b: expected string, found integer"]


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]},
        {"items": {"type": "string"}, "additionalProperties": False},
    ],
)
def test_supported_schemas(schema: dict[str, Any]) -> None:
    assert schema_keyword_problems(schema) == []


@pytest.mark.parametrize(
    ("schema", "fragment"),
    [
        ({"enum": [1]}, "'enum' is not supported"),
        ({"type": "str"}, "unknown type"),
        ({"type": 3}, "must be a string or a list"),
        ({"properties": {"a": {"pattern": "x"}}}, "properties.a"),
        ({"items": {"minimum": 1}}, "items"),
        ({"required": "a"}, "list of strings"),
        ({"additionalProperties": {}}, "true or false"),
        ({"properties": []}, "must be an object"),
        ("string", "must be an object"),
    ],
)
def test_unsupported_schemas_say_why(schema: Any, fragment: str) -> None:
    assert any(fragment in p for p in schema_keyword_problems(schema))
