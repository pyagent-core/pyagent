"""What works with only the native runtime installed.

LangGraph is an optional extra. These tests never import it, so they run, and
must pass, whether or not it is installed.
"""

from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET
from importlib.util import find_spec
from pathlib import Path

import pytest

from pyagent_conformance import cli
from pyagent_conformance.loader import load_scenario
from pyagent_conformance.probes import discover_governed_runtimes
from pyagent_conformance.reports import report_junit, report_markdown
from pyagent_conformance.runner import run_scenario

EXAMPLES = Path(__file__).parent.parent / "examples"
GOVERNED = sorted((EXAMPLES / "governed-effect").glob("*.yaml"))
PAYMENT = str(EXAMPLES / "governed-effect" / "payment-allowed.yaml")
LANGGRAPH_INSTALLED = find_spec("langgraph") is not None


def invoke(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    return cli.main(list(argv), out=out, err=err), out.getvalue(), err.getvalue()


@pytest.mark.parametrize("path", GOVERNED, ids=lambda p: p.stem)
def test_every_governed_scenario_passes_on_the_native_runtime(path: Path) -> None:
    run = run_scenario(load_scenario(path), only=("native",))
    assert run.passed, [a for a in run.report.assertions if a.status != "pass"]
    assert set(run.bundles) == {"native"}
    assert run.report.pairwise_comparisons == ()


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("single-agent-*/scenario.yaml")))
def test_blueprint_examples_pass_on_the_reference_adapters(path: Path) -> None:
    run = run_scenario(load_scenario(path))
    assert run.passed, [a for a in run.report.assertions if a.status != "pass"]


def test_the_reports_render_for_a_single_runtime() -> None:
    run = run_scenario(load_scenario(PAYMENT), only=("native",))
    assert "| ✅ pass | CONF-EFF-001 | native |" in report_markdown(run.report)
    root = ET.fromstring(report_junit(run.report))
    assert [s.get("name") for s in root] == ["payment-allowed.native"]


def test_the_cli_runs_one_runtime() -> None:
    code, out, _ = invoke("run", PAYMENT, "-a", "native")
    assert code == 0
    assert "PASS  CONF-EFF-001 [native]" in out


def test_the_cli_lists_the_native_runtime_and_prints_schemas() -> None:
    code, out, _ = invoke("probes")
    assert code == 0
    assert "native (pyagent_conformance.governed.native:run)" in out
    assert json.loads(invoke("schema", "report")[1])["$schema"]


def test_every_example_validates() -> None:
    scenarios = [*EXAMPLES.glob("*/scenario.yaml"), *GOVERNED]
    code, out, _ = invoke("validate", *map(str, scenarios))
    assert code == 0, out
    assert out.count(": ok — ") == len(scenarios) >= 9


@pytest.mark.skipif(LANGGRAPH_INSTALLED, reason="only meaningful when LangGraph is absent")
def test_a_missing_langgraph_is_not_an_error() -> None:
    assert set(discover_governed_runtimes()) == {"native"}
    run = run_scenario(load_scenario(PAYMENT))
    assert run.passed
    assert run.errors == {}
    assert [a.name for a in run.report.adapters] == ["native"]
