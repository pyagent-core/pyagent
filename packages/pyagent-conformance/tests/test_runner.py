"""Running a scenario end to end: golden examples, broken runtimes, and the report."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any

import fakes
import pytest

from pyagent_conformance.hashing import digest
from pyagent_conformance.loader import load_scenario
from pyagent_conformance.models import ConformanceReport, EvidenceBundle
from pyagent_conformance.probes import GenericProbe, ProbeError, ProbeOptions, RuntimeProbe
from pyagent_conformance.reports import evidence_filename, report_json
from pyagent_conformance.runner import (
    ScenarioRun,
    run_scenario,
    run_scenario_async,
    select_adapters,
)

EXAMPLES = Path(__file__).parent.parent / "examples"
RUN = {"type": "run_terminal_state", "expected": "completed"}
INTENT = {"type": "workflow_intent", "expected_pattern": "single", "expected_agents": ["writer"]}
CHAIN = {
    "type": "causal_chain",
    "required": ["run.started", "workflow.started", "workflow.completed", "run.completed"],
}


def factories(*classes: type) -> dict[str, Any]:
    return {cls.name: cls for cls in classes}


def statuses(run: ScenarioRun, adapter: str) -> dict[str, str]:
    return {a.code: a.status for a in run.report.assertions if a.adapter_name == adapter}


class TestGoldenExamples:
    @pytest.mark.parametrize(
        ("example", "passed", "skipped"),
        [
            ("single-agent-lifecycle", 7, 0),
            ("repeated-run-isolation", 2, 1),
            ("governance-diagnostics", 8, 0),
        ],
    )
    def test_reference_adapters_conform(self, example: str, passed: int, skipped: int) -> None:
        run = run_scenario(load_scenario(EXAMPLES / example / "scenario.yaml"))
        assert run.passed, run.report.assertions
        assert (run.report.summary.passed, run.report.summary.skipped) == (passed, skipped)
        assert not run.errors

    def test_isolation_is_skipped_not_passed_without_state_evidence(self) -> None:
        run = run_scenario(load_scenario(EXAMPLES / "repeated-run-isolation" / "scenario.yaml"))
        skipped = [r for r in run.report.assertions if r.status == "skip"]
        assert [(r.code, r.unsupported) for r in skipped] == [("CONF-ISO-001", True)]

    def test_every_reference_adapter_reports_the_same_governance_diagnostics(self) -> None:
        run = run_scenario(load_scenario(EXAMPLES / "governance-diagnostics" / "scenario.yaml"))
        assert run.report.consensus is not None
        assert run.report.consensus.diagnostic_differences == {}
        codes = {d.code for b in run.bundles.values() for d in b.compile_diagnostics}
        assert {"RECOVERY_UNSUPPORTED", "GUARDRAIL_UNSUPPORTED", "SLA_UNSUPPORTED"} <= codes

    def test_a_runtime_that_runs_fewer_agents_diverges_from_the_others(self) -> None:
        # single_agent honors only the first agent of a pipeline: a real finding.
        run = run_scenario(load_scenario(EXAMPLES / "governance-diagnostics" / "scenario.yaml"))
        pairs = {(c.left, c.right): c for c in run.report.pairwise_comparisons}
        assert pairs[("sequential_chain", "state_machine")].equivalent
        assert not pairs[("sequential_chain", "single_agent")].equivalent

    def test_the_same_scenario_gives_the_same_digests(self) -> None:
        loaded = load_scenario(EXAMPLES / "governance-diagnostics" / "scenario.yaml")
        first, second = run_scenario(loaded), run_scenario(loaded)
        assert {n: b.canonical_digest for n, b in first.bundles.items()} == {
            n: b.canonical_digest for n, b in second.bundles.items()
        }
        assert report_json(first.report) == report_json(second.report)


class TestBrokenRuntimesAreCaught:
    """Each runtime breaks the contract one way, and the matching check must fail."""

    def run(
        self, write_scenario: Any, cls: type, *assertions: dict[str, Any], **kwargs: Any
    ) -> Any:
        loaded = write_scenario(*assertions, adapters=(cls.name,), **kwargs)
        return run_scenario(loaded, adapters=factories(cls))

    def test_a_faithful_runtime_passes_everything(self, write_scenario: Any) -> None:
        run = self.run(write_scenario, fakes.Eventful, RUN, INTENT, CHAIN)
        assert run.passed
        assert run.report.summary.passed == 3

    def test_a_runtime_that_reports_nothing_fails_intent_and_evidence(
        self, write_scenario: Any
    ) -> None:
        required = {"type": "required_evidence", "event_kinds": ["agent.started"]}
        run = self.run(write_scenario, fakes.EventfulSilent, INTENT, required)
        assert statuses(run, "eventful_silent") == {"CONF-INT-001": "fail", "CONF-EVD-001": "fail"}
        assert not run.passed

    def test_a_runtime_that_never_ends_its_workflow_fails_the_causal_chain(
        self, write_scenario: Any
    ) -> None:
        run = self.run(write_scenario, fakes.EventfulNoTerminal, CHAIN)
        assert statuses(run, "eventful_no_terminal") == {"CONF-CAU-002": "fail"}

    def test_a_runtime_that_fails_does_not_reach_completed(self, write_scenario: Any) -> None:
        run = self.run(write_scenario, fakes.EventfulFailing, RUN)
        assert statuses(run, "eventful_failing") == {"CONF-LIF-001": "fail"}

    def test_a_runtime_that_ignores_the_script_gives_the_wrong_answer(
        self, write_scenario: Any
    ) -> None:
        run = self.run(
            write_scenario,
            fakes.EventfulIgnoresScript,
            {"type": "result_equals", "expected": "scripted"},
            model={"type": "scripted", "responses": ["scripted"]},
        )
        assert statuses(run, "eventful_ignores_script") == {"CONF-OUT-002": "fail"}

    def test_a_runtime_whose_output_has_the_wrong_shape(self, write_scenario: Any) -> None:
        run = self.run(
            write_scenario,
            fakes.Eventful,
            {"type": "output_schema", "schema": {"type": "object"}},
        )
        assert statuses(run, "eventful") == {"CONF-OUT-001": "fail"}

    def test_a_runtime_that_leaks_state_between_runs_is_caught(self, write_scenario: Any) -> None:
        isolation = {"type": "no_state_leakage", "repeat_count": 3}
        leaking = self.run(write_scenario, fakes.EventfulLeaking, isolation)
        assert statuses(leaking, "eventful_leaking") == {"CONF-ISO-001": "fail"}
        isolated = self.run(write_scenario, fakes.EventfulIsolated, isolation)
        assert statuses(isolated, "eventful_isolated") == {"CONF-ISO-001": "pass"}

    def test_a_runtime_that_cannot_show_isolation_fails_unless_allowed(
        self, write_scenario: Any
    ) -> None:
        strict = self.run(
            write_scenario, fakes.Eventful, {"type": "no_state_leakage", "repeat_count": 2}
        )
        assert statuses(strict, "eventful") == {"CONF-ISO-001": "fail"}
        lenient = self.run(
            write_scenario,
            fakes.Eventful,
            {"type": "no_state_leakage", "repeat_count": 2, "allow_unsupported": True},
        )
        assert statuses(lenient, "eventful") == {"CONF-ISO-001": "skip"}

    def test_a_runtime_that_says_less_is_not_equivalent_to_one_that_says_more(
        self, write_scenario: Any
    ) -> None:
        loaded = write_scenario(RUN, adapters=("eventful", "quiet"))
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.Quiet))
        (pair,) = run.report.pairwise_comparisons
        assert not pair.equivalent
        assert {d.category for d in pair.divergences} == {"evidence_unavailable"}

    def test_runtimes_that_differ_in_agents_are_not_equivalent(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("eventful", "eventful_two"))
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.EventfulTwoAgents))
        (pair,) = run.report.pairwise_comparisons
        assert not pair.equivalent
        assert any("agents:single" in d.message for d in pair.divergences)

    def test_runtimes_that_behave_differently_do_not_pass(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("eventful_drops_an_agent", "eventful_two"))
        run = run_scenario(
            loaded, adapters=factories(fakes.EventfulDropsAnAgent, fakes.EventfulTwoAgents)
        )
        assert run.report.summary.failed == 0  # no assertion notices, only the comparison
        assert run.diverged
        assert not run.passed

    def test_missing_evidence_alone_is_not_different_behavior(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("eventful", "quiet"))
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.Quiet))
        assert not run.diverged
        assert run.passed

    def test_a_runtime_that_reports_less_does_not_disagree_about_intent(
        self, write_scenario: Any
    ) -> None:
        loaded = write_scenario(RUN, adapters=("eventful", "quiet"))
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.Quiet))
        (pair,) = run.report.pairwise_comparisons
        assert "intent" not in {d.category for d in pair.divergences}


class TestSelection:
    def test_default_is_every_injected_adapter(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN)
        names, missing = select_adapters(
            loaded, adapters=factories(fakes.Quiet, fakes.Eventful), probes=None
        )
        assert (names, missing) == (["eventful", "quiet"], {})

    def test_default_without_injection_is_what_is_installed(self, write_scenario: Any) -> None:
        names, _ = select_adapters(write_scenario(RUN), adapters=None, probes=None)
        assert {"single_agent", "simple_loop", "sequential_chain", "state_machine"} <= set(names)

    def test_include_and_exclude(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("quiet", "eventful", "ghost"), exclude=("quiet",))
        names, missing = select_adapters(
            loaded, adapters=factories(fakes.Quiet, fakes.Eventful), probes=None
        )
        assert names == ["eventful"]
        assert missing == {"ghost": "the adapter is not installed"}

    def test_a_runtime_asked_for_but_missing_is_a_harness_error(self, write_scenario: Any) -> None:
        run = run_scenario(
            write_scenario(RUN, adapters=("eventful", "ghost")), adapters=factories(fakes.Eventful)
        )
        ghost = next(a for a in run.report.adapters if a.name == "ghost")
        assert (ghost.supported, ghost.reason) == (False, "the adapter is not installed")
        assert run.errors == {"ghost": "the adapter is not installed"}
        assert not run.passed

    def test_an_unsupported_runtime_is_neither_judged_nor_compared(
        self, write_scenario: Any
    ) -> None:
        loaded = write_scenario(
            RUN,
            adapters=("eventful", "quiet"),
            model={"type": "scripted", "responses": ["x"]},
        )
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.Quiet))
        quiet = next(a for a in run.report.adapters if a.name == "quiet")
        assert not quiet.supported
        assert "SCRIPTED_MODEL" in quiet.reason
        assert set(run.bundles) == {"eventful"}
        assert not run.report.pairwise_comparisons
        assert set(run.errors) == {"quiet"}  # the scenario names it, so it must be judged
        assert not run.passed

    def test_a_runtime_nobody_named_may_refuse_the_scenario(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, model={"type": "scripted", "responses": ["x"]})
        run = run_scenario(loaded, adapters=factories(fakes.Eventful, fakes.Quiet))
        assert set(run.bundles) == {"eventful"}
        assert not run.errors
        assert run.passed

    def test_nothing_to_judge_is_not_a_pass(self, write_scenario: Any) -> None:
        run = run_scenario(write_scenario(RUN, adapters=("ghost",)))
        assert not run.bundles
        assert not run.passed
        assert run.report.consensus is None


class _Crashing(RuntimeProbe):
    adapter_name = "crashing"

    async def observe(self, loaded: Any, options: ProbeOptions) -> EvidenceBundle:
        raise ZeroDivisionError("bug in the probe")


class _CannotRun(RuntimeProbe):
    adapter_name = "cannot_run"

    async def observe(self, loaded: Any, options: ProbeOptions) -> EvidenceBundle:
        raise ProbeError("no way in")


class TestHarnessErrors:
    def test_a_crashing_probe_does_not_hide_the_others(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("crashing", "eventful"))
        run = run_scenario(
            loaded,
            adapters=factories(fakes.Eventful),
            probes={"crashing": _Crashing()},
        )
        assert set(run.bundles) == {"eventful"}
        assert run.errors == {"crashing": "the probe crashed: ZeroDivisionError: bug in the probe"}
        assert not run.passed

    def test_a_probe_error_is_reported_with_its_reason(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, adapters=("cannot_run",))
        run = run_scenario(loaded, probes={"cannot_run": _CannotRun()})
        assert run.errors == {"cannot_run": "no way in"}
        assert run.report.adapters[0].reason == "no way in"
        assert not run.passed

    def test_a_probe_may_refuse_a_scenario(self, write_scenario: Any) -> None:
        class Refuses(GenericProbe):
            def unsupported_reason(self, loaded: Any) -> str:
                return "not today"

        loaded = write_scenario(RUN, adapters=("eventful",))
        run = run_scenario(loaded, probes={"eventful": Refuses("eventful", fakes.Eventful)})
        assert run.report.adapters[0].reason == "not today"
        assert run.errors == {"eventful": "not today"}


class TestReport:
    def test_the_report_round_trips_through_json(self, write_scenario: Any) -> None:
        run = run_scenario(write_scenario(RUN), adapters=factories(fakes.Eventful))
        assert ConformanceReport.model_validate_json(report_json(run.report)) == run.report

    def test_receipts_tie_each_adapter_to_its_evidence_and_verdicts(
        self, write_scenario: Any
    ) -> None:
        run = run_scenario(
            write_scenario(RUN, adapters=("eventful", "eventful_failing")),
            adapters=factories(fakes.Eventful, fakes.EventfulFailing),
        )
        receipts = {r.adapter_name: r for r in run.report.receipts}
        assert set(receipts) == {"eventful", "eventful_failing"}
        for name, receipt in receipts.items():
            assert receipt.evidence_bundle_digest == run.bundles[name].canonical_digest
            assert receipt.result_digest == run.bundles[name].result_digest
        assert (
            receipts["eventful"].assertion_summary_digest
            != receipts["eventful_failing"].assertion_summary_digest
        )

    def test_files_are_written_when_asked(self, write_scenario: Any, tmp_path: Path) -> None:
        out = tmp_path / "out"
        run = run_scenario(
            write_scenario(RUN, adapters=("eventful", "quiet")),
            adapters=factories(fakes.Eventful, fakes.Quiet),
            output_dir=out,
        )
        assert sorted(p.relative_to(out).as_posix() for p in run.files) == [
            "evidence/eventful.json",
            "evidence/quiet.json",
            "junit.xml",
            "report.json",
            "report.md",
        ]
        assert run.report.evidence_files == ("evidence/eventful.json", "evidence/quiet.json")
        written = ConformanceReport.model_validate_json((out / "report.json").read_text())
        assert written == run.report
        bundle = EvidenceBundle.model_validate_json((out / "evidence/eventful.json").read_text())
        assert bundle == run.bundles["eventful"]

    def test_nothing_is_written_by_default(self, write_scenario: Any) -> None:
        run = run_scenario(write_scenario(RUN), adapters=factories(fakes.Eventful))
        assert run.files == ()
        assert run.report.evidence_files == ()

    def test_reports_carry_no_prompts_or_outputs(self, write_scenario: Any) -> None:
        loaded = write_scenario(RUN, model={"type": "scripted", "responses": ["TOP-SECRET-ANSWER"]})
        run = run_scenario(loaded, adapters=factories(fakes.Eventful))
        text = report_json(run.report) + json.dumps(run.bundles["eventful"].model_dump(mode="json"))
        assert "TOP-SECRET-ANSWER" not in text
        assert digest("TOP-SECRET-ANSWER") in text

    @pytest.mark.parametrize(
        "name", ["single_agent", "a/b", "../escape", ".hidden", "", "..", "x\x00y", "-rf"]
    )
    def test_evidence_file_names_cannot_escape_the_directory(self, name: str) -> None:
        path = PurePosixPath(evidence_filename(name))
        assert path.parent == PurePosixPath("evidence")
        assert path.suffix == ".json"
        assert not path.name.startswith(".")

    def test_distinct_names_get_distinct_files(self) -> None:
        assert evidence_filename("a/b") != evidence_filename("a_b")
        assert evidence_filename("a/b") != evidence_filename("a:b")


class TestAsyncEntryPoint:
    async def test_runs_inside_an_event_loop(self, write_scenario: Any) -> None:
        run = await run_scenario_async(write_scenario(RUN), adapters=factories(fakes.Eventful))
        assert run.passed
