"""The probe that works for any ``RuntimeAdapter``, and claims only what it can see.

It compiles the blueprint, runs the workflow through ``call_run`` and records
the run's start and end itself. If the adapter declares ``RUNTIME_EVENTS`` it
also records the agent and workflow events the adapter reports. Everything else
(authority, effects, recovery, state, usage) is marked unavailable rather than
guessed, and no internal event is ever made up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from importlib import metadata
from typing import TYPE_CHECKING, Any

from pyagent_blueprint.adapter import (
    EVENT_SINK_KWARG,
    AdapterExecutionContext,
    AdapterRegistry,
    Capability,
    RuntimeAdapter,
    accepted_observation_arguments,
    call_run,
)
from pyagent_blueprint.ir import BlueprintIR
from pyagent_blueprint.loader import BlueprintLoadError, load_blueprint

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    DiagnosticEvidence,
    ErrorRecord,
    EventKind,
    EvidenceAttachment,
    EvidenceBundle,
    EvidenceCategory,
    IntentRecord,
)
from pyagent_conformance.models.scenario import BlueprintSubject, NoStateLeakage
from pyagent_conformance.probes.base import ProbeError, ProbeOptions, RuntimeProbe
from pyagent_conformance.probes.mapping import AdapterEventObserver
from pyagent_conformance.runtime.context import current_environment
from pyagent_conformance.runtime.recorder import EvidenceRecorder
from pyagent_conformance.shape import output_shape

if TYPE_CHECKING:
    from pyagent_blueprint.adapter import CompiledArtifact

    from pyagent_conformance.loader import LoadedScenario
    from pyagent_conformance.models import ControlEvent
    from pyagent_conformance.models.scenario import ConformanceScenario

AdapterFactory = Callable[[], RuntimeAdapter]

OBSERVATION_ATTACHMENT = "adapter/observation"
RESULTS_ATTACHMENT = "runs/results"


def installed_versions(*names: str) -> dict[str, str]:
    versions = {}
    for name in names:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return versions


def distribution_version(cls: type) -> str | None:
    """The version of the installed distribution that provides ``cls``, if it can be found."""
    top = cls.__module__.split(".")[0]
    # An editable install has no top-level mapping, so also try the usual spelling.
    candidates = [*metadata.packages_distributions().get(top, ()), top.replace("_", "-")]
    for name in candidates:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return None


def repeat_count(scenario: ConformanceScenario) -> int:
    """How many times the workflow must run: enough for the most demanding assertion."""
    counts = [a.repeat_count for a in scenario.assertions if isinstance(a, NoStateLeakage)]
    return max(counts, default=1)


class GenericProbe(RuntimeProbe):
    """Observes a ``RuntimeAdapter`` through the blueprint observation boundary."""

    def __init__(self, adapter_name: str, factory: AdapterFactory | None = None) -> None:
        self.adapter_name = adapter_name
        self._factory = factory
        self._adapter: RuntimeAdapter | None = None

    def adapter(self) -> RuntimeAdapter:
        """The adapter under test. One instance serves every run, as it would in use."""
        if self._adapter is None:
            if self._factory is not None:
                self._adapter = self._factory()
            else:
                try:
                    cls = AdapterRegistry.get(self.adapter_name)
                except KeyError:
                    raise ProbeError(
                        f"no adapter named {self.adapter_name!r} is installed"
                    ) from None
                self._adapter = cls()
            self.adapter_version = distribution_version(type(self._adapter))
        return self._adapter

    def _prepare(self, loaded: LoadedScenario) -> tuple[RuntimeAdapter, BlueprintIR, str]:
        subject = loaded.scenario.subject
        if not isinstance(subject, BlueprintSubject) or loaded.blueprint_path is None:
            raise ProbeError("the scenario has no blueprint file to run")
        try:
            adapter = self.adapter()
        except ProbeError:
            raise
        except Exception as exc:
            raise ProbeError(f"the adapter could not be created: {type(exc).__name__}") from None
        try:
            ir = BlueprintIR.from_spec(load_blueprint(loaded.blueprint_path))
        except BlueprintLoadError as exc:
            raise ProbeError(f"the blueprint could not be loaded: {exc}") from None
        workflow = ir.workflows.get(subject.workflow)
        return adapter, ir, workflow.pattern if workflow else "unknown"

    def runs_agents_in_order(self, pattern: str) -> bool:
        """Whether this runtime runs a workflow's agents one after another, in the order listed.

        Only a probe that knows this from the runtime's own design should say so:
        the answer lets a later agent be recorded as caused by an earlier one.
        """
        return False

    def unsupported_reason(self, loaded: LoadedScenario) -> str | None:
        try:
            adapter, ir, pattern = self._prepare(loaded)
        except ProbeError as exc:
            return str(exc)
        if loaded.scenario.determinism.model and not (
            adapter.capabilities & Capability.SCRIPTED_MODEL
        ):
            return "the scenario needs a scripted model and the adapter does not declare SCRIPTED_MODEL"
        known = adapter.supported_patterns()
        if known and subject_workflow(loaded) in ir.workflows and pattern not in known:
            return f"the adapter does not support the {pattern!r} pattern"
        return None

    async def observe(self, loaded: LoadedScenario, options: ProbeOptions) -> EvidenceBundle:
        scenario = loaded.scenario
        adapter, ir, default_pattern = self._prepare(loaded)
        workflow = subject_workflow(loaded)
        assert isinstance(scenario.subject, BlueprintSubject)
        recorder = EvidenceRecorder(
            None,
            scenario_id=scenario.metadata.id,
            adapter_name=self.adapter_name,
            adapter_version=self.adapter_version,
            workflow=workflow,
        )
        observable = bool(
            adapter.capabilities & Capability.RUNTIME_EVENTS
        ) and EVENT_SINK_KWARG in accepted_observation_arguments(adapter)
        model = scenario.determinism.model
        context = AdapterExecutionContext(
            model_script=model.responses if model else None,
            repeat_last=model.repeat_last if model else False,
            seed=scenario.determinism.seed,
        )

        compiled: CompiledArtifact | None = None
        compile_error: Exception | None = None
        try:
            compiled = adapter.compile(ir)
        except Exception as exc:
            compile_error = exc

        notes = _Notes()
        results: list[Any] = []
        for index in range(1, 1 + (1 if compiled is None else repeat_count(scenario))):
            if index > 1:
                recorder.begin_run(index)
            pattern = (compiled.intent.get(workflow) if compiled else None) or default_pattern
            output = await self._run_once(
                adapter,
                compiled,
                compile_error,
                workflow,
                scenario.subject.input,
                context,
                recorder,
                options,
                observable,
                pattern,
                notes,
            )
            results.append(output)

        first = results[0]
        result_digest = None
        shape = None
        if first is not _NO_OUTPUT:
            try:
                result_digest, shape = digest(first), output_shape(first)
            except (TypeError, ValueError):
                notes.problems.add("the output is not JSON-compatible, so it was not recorded")
        attachments = [_observation_attachment(observable, adapter, notes)]
        if len(results) > 1:
            attachments.append(_results_attachment(results))

        unavailable = {
            EvidenceCategory.AUTHORITY,
            EvidenceCategory.EFFECTS,
            EvidenceCategory.RECOVERY,
            EvidenceCategory.USAGE,
        }
        if not observable:
            unavailable.add(EvidenceCategory.AGENTS)
        if not notes.saw_state:
            unavailable.add(EvidenceCategory.STATE)
        if not notes.saw_intent:
            unavailable.add(EvidenceCategory.INTENT)
        return EvidenceBundle.seal(
            scenario_id=scenario.metadata.id,
            adapter_name=self.adapter_name,
            adapter_version=self.adapter_version,
            environment=current_environment(
                installed_versions("pyagent-blueprint", "pyagent-conformance")
            ),
            events=recorder.events,
            result_digest=result_digest,
            output_shape=shape,
            compile_diagnostics=tuple(
                DiagnosticEvidence(code=d.code.code, path=d.path, detail=d.detail)
                for d in (compiled.diagnostics if compiled else ())
            ),
            unavailable=tuple(sorted(unavailable)),
            attachments=tuple(attachments),
        )

    async def _run_once(
        self,
        adapter: RuntimeAdapter,
        compiled: CompiledArtifact | None,
        compile_error: Exception | None,
        workflow: str,
        input_: str,
        context: AdapterExecutionContext,
        recorder: EvidenceRecorder,
        options: ProbeOptions,
        observable: bool,
        pattern: str,
        notes: _Notes,
    ) -> Any:
        started = recorder.record(EventKind.RUN_STARTED, source="probe")
        observer = (
            AdapterEventObserver(
                recorder,
                started,
                default_pattern=pattern,
                ordered=self.runs_agents_in_order(pattern),
            )
            if observable
            else None
        )
        tail: list[ControlEvent] = [started]
        probe_workflow: ControlEvent | None = None
        if not observable and compiled is not None and workflow in compiled.intent:
            # The adapter reports no events, so only the intent it compiled is known.
            probe_workflow = recorder.record(
                EventKind.WORKFLOW_STARTED,
                caused_by=[started],
                source="probe",
                derived=True,
                intent=IntentRecord(pattern=pattern),
            )
            tail = [probe_workflow]
            notes.saw_intent = True

        output: Any = _NO_OUTPUT
        try:
            if compiled is None:
                assert compile_error is not None
                raise compile_error
            result = await asyncio.wait_for(
                call_run(adapter, compiled, workflow, input_, event_sink=observer, context=context),
                options.timeout,
            )
            output = result.output
        except asyncio.CancelledError:
            self._finish(recorder, EventKind.RUN_CANCELLED, observer, tail)
            raise
        except Exception as exc:
            self._finish(
                recorder,
                EventKind.RUN_FAILED,
                observer,
                tail,
                error=ErrorRecord(category=type(exc).__name__),
            )
        else:
            if probe_workflow is not None:
                tail = [
                    recorder.record(
                        EventKind.WORKFLOW_COMPLETED,
                        caused_by=[probe_workflow],
                        source="probe",
                        derived=True,
                        intent=IntentRecord(pattern=pattern),
                    )
                ]
            self._finish(recorder, EventKind.RUN_COMPLETED, observer, tail)
        if observer is not None:
            notes.add(observer)
            if not observer.saw_workflow_started:
                notes.problems.add("the adapter declares RUNTIME_EVENTS but reported no events")
        return output

    @staticmethod
    def _finish(
        recorder: EvidenceRecorder,
        kind: EventKind,
        observer: AdapterEventObserver | None,
        tail: list[ControlEvent],
        **fields: Any,
    ) -> None:
        causes = list(observer.leaves) if observer is not None else tail
        recorder.record(kind, caused_by=causes, source="probe", derived=True, **fields)


_NO_OUTPUT: Any = object()


def subject_workflow(loaded: LoadedScenario) -> str:
    subject = loaded.scenario.subject
    return subject.workflow if isinstance(subject, BlueprintSubject) else "main"


class _Notes:
    """What went wrong or went unmapped across every run, kept for the reader."""

    def __init__(self) -> None:
        self.unmapped: set[str] = set()
        self.problems: set[str] = set()
        self.saw_state = False
        self.saw_intent = False

    def add(self, observer: AdapterEventObserver) -> None:
        self.unmapped.update(observer.unmapped)
        self.problems.update(observer.finish())
        self.saw_state = self.saw_state or observer.saw_state
        self.saw_intent = True


def _observation_attachment(
    observable: bool, adapter: RuntimeAdapter, notes: _Notes
) -> EvidenceAttachment:
    content: dict[str, Any] = {
        "runtime_events": observable,
        "declares_runtime_events": bool(adapter.capabilities & Capability.RUNTIME_EVENTS),
        "scripted_model": bool(adapter.capabilities & Capability.SCRIPTED_MODEL),
        "unmapped_event_types": sorted(notes.unmapped),
        "problems": sorted(notes.problems),
    }
    return EvidenceAttachment(
        name=OBSERVATION_ATTACHMENT,
        media_type="application/json",
        content_digest=digest(content),
        content=content,
    )


def _results_attachment(results: list[Any]) -> EvidenceAttachment:
    """One digest per run, so repeated runs can be compared without keeping any output."""
    content: list[Any] = [None if r is _NO_OUTPUT else _safe_digest(r) for r in results]
    return EvidenceAttachment(
        name=RESULTS_ATTACHMENT,
        media_type="application/json",
        content_digest=digest(content),
        content=content,
    )


def _safe_digest(value: Any) -> str | None:
    try:
        return digest(value)
    except (TypeError, ValueError):
        return None
