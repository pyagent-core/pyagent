"""The generic probe: what it records, what it refuses to claim, and how it fails."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import fakes
import pytest
from pyagent_blueprint.adapter import Capability

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import EventKind, EvidenceCategory
from pyagent_conformance.probes import GenericProbe, ProbeError, ProbeOptions

if TYPE_CHECKING:
    from pyagent_blueprint.adapter import RuntimeAdapter

K = EventKind
RUN = {"type": "run_terminal_state", "expected": "completed"}
ISOLATION = {"type": "no_state_leakage", "repeat_count": 3, "allow_unsupported": True}


async def observe(
    cls: type[RuntimeAdapter], loaded: Any, *, timeout: float = 5.0, **kwargs: Any
) -> Any:
    probe = GenericProbe(cls.name, cls)
    return await probe.observe(loaded, ProbeOptions(timeout=timeout, **kwargs))


def kinds(bundle: Any) -> list[str]:
    return [e.kind.value for e in bundle.events]


def causes(bundle: Any) -> dict[str, list[str]]:
    by_id = {e.event_id: e for e in bundle.events}
    return {e.kind.value: [by_id[c].kind.value for c in e.caused_by] for e in bundle.events}


def observation(bundle: Any) -> Any:
    return next(a.content for a in bundle.attachments if a.name == "adapter/observation")


class TestEventfulAdapter:
    async def test_records_the_run_the_adapter_reported(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN))
        assert kinds(bundle) == [
            "run.started",
            "workflow.started",
            "agent.started",
            "agent.completed",
            "workflow.completed",
            "run.completed",
        ]
        assert bundle.result_digest == digest("an answer")
        assert bundle.output_shape == {"type": "string"}
        assert not bundle.compile_diagnostics

    async def test_causality_is_structural_and_labelled_derived(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN))
        assert causes(bundle) == {
            "run.started": [],
            "workflow.started": ["run.started"],
            "agent.started": ["workflow.started"],
            "agent.completed": ["agent.started"],
            "workflow.completed": ["agent.completed"],
            "run.completed": ["workflow.completed"],
        }
        assert [e.evidence.derived for e in bundle.events] == [False] + [True] * 5
        assert {e.evidence.source for e in bundle.events} == {"probe", "adapter_event"}

    async def test_no_order_is_claimed_between_agents(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulTwoAgents, write_scenario(RUN))
        starts = [e for e in bundle.events if e.kind is K.AGENT_STARTED]
        done = [e for e in bundle.events if e.kind is K.AGENT_COMPLETED]
        workflow_start = next(e for e in bundle.events if e.kind is K.WORKFLOW_STARTED)
        assert [e.caused_by for e in starts] == [(workflow_start.event_id,)] * 2
        workflow_end = next(e for e in bundle.events if e.kind is K.WORKFLOW_COMPLETED)
        assert set(workflow_end.caused_by) == {e.event_id for e in done}

    async def test_what_it_cannot_see_is_marked_unavailable(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN))
        assert set(bundle.unavailable) == {
            EvidenceCategory.AUTHORITY,
            EvidenceCategory.EFFECTS,
            EvidenceCategory.RECOVERY,
            EvidenceCategory.STATE,
            EvidenceCategory.USAGE,
        }
        assert observation(bundle)["runtime_events"] is True

    async def test_scripted_model_gives_the_scripted_answer(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, model={"type": "scripted", "responses": ["scripted"]})
        bundle = await observe(fakes.Eventful, loaded)
        assert bundle.result_digest == digest("scripted")

    async def test_a_failing_agent_ends_the_run_failed(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulFailing, write_scenario(RUN))
        assert kinds(bundle)[-2:] == ["agent.failed", "run.failed"]
        failed = bundle.events[-1]
        assert failed.error.category == "RuntimeError"
        assert bundle.result_digest is None
        assert bundle.output_shape is None
        assert set(failed.caused_by) == {bundle.events[-2].event_id}

    async def test_events_of_unknown_types_are_counted_not_recorded(
        self, write_scenario: Any
    ) -> None:
        bundle = await observe(fakes.EventfulUnknownEvents, write_scenario(RUN))
        assert "vendor.custom" not in kinds(bundle)
        assert observation(bundle)["unmapped_event_types"] == ["vendor.custom"]

    async def test_a_silent_adapter_that_declares_events_is_noted(
        self, write_scenario: Any
    ) -> None:
        bundle = await observe(fakes.EventfulSilent, write_scenario(RUN))
        assert kinds(bundle) == ["run.started", "run.completed"]
        assert (
            "the adapter declares RUNTIME_EVENTS but reported no events"
            in (observation(bundle)["problems"])
        )
        assert EvidenceCategory.AGENTS not in bundle.unavailable

    async def test_a_workflow_that_never_ends_is_noted(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulNoTerminal, write_scenario(RUN))
        assert "workflow.completed" not in kinds(bundle)
        assert any("never followed" in p for p in observation(bundle)["problems"])

    async def test_an_agent_that_never_finishes_is_noted(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulNeverFinishesAnAgent, write_scenario(RUN))
        assert "agent.completed" not in kinds(bundle)
        assert any("agents never finished" in p for p in observation(bundle)["problems"])

    async def test_malformed_events_never_crash_the_probe(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulBadEvents, write_scenario(RUN))
        problems = " | ".join(observation(bundle)["problems"])
        for expected in (
            "workflow.completed without workflow.started",
            "more than one workflow.started",
            "finished without starting",
            "started twice without finishing",
            "more than one workflow terminal event",
            "state that is not valid",
        ):
            assert expected in problems
        # A nameless agent event cannot be attributed to anyone.
        assert "agent.started" in observation(bundle)["unmapped_event_types"]
        assert bundle.events[-1].kind is K.RUN_COMPLETED

    async def test_failed_agent_without_a_category_is_unknown(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulBadEvents, write_scenario(RUN))
        failed = next(e for e in bundle.events if e.kind is K.AGENT_FAILED)
        assert failed.error.category == "unknown"

    async def test_identical_runs_have_identical_digests(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN)
        first = await observe(fakes.EventfulTwoAgents, loaded)
        second = await observe(fakes.EventfulTwoAgents, loaded)
        assert first.canonical_digest == second.canonical_digest


class TestQuietAdapter:
    async def test_only_the_run_and_the_compiled_intent_are_recorded(
        self, write_scenario: Any
    ) -> None:
        bundle = await observe(fakes.Quiet, write_scenario(RUN))
        assert kinds(bundle) == [
            "run.started",
            "workflow.started",
            "workflow.completed",
            "run.completed",
        ]
        intent = bundle.events[1].intent
        assert (intent.pattern, intent.agents) == ("single", ())
        assert bundle.events[1].evidence.source == "probe"
        assert EvidenceCategory.AGENTS in bundle.unavailable
        assert observation(bundle)["runtime_events"] is False
        assert bundle.result_digest == digest("quiet answer")

    async def test_failure_is_recorded_with_its_category_only(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.QuietFailing, write_scenario(RUN))
        assert kinds(bundle) == ["run.started", "workflow.started", "run.failed"]
        assert bundle.events[-1].error.category == "ValueError"
        assert set(bundle.events[-1].caused_by) == {bundle.events[1].event_id}

    async def test_an_output_that_is_not_json_is_left_out_and_noted(
        self, write_scenario: Any
    ) -> None:
        bundle = await observe(fakes.QuietNotJson, write_scenario(RUN))
        assert bundle.result_digest is None
        assert bundle.output_shape is None
        assert kinds(bundle)[-1] == "run.completed"
        assert any("not JSON-compatible" in p for p in observation(bundle)["problems"])

    async def test_compile_failure_is_a_failed_run(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.QuietCompileFails, write_scenario(RUN))
        assert kinds(bundle) == ["run.started", "run.failed"]
        assert bundle.events[-1].error.category == "RuntimeError"
        assert EvidenceCategory.INTENT in bundle.unavailable

    async def test_unknown_workflow_is_a_failed_run(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Quiet, write_scenario(RUN, workflow="missing"))
        assert kinds(bundle) == ["run.started", "run.failed"]
        assert bundle.events[-1].error.category == "UnknownWorkflowError"

    async def test_a_hung_run_is_ended_by_the_timeout(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.QuietSlow, write_scenario(RUN), timeout=0.05)
        assert kinds(bundle)[-1] == "run.failed"
        assert bundle.events[-1].error.category == "TimeoutError"

    async def test_cancellation_is_recorded_and_propagates(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN)
        probe = GenericProbe(fakes.QuietCancelled.name, fakes.QuietCancelled)
        with pytest.raises(asyncio.CancelledError):
            await probe.observe(loaded, ProbeOptions())

    async def test_compile_diagnostics_are_recorded(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.QuietWithDiagnostics, write_scenario(RUN))
        assert [(d.code, d.path) for d in bundle.compile_diagnostics] == [
            ("RECOVERY_UNSUPPORTED", "workflows.main.recovery")
        ]


class TestRepeatedRuns:
    async def test_the_workflow_runs_as_often_as_isolation_needs(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN, ISOLATION))
        assert len({e.run.run_id for e in bundle.events}) == 3
        assert kinds(bundle).count("run.completed") == 3
        results = next(a.content for a in bundle.attachments if a.name == "runs/results")
        assert results == [digest("an answer")] * 3

    async def test_runs_do_not_reference_each_other(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN, ISOLATION))
        runs = {e.event_id: e.run.run_id for e in bundle.events}
        for event in bundle.events:
            assert all(runs[c] == event.run.run_id for c in event.caused_by)

    async def test_one_run_when_nothing_asks_for_more(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.Eventful, write_scenario(RUN))
        assert len({e.run.run_id for e in bundle.events}) == 1
        assert not any(a.name == "runs/results" for a in bundle.attachments)

    async def test_outputs_that_are_not_json_are_not_digested(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.QuietNotJson, write_scenario(RUN, ISOLATION))
        results = next(a.content for a in bundle.attachments if a.name == "runs/results")
        assert results == [None, None, None]

    async def test_reported_state_makes_isolation_judgeable(self, write_scenario: Any) -> None:
        bundle = await observe(fakes.EventfulIsolated, write_scenario(RUN, ISOLATION))
        assert EvidenceCategory.STATE not in bundle.unavailable


class TestUnsupported:
    def reason(self, cls: type[RuntimeAdapter], loaded: Any) -> str | None:
        return GenericProbe(cls.name, cls).unsupported_reason(loaded)

    def test_a_supported_adapter_has_no_reason(self, write_scenario: Any) -> None:
        assert self.reason(fakes.Eventful, write_scenario(RUN)) is None

    def test_a_scripted_model_needs_the_capability(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, model={"type": "scripted", "responses": ["x"]})
        assert "SCRIPTED_MODEL" in (self.reason(fakes.Quiet, loaded) or "")
        assert self.reason(fakes.Eventful, loaded) is None

    def test_a_pattern_outside_the_adapters_vocabulary(self, write_scenario: Any) -> None:
        class OnlyPipelines(fakes.Quiet):
            name = "only_pipelines"

            def supported_patterns(self) -> list[str]:
                return ["pipeline"]

        assert "'single' pattern" in (self.reason(OnlyPipelines, write_scenario(RUN)) or "")

    def test_an_unknown_workflow_is_left_to_the_adapter(self, write_scenario: Any) -> None:
        class OnlyPipelines(fakes.Quiet):
            name = "only_pipelines"

            def supported_patterns(self) -> list[str]:
                return ["pipeline"]

        assert self.reason(OnlyPipelines, write_scenario(RUN, workflow="missing")) is None

    def test_an_adapter_that_is_not_installed(self, write_scenario: Any) -> None:
        reason = GenericProbe("no_such_adapter").unsupported_reason(write_scenario(RUN))
        assert reason == "no adapter named 'no_such_adapter' is installed"

    def test_an_adapter_that_cannot_be_created(self, write_scenario: Any) -> None:
        def broken() -> RuntimeAdapter:
            raise OSError("boom")

        reason = GenericProbe("broken", broken).unsupported_reason(write_scenario(RUN))
        assert reason == "the adapter could not be created: OSError"

    def test_a_blueprint_that_cannot_be_loaded(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, blueprint="api_version: nope\n")
        assert "could not be loaded" in (self.reason(fakes.Quiet, loaded) or "")

    def test_a_scenario_with_no_blueprint_file(self, make_scenario: Any) -> None:
        from pyagent_conformance.loader import LoadedScenario

        loaded = LoadedScenario(make_scenario(RUN, mode="blueprint"))
        assert self.reason(fakes.Quiet, loaded) == "the scenario has no blueprint file to run"

    async def test_observing_what_cannot_run_raises_a_probe_error(
        self, write_scenario: Any
    ) -> None:
        with pytest.raises(ProbeError, match="is installed"):
            await GenericProbe("no_such_adapter").observe(write_scenario(RUN), ProbeOptions())


class TestAdapterIdentity:
    def test_an_adapter_is_created_once_per_probe(self, write_scenario: Any) -> None:
        probe = GenericProbe(fakes.Eventful.name, fakes.Eventful)
        assert probe.adapter() is probe.adapter()

    def test_the_version_comes_from_the_installed_distribution(self) -> None:
        from pyagent_blueprint.adapters.reference.single_agent import SingleAgentAdapter

        from pyagent_conformance.probes.generic import distribution_version

        assert distribution_version(SingleAgentAdapter) is not None
        assert distribution_version(fakes.Quiet) is None

    def test_versions_of_missing_packages_are_left_out(self) -> None:
        from pyagent_conformance.probes.generic import installed_versions

        versions = installed_versions("pyagent-conformance", "no-such-distribution-anywhere")
        assert set(versions) == {"pyagent-conformance"}

    def test_capabilities_are_what_the_adapter_declares(self) -> None:
        assert fakes.Eventful.capabilities & Capability.RUNTIME_EVENTS
        assert not fakes.Quiet.capabilities & Capability.RUNTIME_EVENTS
