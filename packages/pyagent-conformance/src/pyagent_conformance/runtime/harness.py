"""Run a runtime, let a fault kill its process, and start it again.

A caught exception is not a crash: nothing but a new process shows that what a
runtime needs to recover was really written down.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pyagent_conformance.models import FaultAction, FaultEvent
from pyagent_conformance.runtime.context import Workspace
from pyagent_conformance.runtime.recorder import read_log
from pyagent_conformance.runtime.subprocess_worker import WorkerConfig

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pyagent_conformance.models.scenario import ConformanceScenario

_STDERR_LIMIT = 4000
_WORKER = "pyagent_conformance.runtime.subprocess_worker"


@dataclass(frozen=True)
class AttemptResult:
    attempt: int
    exit_code: int | None
    """None when the worker had to be killed for running too long."""
    crashed_by: str | None
    """Id of the ``terminate_process`` fault that ended it, if one did."""
    stderr: str


@dataclass(frozen=True)
class HarnessResult:
    attempts: tuple[AttemptResult, ...]

    @property
    def succeeded(self) -> bool:
        """The last attempt ran to the end."""
        return self.attempts[-1].exit_code == 0


def run_with_restarts(
    scenario: ConformanceScenario,
    workspace: Workspace,
    *,
    adapter_name: str,
    target: str,
    adapter_version: str | None = None,
    python_path: Sequence[Path] = (),
    timeout: float = 60.0,
) -> HarnessResult:
    """Run ``target`` in a child process, restarting after each injected crash.

    A new attempt starts only if the scenario says ``recovery.restart`` and the
    previous one ended with the exit code of a fault the log shows was injected
    during it. Any other ending stops the run.

    Raises:
        ValueError: If the workspace already holds evidence.
    """
    if workspace.evidence_log.exists():
        raise ValueError(f"{workspace.root} already holds evidence; use a fresh workspace")
    terminators = {
        f.id: f.action.exit_code
        for f in scenario.faults
        if f.action.type is FaultAction.TERMINATE_PROCESS
    }
    restart = bool(scenario.recovery and scenario.recovery.restart)
    env = dict(os.environ)
    if python_path:
        paths = [str(p) for p in python_path]
        env["PYTHONPATH"] = os.pathsep.join([*paths, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)

    attempts: list[AttemptResult] = []
    # Every crash spends a fault, so this many attempts is all there can be.
    for attempt in range(1, len(terminators) + 2):
        config = WorkerConfig(
            scenario=scenario,
            workspace=str(workspace.root.resolve()),
            adapter_name=adapter_name,
            adapter_version=adapter_version,
            attempt=attempt,
            target=target,
        )
        result = _run_attempt(config, env, timeout, terminators)
        attempts.append(result)
        if result.crashed_by is None or not restart:
            break
    return HarnessResult(tuple(attempts))


def _run_attempt(
    config: WorkerConfig,
    env: dict[str, str],
    timeout: float,
    terminators: dict[str, int | None],
) -> AttemptResult:
    with tempfile.TemporaryDirectory() as scratch:
        config_path = Path(scratch) / "worker.json"
        config_path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
        try:
            completed = subprocess.run(
                [sys.executable, "-m", _WORKER, str(config_path)],
                env=env,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as expired:
            return AttemptResult(config.attempt, None, None, _tail(expired.stderr))

    crashed_by = next(
        (
            event.fault.fault_id
            for event in read_log(Workspace(Path(config.workspace)).evidence_log)
            if isinstance(event, FaultEvent)
            and event.run.attempt == config.attempt
            and event.fault.fault_id in terminators
            and terminators[event.fault.fault_id] == completed.returncode
        ),
        None,
    )
    return AttemptResult(config.attempt, completed.returncode, crashed_by, _tail(completed.stderr))


def _tail(stderr: bytes | None) -> str:
    return (stderr or b"").decode("utf-8", errors="replace")[-_STDERR_LIMIT:]
