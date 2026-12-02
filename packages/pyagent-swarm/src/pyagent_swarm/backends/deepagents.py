"""Deep Agents backend — explicit STUB (plan §14, §17 Phase 0 spike).

No Deep Agents SDK is installed or pinned: the supported version range
is an open §22 Decision 2, so ``SUPPORTED_VERSION_RANGE`` stays
``None`` and every execution path refuses with
``SPAWN_CONTROL_UNSUPPORTED``. This module must not grow a fake
implementation; the Phase 0 spike (:func:`spike_notes`) decides what a
real backend has to control.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyagent_swarm.contracts import (
    SPAWN_CONTROL_UNSUPPORTED,
    Capability,
    UnsupportedCapabilityError,
)

if TYPE_CHECKING:
    from pyagent_swarm.backends import BackendResult
    from pyagent_swarm.context import ChildContext
    from pyagent_swarm.contracts import AgentDefinition, Task, TaskAttempt

__all__ = ["SUPPORTED_VERSION_RANGE", "DeepAgentsBackend", "spike_notes"]

#: No supported Deep Agents version range has been decided (§22 Decision 2).
SUPPORTED_VERSION_RANGE: str | None = None

_MESSAGE = (
    "Deep Agents is not installed/pinned: no supported version range has "
    "been decided (plan §22 Decision 2) and controlled delegation has not "
    "been spiked, so no Deep Agents execution path can be admitted. "
    "Install pyagent-swarm[deepagents] once a supported version range is "
    "pinned and the §14/§17 spike has demonstrated a controlled path."
)


def _refusal() -> UnsupportedCapabilityError:
    return UnsupportedCapabilityError(
        diagnostic_code=SPAWN_CONTROL_UNSUPPORTED,
        capability="spawn_admission",
        message=_MESSAGE,
    )


def spike_notes() -> list[str]:
    """The five delegation cases the Phase 0 Deep Agents spike must cover.

    From plan §14/§17: the spike demonstrates a supported
    controlled-delegation path for each case before any Deep Agents
    execution is admitted.
    """
    return [
        (
            "default: the SDK's default delegation path, which must be "
            "disabled or admitted before any execution"
        ),
        (
            "custom: a custom delegation configuration, admitted only when "
            "its spawn path is controlled"
        ),
        "synchronous: synchronous subagent middleware delegation",
        (
            "asynchronous: asynchronous subagent delegation (a separate "
            "execution path from synchronous delegation)"
        ),
        (
            "nested: nested delegation — a subagent spawning its own "
            "subagents, each admitted in turn"
        ),
    ]


class DeepAgentsBackend:
    """Stub backend for Deep Agents (plan §14).

    Instantiation always refuses: there is no installed SDK and no
    controlled delegation path yet. :meth:`check` reports availability
    without attempting execution.
    """

    name: str = "deepagents"
    capabilities: frozenset[Capability] = frozenset()

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise _refusal()

    @classmethod
    def check(cls) -> dict:
        """Report Deep Agents availability without attempting execution."""
        return {
            "installed": False,
            "supported_range": SUPPORTED_VERSION_RANGE,
            "diagnostic": SPAWN_CONTROL_UNSUPPORTED,
        }

    def execute(
        self,
        attempt: TaskAttempt,
        definition: AgentDefinition,
        task: Task,
        context: ChildContext,
    ) -> BackendResult:
        raise _refusal()
