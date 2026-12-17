"""Markdown and JUnit reports, from passing, failing and partly judged runs."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("langgraph")

from pyagent_conformance.comparison import UNAVAILABLE
from pyagent_conformance.loader import load_scenario
from pyagent_conformance.models import Divergence
from pyagent_conformance.reports import (
    JUNIT_FILE,
    MARKDOWN_FILE,
    REPORT_FILE,
    report_junit,
    report_markdown,
)
from pyagent_conformance.reports.text import clean
from pyagent_conformance.runner import run_scenario

if TYPE_CHECKING:
    from pyagent_conformance.models import ConformanceReport

EXAMPLES = Path(__file__).parent.parent / "examples" / "governed-effect"
TESTS = Path(__file__).parent


def governed(name: str, **kwargs: Any) -> Any:
    return run_scenario(load_scenario(EXAMPLES / f"{name}.yaml"), **kwargs)


@pytest.fixture(scope="module")
def passing() -> ConformanceReport:
    return governed("payment-allowed").report  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def failing() -> ConformanceReport:
    run = governed(
        "payment-allowed",
        runtimes={
            "duplicate_effect": "governed_worker:duplicate_effect",
            "governed": "governed_worker:governed",
        },
        python_path=(TESTS,),
    )
    return run.report  # type: ignore[no-any-return]


class TestClean:
    def test_it_makes_one_short_line_without_control_characters(self) -> None:
        assert clean("a\nb\t c\x00\x1b") == "a b c"
        assert clean("x" * 50, limit=10) == "x" * 9 + "…"


class TestMarkdown:
    def test_a_passing_run_says_so(self, passing: ConformanceReport) -> None:
        text = report_markdown(passing)
        assert text.startswith("# Conformance: An authorized payment is made exactly once")
        assert "**11 passed, 0 failed" in text
        assert "| ✅ pass | CONF-EFF-001 |" in text
        assert "yes | " in text  # both runtimes judged

    def test_failures_come_first_and_differences_are_listed(
        self, failing: ConformanceReport
    ) -> None:
        text = report_markdown(failing)
        assert text.index("❌ fail") < text.index("✅ pass")
        assert "## Do the runtimes behave the same?" in text
        assert "| no | effects:" in text
        assert "`CONF-EFF-001` failed for duplicate_effect" in text

    def test_a_cell_cannot_break_the_table(self, passing: ConformanceReport) -> None:
        tricky = passing.model_copy(
            update={
                "assertions": tuple(
                    a.model_copy(update={"message": "a | b\nnew line"}) for a in passing.assertions
                )
            }
        )
        rows = [ln for ln in report_markdown(tricky).splitlines() if "CONF-EFF-001" in ln]
        assert rows and all("a \\| b new line" in row for row in rows)

    def test_a_runtime_that_was_not_judged_is_listed_with_why(self) -> None:
        run = governed("payment-allowed", runtimes={"ghost": "no_such_module:run"})
        text = report_markdown(run.report)
        assert "| ghost |" in text


class TestJUnit:
    def test_it_is_valid_xml_with_one_suite_per_runtime_and_one_for_comparisons(
        self, passing: ConformanceReport
    ) -> None:
        root = ET.fromstring(report_junit(passing))
        names = [s.get("name") for s in root.findall("testsuite")]
        assert names == [
            "payment-allowed.langgraph",
            "payment-allowed.native",
            "payment-allowed.comparisons",
        ]
        assert root.get("tests") == str(sum(int(s.get("tests", 0)) for s in root))
        assert root.get("failures") == "0"

    def test_a_failure_carries_its_assertion_code(self, failing: ConformanceReport) -> None:
        root = ET.fromstring(report_junit(failing))
        failures = root.findall(".//failure")
        assert {f.get("type") for f in failures} >= {"CONF-EFF-001", "divergence"}
        assert int(root.get("failures", 0)) == len(failures)

    def test_a_pair_that_only_lacks_evidence_is_skipped_not_failed(
        self, passing: ConformanceReport
    ) -> None:
        pair = passing.pairwise_comparisons[0]
        gap = Divergence(category=UNAVAILABLE, message="native did not provide agents evidence")
        report = passing.model_copy(
            update={
                "pairwise_comparisons": (
                    pair.model_copy(update={"equivalent": False, "divergences": (gap,)}),
                )
            }
        )
        root = ET.fromstring(report_junit(report))
        assert root.get("failures") == "0"
        assert "agents evidence" in root.find(".//skipped").get("message", "")  # type: ignore[union-attr]

    def test_statuses_map_to_junit_elements(self, passing: ConformanceReport) -> None:
        results = tuple(
            passing.assertions[i].model_copy(update={"status": status})
            for i, status in enumerate(("error", "skip", "warn"))
        )
        report = passing.model_copy(update={"assertions": results})
        root = ET.fromstring(report_junit(report))
        assert len(root.findall(".//error")) == 1
        assert len(root.findall(".//skipped")) == 1
        assert "warning:" in (root.find(".//system-out").text or "")  # type: ignore[union-attr]

    def test_an_unjudged_runtime_is_a_skipped_case(self) -> None:
        run = governed("payment-allowed", runtimes={"ghost": "no_such_module:run"})
        root = ET.fromstring(report_junit(run.report))
        ghost = next(s for s in root if s.get("name") == "payment-allowed.ghost")
        assert [c.get("name") for c in ghost] == ["runtime"]
        assert ghost.find(".//skipped") is not None

    def test_characters_xml_cannot_hold_are_removed(self, passing: ConformanceReport) -> None:
        nasty = passing.model_copy(
            update={
                "assertions": tuple(
                    a.model_copy(update={"message": "bad \x00\x08 chars ￾", "status": "fail"})
                    for a in passing.assertions[:1]
                )
            }
        )
        ET.fromstring(report_junit(nasty))  # must parse


class TestOutputs:
    def test_a_run_writes_every_report(self, tmp_path: Path) -> None:
        run = governed("payment-denied", output_dir=tmp_path)
        names = {p.name for p in run.files}
        assert {REPORT_FILE, MARKDOWN_FILE, JUNIT_FILE} <= names
        assert (tmp_path / MARKDOWN_FILE).read_text().startswith("# Conformance")
        ET.parse(tmp_path / JUNIT_FILE)
