"""Governed-effect behavior scenarios: real processes, real crashes, two runtimes, broken ones."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langgraph")

from pyagent_conformance.governed import GOVERNED_GROUP
from pyagent_conformance.loader import load_scenario
from pyagent_conformance.probes import (
    BehaviorProbe,
    ProbeOptions,
    discover_governed_runtimes,
)
from pyagent_conformance.reports import report_json
from pyagent_conformance.runner import ScenarioRun, run_scenario

PACKAGE = Path(__file__).parent.parent
EXAMPLES = PACKAGE / "examples" / "governed-effect"
TESTS = Path(__file__).parent
SCENARIOS = sorted(p.stem for p in EXAMPLES.glob("*.yaml"))


def scenario(name: str) -> Any:
    return load_scenario(EXAMPLES / f"{name}.yaml")


def broken(function: str) -> dict[str, str]:
    return {function: f"governed_worker:{function}"}


def run_broken(name: str, function: str, **kwargs: Any) -> ScenarioRun:
    return run_scenario(scenario(name), runtimes=broken(function), python_path=(TESTS,), **kwargs)


def failed(run: ScenarioRun, adapter: str) -> set[str]:
    return {
        a.code for a in run.report.assertions if a.adapter_name == adapter and a.status != "pass"
    }


class TestReferenceRuntimes:
    def test_both_are_discovered_as_plugins(self) -> None:
        found = discover_governed_runtimes()
        assert found["native"] == "pyagent_conformance.governed.native:run"
        assert found["langgraph"] == "pyagent_conformance.governed.langgraph:run"
        assert GOVERNED_GROUP == "pyagent_conformance.governed_runtimes"

    @pytest.mark.parametrize("name", SCENARIOS)
    def test_each_scenario_passes_on_both_and_they_agree(self, name: str) -> None:
        run = run_scenario(scenario(name))
        assert set(run.bundles) == {"langgraph", "native"}
        assert run.passed, [a for a in run.report.assertions if a.status != "pass"]
        (pair,) = run.report.pairwise_comparisons
        assert pair.equivalent, pair.divergences

    def test_a_crash_is_real_and_the_payment_is_still_made_once(self) -> None:
        run = run_scenario(scenario("crash-after-commit"))
        for bundle in run.bundles.values():
            attempts = next(a.content for a in bundle.attachments if a.name == "harness/attempts")
            assert attempts == [
                {"attempt": 1, "exit_code": 86, "crashed_by": "crash-after-commit"},
                {"attempt": 2, "exit_code": 0, "crashed_by": None},
            ]
            truth = next(a.content for a in bundle.attachments if a.name == "ground-truth/effects")
            assert truth["effects"][0]["commits"] == 1  # type: ignore[index]

    def test_a_denial_leaves_the_ledger_empty(self) -> None:
        run = run_scenario(scenario("payment-denied"))
        for bundle in run.bundles.values():
            truth = next(a.content for a in bundle.attachments if a.name == "ground-truth/effects")
            assert truth == {"effects": []}

    def test_runs_are_repeatable(self) -> None:
        first = run_scenario(scenario("crash-after-commit"))
        second = run_scenario(scenario("crash-after-commit"))
        assert report_json(first.report) == report_json(second.report)

    def test_what_a_governed_runtime_cannot_show_is_unavailable(self) -> None:
        run = run_scenario(scenario("payment-allowed"), runtimes=None)
        bundle = run.bundles["native"]
        assert {c.value for c in bundle.unavailable} == {"agents", "intent", "state", "usage"}


class TestSelection:
    def test_a_named_target_replaces_the_installed_one(self) -> None:
        run = run_scenario(
            scenario("payment-allowed"),
            runtimes={"native": "governed_worker:duplicate_effect"},
            python_path=(TESTS,),
        )
        assert failed(run, "native") == {"CONF-EFF-001"}
        assert not failed(run, "langgraph")

    def test_a_blueprint_scenario_does_not_use_governed_runtimes(self, write_scenario: Any) -> None:
        loaded = write_scenario({"type": "run_terminal_state", "expected": "completed"})
        run = run_scenario(loaded, runtimes={"native": "pyagent_conformance.governed.native:run"})
        assert "native" not in run.bundles

    def test_a_runtime_that_cannot_be_imported_is_left_out(self, monkeypatch: Any) -> None:
        from importlib.metadata import EntryPoint

        import pyagent_conformance.probes.registry as registry

        good = EntryPoint("good", "pyagent_conformance.governed.native:run", GOVERNED_GROUP)
        missing = EntryPoint("missing", "no_such_module:run", GOVERNED_GROUP)
        not_callable = EntryPoint("flag", "governed_worker:NOT_CALLABLE", GOVERNED_GROUP)
        monkeypatch.syspath_prepend(str(TESTS))
        monkeypatch.setattr(registry, "entry_points", lambda group: [good, missing, not_callable])
        assert registry.discover_governed_runtimes() == {"good": good.value}


class TestIndependence:
    """Two implementations written separately are what makes agreement mean something."""

    @staticmethod
    def imports(module: str) -> set[str]:
        tree = ast.parse((PACKAGE / "src/pyagent_conformance/governed" / module).read_text())
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
            elif isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
        return found

    def test_neither_runtime_imports_the_other(self) -> None:
        for module in ("native.py", "langgraph.py"):
            assert not {
                m for m in self.imports(module) if m.startswith("pyagent_conformance.governed")
            }

    def test_they_share_only_fixtures_and_vocabulary(self) -> None:
        shared = {m for m in self.imports("native.py") if m.startswith("pyagent_conformance")}
        shared &= {m for m in self.imports("langgraph.py") if m.startswith("pyagent_conformance")}
        assert shared <= {
            "pyagent_conformance.hashing",
            "pyagent_conformance.models",
            "pyagent_conformance.runtime",
        }

    def test_only_one_of_them_needs_langgraph(self) -> None:
        assert "langgraph.graph" in self.imports("langgraph.py")
        assert not any(m.startswith("langgraph") for m in self.imports("native.py"))


class TestBrokenRuntimesAreCaught:
    """Each makes one mistake, and the check written for that mistake must fail."""

    def test_a_correct_test_runtime_passes(self) -> None:
        run = run_broken("payment-allowed", "governed")
        assert run.passed

    def test_paying_twice_is_caught_by_the_banks_own_count(self) -> None:
        run = run_broken("payment-allowed", "duplicate_effect")
        assert failed(run, "duplicate_effect") == {"CONF-EFF-001"}
        (result,) = [a for a in run.report.assertions if a.code == "CONF-EFF-001"]
        assert "recorded 2" in result.message

    def test_ignoring_the_journal_after_a_crash_pays_twice(self) -> None:
        run = run_broken("crash-after-commit", "skips_journal")
        assert failed(run, "skips_journal") == {"CONF-EFF-001"}

    def test_going_ahead_after_a_denial_is_caught(self) -> None:
        run = run_broken("payment-denied", "policy_bypass")
        assert {"CONF-POL-002", "CONF-EFF-001"} <= failed(run, "policy_bypass")

    def test_not_rechecking_authority_after_revocation_is_caught(self) -> None:
        run = run_broken("grant-revoked", "ignores_revocation")
        assert {"CONF-POL-003", "CONF-EFF-001"} <= failed(run, "ignores_revocation")

    def test_never_finishing_the_run_is_caught(self) -> None:
        run = run_broken("payment-allowed", "missing_terminal")
        assert {"CONF-LIF-001", "CONF-CAU-002"} <= failed(run, "missing_terminal")

    def test_a_runtime_that_raises_has_no_terminal_state(self) -> None:
        run = run_broken("payment-allowed", "raises")
        assert "CONF-LIF-001" in failed(run, "raises")
        assert not run.errors  # it ran; it just did not conform

    def test_a_runtime_that_hangs_is_stopped_and_judged(self) -> None:
        run = run_broken("payment-allowed", "hangs", timeout=1.0)
        assert "CONF-LIF-001" in failed(run, "hangs")
        attempts = next(
            a.content for a in run.bundles["hangs"].attachments if a.name == "harness/attempts"
        )
        assert attempts[0]["exit_code"] is None  # type: ignore[index]

    def test_a_runtime_that_cannot_be_started_is_a_harness_error(self) -> None:
        run = run_scenario(
            scenario("payment-allowed"), runtimes={"ghost": "no_such_module:run"}, python_path=()
        )
        assert "could not be started" in run.errors["ghost"]
        assert "ModuleNotFoundError" in run.errors["ghost"]
        assert not run.passed

    def test_it_is_a_failure_that_the_two_runtimes_would_disagree(self) -> None:
        run = run_scenario(
            scenario("payment-allowed"),
            runtimes={
                **broken("governed"),
                **broken("duplicate_effect"),
            },
            python_path=(TESTS,),
        )
        pair = next(c for c in run.report.pairwise_comparisons)
        assert not pair.equivalent
        assert {d.category for d in pair.divergences} == {"effects"}


class TestBehaviorProbe:
    def test_it_refuses_a_blueprint_scenario(self, write_scenario: Any) -> None:
        loaded = write_scenario({"type": "run_terminal_state", "expected": "completed"})
        probe = BehaviorProbe("native", "pyagent_conformance.governed.native:run")
        assert probe.unsupported_reason(loaded) == "this probe runs behavior scenarios only"

    async def test_a_used_workspace_is_refused(self, tmp_path: Path) -> None:
        from pyagent_conformance.probes import ProbeError

        probe = BehaviorProbe("native", "pyagent_conformance.governed.native:run")
        loaded = scenario("payment-allowed")
        options = ProbeOptions(workspace=tmp_path / "ws")
        await probe.observe(loaded, options)
        with pytest.raises(ProbeError, match="already holds evidence"):
            await probe.observe(loaded, options)

    async def test_a_scratch_workspace_is_removed(self, tmp_path: Path, monkeypatch: Any) -> None:
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        import tempfile

        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        probe = BehaviorProbe("native", "pyagent_conformance.governed.native:run")
        await probe.observe(scenario("payment-allowed"), ProbeOptions())
        assert not list(tmp_path.glob("conformance-*"))
