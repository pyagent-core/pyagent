"""What a runtime under test is handed, and how its evidence is gathered."""

from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    EnvironmentEvidence,
    EvidenceAttachment,
    EvidenceBundle,
    EvidenceCategory,
)
from pyagent_conformance.runtime.bank import ExternalBank
from pyagent_conformance.runtime.effects import EffectJournal
from pyagent_conformance.runtime.faults import FaultController
from pyagent_conformance.runtime.policy import Grant, PolicyOracle
from pyagent_conformance.runtime.recorder import EvidenceRecorder, read_log
from pyagent_conformance.shape import output_shape

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from pyagent_conformance.models.scenario import ConformanceScenario

_NO_RESULT: Any = object()


@dataclass(frozen=True)
class Workspace:
    """The files of one adapter's run of one scenario. They outlive a crash."""

    root: Path

    @property
    def evidence_log(self) -> Path:
        return self.root / "evidence.jsonl"

    @property
    def journal(self) -> Path:
        return self.root / "journal.sqlite"

    @property
    def bank(self) -> Path:
        return self.root / "bank.sqlite"


@dataclass(frozen=True)
class RuntimeDeps:
    scenario: ConformanceScenario
    attempt: int
    recorder: EvidenceRecorder
    oracle: PolicyOracle
    journal: EffectJournal
    bank: ExternalBank
    faults: FaultController


def open_deps(
    scenario: ConformanceScenario,
    workspace: Workspace,
    *,
    adapter_name: str,
    adapter_version: str | None = None,
    attempt: int = 1,
    allow_terminate: bool = False,
) -> RuntimeDeps:
    """Build the fixtures for one attempt, resuming whatever the workspace holds."""
    workspace.root.mkdir(parents=True, exist_ok=True)
    authority = scenario.fixtures.authority if scenario.fixtures else None
    grant = Grant(**authority.model_dump()) if authority else None
    oracle = PolicyOracle([grant] if grant else [])
    recorder = EvidenceRecorder(
        workspace.evidence_log,
        scenario_id=scenario.metadata.id,
        adapter_name=adapter_name,
        adapter_version=adapter_version,
        attempt=attempt,
    )
    faults = FaultController(
        scenario.faults,
        recorder,
        oracle,
        default_grant_id=grant.id if grant else None,
        allow_terminate=allow_terminate,
    )
    return RuntimeDeps(
        scenario=scenario,
        attempt=attempt,
        recorder=recorder,
        oracle=oracle,
        journal=EffectJournal(workspace.journal),
        bank=ExternalBank(workspace.bank),
        faults=faults,
    )


def current_environment(packages: Mapping[str, str] | None = None) -> EnvironmentEvidence:
    """Where the run happened. Recorded for the reader and never part of the digest."""
    return EnvironmentEvidence(
        python_version=platform.python_version(),
        platform=platform.system().lower(),
        packages=dict(packages or {}),
    )


def collect_bundle(
    scenario: ConformanceScenario,
    workspace: Workspace,
    *,
    adapter_name: str,
    adapter_version: str | None = None,
    result: Any = _NO_RESULT,
    attachments: Iterable[EvidenceAttachment] = (),
    unavailable: Iterable[EvidenceCategory] = (),
) -> EvidenceBundle:
    """Seal every attempt's evidence, with the bank's own count, into one bundle."""
    has_result = result is not _NO_RESULT
    truth = ExternalBank(workspace.bank).ground_truth().to_attachment()
    return EvidenceBundle.seal(
        scenario_id=scenario.metadata.id,
        adapter_name=adapter_name,
        adapter_version=adapter_version,
        environment=current_environment(),
        events=tuple(read_log(workspace.evidence_log)),
        result_digest=digest(result) if has_result else None,
        output_shape=output_shape(result) if has_result else None,
        attachments=(truth, *attachments),
        unavailable=tuple(unavailable),
    )
