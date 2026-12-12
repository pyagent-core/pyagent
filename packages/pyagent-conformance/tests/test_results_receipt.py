from __future__ import annotations

import pytest
from pydantic import ValidationError

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    AssertionResult,
    ConformanceReport,
    ExecutionReceipt,
    PairwiseComparison,
    ReportSummary,
    ScenarioReference,
)


def _result(status: str) -> AssertionResult:
    return AssertionResult.model_validate(
        {"code": "CONF-EFF-001", "status": status, "message": "m", "adapter_name": "pyagent"}
    )


def _report(summary: ReportSummary, results: tuple[AssertionResult, ...]) -> ConformanceReport:
    return ConformanceReport(
        scenario=ScenarioReference(scenario_id="demo", digest=digest("demo")),
        adapters=({"name": "pyagent"},),
        assertions=results,
        summary=summary,
    )


def test_summary_counts_every_status() -> None:
    results = tuple(_result(s) for s in ("pass", "pass", "fail", "warn", "skip", "error"))
    summary = ReportSummary.of(results)
    assert (summary.passed, summary.failed, summary.warned, summary.skipped, summary.errored) == (
        2,
        1,
        1,
        1,
        1,
    )
    report = _report(summary, results)
    assert ConformanceReport.model_validate_json(report.model_dump_json()) == report


def test_report_cannot_claim_a_summary_its_assertions_contradict() -> None:
    with pytest.raises(ValidationError, match="summary counts"):
        _report(ReportSummary(passed=1), (_result("fail"),))


def test_assertion_code_format_is_enforced() -> None:
    with pytest.raises(ValidationError):
        AssertionResult(code="EFF1", status="pass", message="m", adapter_name="pyagent")


def test_equivalent_pair_cannot_list_divergences() -> None:
    with pytest.raises(ValidationError, match="cannot list divergences"):
        PairwiseComparison(
            left="a",
            right="b",
            equivalent=True,
            divergences=({"category": "effects", "message": "extra commit"},),
        )


def test_receipt_is_unsigned_by_default_and_needs_real_digests() -> None:
    fields = {
        "scenario_id": "demo",
        "run_id": "run-1",
        "adapter_name": "pyagent",
        "intent_digest": digest("i"),
        "evidence_bundle_digest": digest("e"),
        "assertion_summary_digest": digest("a"),
    }
    assert ExecutionReceipt.model_validate(fields).signature is None
    with pytest.raises(ValidationError):
        ExecutionReceipt.model_validate({**fields, "intent_digest": "abc"})
