"""CONF-OUT-001 and CONF-OUT-002: the shape and the exact value of the output."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_conformance.assertions.base import AdapterView, Verdict, bad, ok, per_adapter
from pyagent_conformance.hashing import digest
from pyagent_conformance.models.scenario import OutputSchema, ResultEquals
from pyagent_conformance.shape import shape_problems

if TYPE_CHECKING:
    from typing import Any


def _no_shape(spec: Any, view: AdapterView) -> str | None:
    return "the output's shape was not recorded" if view.bundle.output_shape is None else None


def _no_result(spec: Any, view: AdapterView) -> str | None:
    return "the output's digest was not recorded" if view.bundle.result_digest is None else None


@per_adapter(OutputSchema, "CONF-OUT-001", requires=_no_shape)
def output_schema(spec: OutputSchema, view: AdapterView) -> Verdict:
    problems = shape_problems(view.bundle.output_shape, spec.schema_)
    if problems:
        return bad("; ".join(problems), expected=spec.schema_, observed=view.bundle.output_shape)
    return ok("the output has the declared structure", expected=spec.schema_)


@per_adapter(ResultEquals, "CONF-OUT-002", requires=_no_result)
def result_equals(spec: ResultEquals, view: AdapterView) -> Verdict:
    expected = digest(spec.expected)
    if view.bundle.result_digest != expected:
        return bad(
            "the output differs from the expected value",
            expected=expected,
            observed=view.bundle.result_digest,
        )
    return ok("the output equals the expected value", expected=expected)
