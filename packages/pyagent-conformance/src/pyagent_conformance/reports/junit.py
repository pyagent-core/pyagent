"""JUnit XML, so any CI system can show a conformance run as a test run.

One test suite per runtime, one test case per assertion, plus a suite for the
pairwise comparisons. ``fail`` is a failure, ``error`` is an error, ``skip`` is
skipped, and ``warn`` passes with a note. A pair seen to behave differently is a
failure; one that only lacks evidence is skipped.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import TYPE_CHECKING

from pyagent_conformance.comparison import behavior_differs
from pyagent_conformance.reports.text import clean

if TYPE_CHECKING:
    from pyagent_conformance.models import ConformanceReport
    from pyagent_conformance.models.results import AssertionResult

_XML_ILLEGAL = re.compile("[^\x09\x0a\x0d\x20-퟿-�\U00010000-\U0010ffff]")
COMPARISONS = "comparisons"


def _text(text: str) -> str:
    return _XML_ILLEGAL.sub("", clean(text))


def _case(suite: ET.Element, classname: str, name: str) -> ET.Element:
    return ET.SubElement(suite, "testcase", classname=_text(classname), name=_text(name))


def _suite(parent: ET.Element, name: str) -> ET.Element:
    return ET.SubElement(parent, "testsuite", name=_text(name))


def _add_assertion(suite: ET.Element, scenario: str, result: AssertionResult) -> str:
    case = _case(suite, f"{scenario}.{result.adapter_name}", result.code)
    message = _text(result.message)
    if result.status == "fail":
        ET.SubElement(case, "failure", message=message, type=result.code)
        return "failure"
    if result.status == "error":
        ET.SubElement(case, "error", message=message, type=result.code)
        return "error"
    if result.status == "skip":
        ET.SubElement(case, "skipped", message=message)
        return "skipped"
    if result.status == "warn":
        ET.SubElement(case, "system-out").text = f"warning: {message}"
    return "ok"


def report_junit(report: ConformanceReport) -> str:
    """The report as a JUnit XML document."""
    scenario = report.scenario.scenario_id
    names = {a.name for a in report.adapters}
    by_adapter: dict[str, list[AssertionResult]] = defaultdict(list)
    across: list[AssertionResult] = []  # results about several runtimes at once
    for result in report.assertions:
        (by_adapter[result.adapter_name] if result.adapter_name in names else across).append(result)
    for name in names:
        by_adapter.setdefault(name, [])

    root = ET.Element("testsuites", name=_text(scenario))
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    unsupported = {a.name: a for a in report.adapters if not a.supported}

    for name in sorted(by_adapter):
        counts = {"failure": 0, "error": 0, "skipped": 0, "ok": 0}
        suite = _suite(root, f"{scenario}.{name}")
        results = by_adapter[name]
        if name in unsupported and not results:
            case = _case(suite, f"{scenario}.{name}", "runtime")
            ET.SubElement(case, "skipped", message=_text(unsupported[name].reason or "not judged"))
            counts["skipped"] += 1
        for result in results:
            counts[_add_assertion(suite, scenario, result)] += 1
        total = sum(counts.values())
        _finish(suite, total, counts, totals)

    if report.pairwise_comparisons or across:
        counts = {"failure": 0, "error": 0, "skipped": 0, "ok": 0}
        suite = _suite(root, f"{scenario}.{COMPARISONS}")
        for result in across:
            counts[_add_assertion(suite, scenario, result)] += 1
        for pair in report.pairwise_comparisons:
            case = _case(suite, f"{scenario}.{COMPARISONS}", f"{pair.left}~{pair.right}")
            if pair.equivalent:
                counts["ok"] += 1
                continue
            detail = "; ".join(f"{d.category}: {d.message}" for d in pair.divergences)
            if behavior_differs(pair):
                counts["failure"] += 1
                ET.SubElement(case, "failure", message=_text(detail), type="divergence")
            else:
                counts["skipped"] += 1
                ET.SubElement(case, "skipped", message=_text(f"not fully compared: {detail}"))
        _finish(suite, sum(counts.values()), counts, totals)

    for key, value in totals.items():
        root.set(key, str(value))
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _finish(suite: ET.Element, total: int, counts: dict[str, int], totals: dict[str, int]) -> None:
    suite.set("tests", str(total))
    suite.set("failures", str(counts["failure"]))
    suite.set("errors", str(counts["error"]))
    suite.set("skipped", str(counts["skipped"]))
    totals["tests"] += total
    totals["failures"] += counts["failure"]
    totals["errors"] += counts["error"]
    totals["skipped"] += counts["skipped"]
