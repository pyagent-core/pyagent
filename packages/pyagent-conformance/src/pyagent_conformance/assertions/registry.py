"""Which assertion implements which scenario ``type``, and how a scenario is evaluated."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from pyagent_conformance.models import AssertionResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pyagent_conformance.models import EvidenceBundle
    from pyagent_conformance.models.scenario import ConformanceScenario


class Registration(NamedTuple):
    code: str
    handler: Callable[[Any, Any], list[AssertionResult]]


HANDLERS: dict[str, Registration] = {}


def assertion_codes() -> dict[str, str]:
    """Scenario assertion type -> stable result code."""
    return {name: reg.code for name, reg in sorted(HANDLERS.items())}


def evaluate_scenario(
    scenario: ConformanceScenario, bundles: Mapping[str, EvidenceBundle]
) -> tuple[AssertionResult, ...]:
    """Judge every adapter's evidence against every assertion in the scenario.

    An assertion that raises becomes an ``error`` result; it never hides the
    others and never counts as a pass or a skip.
    """
    from pyagent_conformance.assertions.base import EvaluationContext

    context = EvaluationContext(scenario, bundles)
    results: list[AssertionResult] = []
    for spec in scenario.assertions:
        registration = HANDLERS[spec.type]
        try:
            results.extend(registration.handler(spec, context))
        except Exception as exc:
            results.extend(
                AssertionResult(
                    code=registration.code,
                    status="error",
                    message=f"{spec.type} could not be evaluated: {type(exc).__name__}: {exc}",
                    adapter_name=name,
                )
                for name in sorted(bundles)
            )
    return tuple(results)
