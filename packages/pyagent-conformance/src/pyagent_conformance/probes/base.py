"""What a probe is: the thing that runs a scenario against one runtime and brings back evidence."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from pyagent_conformance.loader import LoadedScenario
    from pyagent_conformance.models import EvidenceBundle

DEFAULT_TIMEOUT = 60.0


class ProbeError(RuntimeError):
    """The probe could not run the scenario at all, so there is no evidence to judge.

    This is not a conformance failure: a runtime that fails or crashes inside
    the scenario still produces evidence. A probe error means the harness itself
    could not get that far, such as a blueprint the adapter cannot compile.
    """


@dataclass(frozen=True)
class ProbeOptions:
    """How one probe run is carried out."""

    workspace: Path | None = None
    """Where durable files go. Probes that never terminate the process may ignore it."""
    timeout: float = DEFAULT_TIMEOUT
    """Seconds a single run of the workflow may take before it is recorded as failed."""


class RuntimeProbe(ABC):
    """Runs scenarios against one runtime and reports what it did as an evidence bundle."""

    adapter_name: str
    adapter_version: str | None = None

    def unsupported_reason(self, loaded: LoadedScenario) -> str | None:
        """Why this runtime cannot run the scenario at all, or ``None`` if it can.

        A runtime that cannot be judged is reported as unsupported. It is not
        failed, and it is not compared. If the run asked for it by name, that
        is also a harness error.
        """
        return None

    @abstractmethod
    async def observe(self, loaded: LoadedScenario, options: ProbeOptions) -> EvidenceBundle:
        """Run the scenario once and return the sealed evidence.

        Raises:
            ProbeError: If the scenario could not be run.
        """
