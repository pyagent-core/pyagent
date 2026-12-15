"""The probe for behavior scenarios: run a governed-effect runtime, and let it die.

The runtime runs in a child process of its own. If a fault ends that process,
a new one is started and the runtime must recover from what it wrote down. The
probe itself records nothing: every event in the evidence was written by the
runtime or by a fixture it was given.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import EvidenceAttachment, EvidenceBundle, EvidenceCategory
from pyagent_conformance.probes.base import ProbeError, ProbeOptions, RuntimeProbe
from pyagent_conformance.runtime.context import Workspace, collect_bundle
from pyagent_conformance.runtime.harness import HarnessResult, run_with_restarts
from pyagent_conformance.runtime.subprocess_worker import EXIT_USAGE

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pyagent_conformance.loader import LoadedScenario

ATTEMPTS_ATTACHMENT = "harness/attempts"

#: What a governed-effect runtime is expected to record. Everything else is unavailable.
UNAVAILABLE = (
    EvidenceCategory.AGENTS,
    EvidenceCategory.INTENT,
    EvidenceCategory.STATE,
    EvidenceCategory.USAGE,
)


class BehaviorProbe(RuntimeProbe):
    """Runs the ``module:function`` target as a governed-effect runtime."""

    def __init__(self, adapter_name: str, target: str, *, python_path: Sequence[Path] = ()) -> None:
        self.adapter_name = adapter_name
        self.target = target
        self._python_path = tuple(python_path)

    def unsupported_reason(self, loaded: LoadedScenario) -> str | None:
        if loaded.scenario.mode != "behavior":
            return "this probe runs behavior scenarios only"
        return None

    async def observe(self, loaded: LoadedScenario, options: ProbeOptions) -> EvidenceBundle:
        scenario = loaded.scenario
        scratch = None if options.workspace else Path(tempfile.mkdtemp(prefix="conformance-"))
        workspace = Workspace(options.workspace or scratch)  # type: ignore[arg-type]
        try:
            try:
                outcome = await asyncio.to_thread(
                    run_with_restarts,
                    scenario,
                    workspace,
                    adapter_name=self.adapter_name,
                    target=self.target,
                    python_path=self._python_path,
                    timeout=options.timeout,
                )
            except ValueError as exc:
                raise ProbeError(str(exc)) from None
            first = outcome.attempts[0]
            if first.exit_code == EXIT_USAGE:
                last = next(
                    (line for line in reversed(first.stderr.splitlines()) if line.strip()), ""
                )
                raise ProbeError(f"the runtime could not be started: {last}")
            return collect_bundle(
                scenario,
                workspace,
                adapter_name=self.adapter_name,
                attachments=[_attempts_attachment(outcome)],
                unavailable=UNAVAILABLE,
            )
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)


def _attempts_attachment(outcome: HarnessResult) -> EvidenceAttachment:
    """How each process ended. Exit codes only: a traceback can name anything."""
    content: list[Any] = [
        {"attempt": a.attempt, "exit_code": a.exit_code, "crashed_by": a.crashed_by}
        for a in outcome.attempts
    ]
    return EvidenceAttachment(
        name=ATTEMPTS_ATTACHMENT,
        media_type="application/json",
        content_digest=digest(content),
        content=content,
    )
