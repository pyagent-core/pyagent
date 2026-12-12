"""What every assertion shares: the evaluation context and result helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, get_args

from pyagent_conformance.assertions.registry import HANDLERS, Registration
from pyagent_conformance.comparison.event_graph import EventGraph
from pyagent_conformance.models import AssertionResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pyagent_conformance.models import EvidenceBundle, EvidenceCategory
    from pyagent_conformance.models.scenario import ConformanceScenario


class Verdict(NamedTuple):
    """What one check concluded about one adapter."""

    status: Literal["pass", "fail", "warn"]
    message: str
    expected: Any = None
    observed: Any = None
    events: tuple[str, ...] = ()


def ok(
    message: str,
    *,
    expected: Any = None,
    observed: Any = None,
    events: tuple[str, ...] = (),
) -> Verdict:
    return Verdict("pass", message, expected, observed, events)


def bad(
    message: str,
    *,
    expected: Any = None,
    observed: Any = None,
    events: tuple[str, ...] = (),
) -> Verdict:
    return Verdict("fail", message, expected, observed, events)


@dataclass(frozen=True)
class AdapterView:
    adapter: str
    bundle: EvidenceBundle
    graph: EventGraph


@dataclass
class EvaluationContext:
    """The scenario and one evidence bundle per adapter."""

    scenario: ConformanceScenario
    bundles: Mapping[str, EvidenceBundle]
    _graphs: dict[str, EventGraph] = field(default_factory=dict, repr=False)

    def views(self) -> list[AdapterView]:
        """One view per adapter, in name order."""
        views = []
        for name in sorted(self.bundles):
            if name not in self._graphs:
                self._graphs[name] = EventGraph(self.bundles[name].events)
            views.append(AdapterView(name, self.bundles[name], self._graphs[name]))
        return views


def unsupported(code: str, adapter: str, allow: bool, what: str) -> AssertionResult:
    """Evidence this runtime cannot provide is a failure unless the scenario allows it."""
    return AssertionResult(
        code=code,
        status="skip" if allow else "fail",
        message=f"{adapter} did not provide the evidence needed: {what}",
        adapter_name=adapter,
        unsupported=True,
    )


def _json_value(value: Any) -> Any:
    """Tuples and sets become lists, so handlers may report whatever they hold."""
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_value(v) for v in value), key=repr)
    return value


def result(code: str, adapter: str, verdict: Verdict) -> AssertionResult:
    return AssertionResult(
        code=code,
        status=verdict.status,
        message=verdict.message,
        expected=_json_value(verdict.expected),
        observed=_json_value(verdict.observed),
        evidence_event_ids=verdict.events,
        adapter_name=adapter,
    )


def spec_type_name(spec_type: type) -> str:
    """The ``type`` literal a scenario uses for this assertion."""
    fields = spec_type.model_fields  # type: ignore[attr-defined]
    return str(get_args(fields["type"].annotation)[0])


def per_adapter(
    spec_type: type,
    code: str,
    *,
    needs: Callable[[Any], tuple[EvidenceCategory, ...]] | None = None,
    requires: Callable[[Any, AdapterView], str | None] | None = None,
) -> Callable[[Callable[[Any, AdapterView], Verdict]], Callable[[Any, AdapterView], Verdict]]:
    """Register a check that judges each adapter's evidence on its own.

    ``needs`` names evidence categories the probe must have observed;
    ``requires`` returns a reason when other needed evidence is missing.
    Either one makes the result "unsupported" rather than letting it pass.
    """

    def decorate(
        check: Callable[[Any, AdapterView], Verdict],
    ) -> Callable[[Any, AdapterView], Verdict]:
        def handler(spec: Any, ctx: EvaluationContext) -> list[AssertionResult]:
            results = []
            for view in ctx.views():
                missing = [
                    c for c in (needs(spec) if needs else ()) if c in view.bundle.unavailable
                ]
                reason = None if missing else (requires(spec, view) if requires else None)
                if missing or reason:
                    what = ", ".join(sorted(str(c) for c in missing)) or str(reason)
                    results.append(unsupported(code, view.adapter, spec.allow_unsupported, what))
                else:
                    results.append(result(code, view.adapter, check(spec, view)))
            return results

        HANDLERS[spec_type_name(spec_type)] = Registration(code, handler)
        return check

    return decorate
