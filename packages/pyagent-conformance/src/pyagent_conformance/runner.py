"""Run one scenario against every selected runtime and judge what happened."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pyagent_conformance.assertions import evaluate_scenario
from pyagent_conformance.comparison import behavior_differs, compare_all, summarize_consensus
from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    AdapterReport,
    ConformanceReport,
    ExecutionReceipt,
    ReportSummary,
    ScenarioReference,
)
from pyagent_conformance.probes import (
    DEFAULT_TIMEOUT,
    BehaviorProbe,
    ProbeError,
    ProbeOptions,
    RuntimeProbe,
    discover_governed_runtimes,
    installed_adapter_names,
    probe_for,
)
from pyagent_conformance.reports import evidence_filename, write_outputs
from pyagent_conformance.runtime.ids import run_id_for

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from pyagent_conformance.loader import LoadedScenario
    from pyagent_conformance.models import AssertionResult, EvidenceBundle
    from pyagent_conformance.probes import AdapterFactory


class ScenarioModeError(ValueError):
    """The scenario's mode cannot be run by this installation."""


MODES = ("blueprint", "behavior")


@dataclass(frozen=True)
class ScenarioRun:
    """Everything one scenario run produced."""

    report: ConformanceReport
    bundles: dict[str, EvidenceBundle]
    errors: dict[str, str]
    """Runtimes the harness could not run, with why. Not conformance failures."""
    files: tuple[Path, ...] = ()

    @property
    def diverged(self) -> bool:
        """Some pair of runtimes was seen to behave differently."""
        return any(behavior_differs(pair) for pair in self.report.pairwise_comparisons)

    @property
    def passed(self) -> bool:
        """Every runtime asked for ran and was not failed, and none behaved differently."""
        summary = self.report.summary
        return bool(self.bundles) and not (
            self.errors or summary.failed or summary.errored or self.diverged
        )


def select_adapters(
    loaded: LoadedScenario,
    *,
    adapters: Mapping[str, AdapterFactory] | None,
    probes: Mapping[str, RuntimeProbe] | None,
    runtimes: Mapping[str, str] | None = None,
    only: Sequence[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """The runtimes to run and, for any asked for but unavailable, why not."""
    chosen = loaded.scenario.adapters
    injected = set(adapters or ()) | set(probes or ()) | set(runtimes or ())
    installed = (
        discover_governed_runtimes()
        if loaded.scenario.mode == "behavior"
        else installed_adapter_names()
    )
    available = injected | set(installed)
    names = list(chosen.include) if chosen.include else sorted(injected or available)
    if only:
        names = list(only)
    names = [n for n in dict.fromkeys(names) if n not in chosen.exclude]
    missing = {n: "the adapter is not installed" for n in names if n not in available}
    return sorted(n for n in names if n in available), missing


async def run_scenario_async(
    loaded: LoadedScenario,
    *,
    adapters: Mapping[str, AdapterFactory] | None = None,
    probes: Mapping[str, RuntimeProbe] | None = None,
    runtimes: Mapping[str, str] | None = None,
    only: Sequence[str] | None = None,
    python_path: Sequence[Path] = (),
    timeout: float = DEFAULT_TIMEOUT,
    workspace_root: Path | None = None,
    output_dir: Path | None = None,
) -> ScenarioRun:
    """Run ``loaded`` and return the judged result.

    ``adapters`` (blueprint scenarios), ``runtimes`` (behavior scenarios, as
    ``module:function`` targets, found through ``python_path``) and ``probes``
    replace discovery, which is how a runtime that is not installed as a plugin
    (or a deliberately broken one) is put under test.
    ``only`` narrows the run to the named runtimes.
    With ``output_dir`` the report and each runtime's evidence are written there.

    Raises:
        ScenarioModeError: If the scenario's mode is not supported.
    """
    scenario = loaded.scenario
    if scenario.mode not in MODES:  # pragma: no cover - the scenario model only allows these
        raise ScenarioModeError(f"{scenario.mode} scenarios are not supported by this runner")

    names, unavailable = select_adapters(
        loaded, adapters=adapters, probes=probes, runtimes=runtimes, only=only
    )
    targets = {**discover_governed_runtimes(), **(runtimes or {})}
    asked_for = set(only or scenario.adapters.include)
    reports: dict[str, AdapterReport] = {
        name: AdapterReport(name=name, supported=False, reason=reason)
        for name, reason in unavailable.items()
    }
    bundles: dict[str, EvidenceBundle] = {}
    errors: dict[str, str] = dict(unavailable)

    for name in names:
        probe = (probes or {}).get(name) or (
            BehaviorProbe(name, targets[name], python_path=python_path)
            if scenario.mode == "behavior"
            else probe_for(name, factories=adapters)
        )
        reason = probe.unsupported_reason(loaded)
        if reason:
            reports[name] = AdapterReport(name=name, supported=False, reason=reason)
            if name in asked_for:
                errors[name] = reason
            continue
        options = ProbeOptions(
            workspace=workspace_root / evidence_filename(name).split("/")[-1].removesuffix(".json")
            if workspace_root
            else None,
            timeout=timeout,
        )
        try:
            bundle = await probe.observe(loaded, options)
        except ProbeError as exc:
            errors[name] = str(exc)
            reports[name] = AdapterReport(name=name, supported=False, reason=str(exc))
        except Exception as exc:  # a crashing probe must not hide the other runtimes
            errors[name] = f"the probe crashed: {type(exc).__name__}: {exc}"
            reports[name] = AdapterReport(name=name, supported=False, reason=errors[name])
        else:
            bundles[name] = bundle
            reports[name] = AdapterReport(
                name=name,
                version=bundle.adapter_version,
                evidence_digest=bundle.canonical_digest,
            )

    results = evaluate_scenario(scenario, bundles)
    comparisons = compare_all(bundles)
    report = ConformanceReport(
        scenario=ScenarioReference(
            scenario_id=scenario.metadata.id,
            title=scenario.metadata.title,
            digest=loaded.digest(),
        ),
        adapters=tuple(reports[name] for name in sorted(reports)),
        assertions=results,
        pairwise_comparisons=comparisons,
        consensus=summarize_consensus(bundles, results, comparisons) if bundles else None,
        summary=ReportSummary.of(results),
        evidence_files=tuple(evidence_filename(n) for n in sorted(bundles)) if output_dir else (),
        receipts=tuple(_receipt(loaded, n, bundles[n], results) for n in sorted(bundles)),
    )
    files = tuple(write_outputs(output_dir, report, bundles)) if output_dir else ()
    return ScenarioRun(report, bundles, errors, files)


def run_scenario(loaded: LoadedScenario, **kwargs: object) -> ScenarioRun:
    """Synchronous ``run_scenario_async``, for scripts and the command line."""
    return asyncio.run(run_scenario_async(loaded, **kwargs))  # type: ignore[arg-type]


def _receipt(
    loaded: LoadedScenario,
    adapter: str,
    bundle: EvidenceBundle,
    results: tuple[AssertionResult, ...],
) -> ExecutionReceipt:
    scenario = loaded.scenario
    rows = sorted((r.code, r.status, r.unsupported) for r in results if r.adapter_name == adapter)
    return ExecutionReceipt(
        scenario_id=scenario.metadata.id,
        run_id=run_id_for(scenario.metadata.id, adapter),
        adapter_name=adapter,
        intent_digest=digest({"scenario": loaded.digest()}),
        evidence_bundle_digest=bundle.canonical_digest,
        result_digest=bundle.result_digest,
        assertion_summary_digest=digest(rows),
    )
