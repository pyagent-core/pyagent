"""Assertion results and the ``pyagent/conformance-report/v1`` document."""

from __future__ import annotations

from collections import Counter
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, StringConstraints, model_validator

from pyagent_conformance.models.base import (
    REPORT_API_VERSION,
    Digest,
    Identifier,
    StrictModel,
)
from pyagent_conformance.models.receipt import ExecutionReceipt

AssertionCode = Annotated[str, StringConstraints(pattern=r"^CONF-[A-Z]{3}-\d{3}$")]
AssertionStatus = Literal["pass", "fail", "warn", "skip", "error"]


class AssertionResult(StrictModel):
    code: AssertionCode
    status: AssertionStatus
    message: str
    expected: JsonValue = None
    observed: JsonValue = None
    evidence_event_ids: tuple[str, ...] = ()
    adapter_name: Identifier
    unsupported: bool = False
    """True when the status is due to evidence the runtime could not provide."""


class Divergence(StrictModel):
    category: Identifier
    message: str
    left_event_ids: tuple[str, ...] = ()
    right_event_ids: tuple[str, ...] = ()


class PairwiseComparison(StrictModel):
    left: Identifier
    right: Identifier
    equivalent: bool
    divergences: tuple[Divergence, ...] = ()

    @model_validator(mode="after")
    def _equivalence_matches_divergences(self) -> Self:
        if self.equivalent and self.divergences:
            raise ValueError("an equivalent pair cannot list divergences")
        return self


class ScenarioReference(StrictModel):
    scenario_id: Identifier
    title: str = ""
    digest: Digest


class AdapterReport(StrictModel):
    name: Identifier
    version: str | None = None
    supported: bool = True
    reason: str = ""
    evidence_digest: Digest | None = None


class ReportSummary(StrictModel):
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    warned: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    errored: int = Field(default=0, ge=0)

    @classmethod
    def of(cls, assertions: tuple[AssertionResult, ...]) -> Self:
        counts = Counter(result.status for result in assertions)
        return cls(
            passed=counts["pass"],
            failed=counts["fail"],
            warned=counts["warn"],
            skipped=counts["skip"],
            errored=counts["error"],
        )


class ConsensusSummary(StrictModel):
    """What the adapters agree and disagree on, across one scenario."""

    adapters: tuple[Identifier, ...]
    passed_by_all: tuple[AssertionCode, ...] = ()
    failed: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    """Assertion code -> adapters (or pairs) whose result was fail or error."""
    unsupported: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    """Assertion code -> adapters that lacked the evidence to be judged."""
    divergences: dict[str, int] = Field(default_factory=dict)
    """Comparison category -> number of divergences across all pairs."""
    diagnostic_differences: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    """Compile diagnostic code -> adapters reporting it, when not all do."""
    evidence_overhead: dict[str, int] = Field(default_factory=dict)
    """Adapter -> number of events it recorded."""


class ConformanceReport(StrictModel):
    report_version: Literal["pyagent/conformance-report/v1"] = REPORT_API_VERSION
    scenario: ScenarioReference
    adapters: tuple[AdapterReport, ...]
    assertions: tuple[AssertionResult, ...] = ()
    pairwise_comparisons: tuple[PairwiseComparison, ...] = ()
    consensus: ConsensusSummary | None = None
    summary: ReportSummary
    evidence_files: tuple[str, ...] = ()
    receipts: tuple[ExecutionReceipt, ...] = ()

    @model_validator(mode="after")
    def _summary_matches_assertions(self) -> Self:
        if self.summary != ReportSummary.of(self.assertions):
            raise ValueError("summary counts do not match the assertions")
        return self
