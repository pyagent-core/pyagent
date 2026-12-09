"""Agent backends for PyAgent Swarm.

A backend executes one :class:`~pyagent_swarm.contracts.TaskAttempt` of an
agent definition. The runtime owns admission, lifecycle, and accounting;
the backend owns the agent loop. See plan §2.1 (AgentBackend vs
RuntimeAdapter) and §14 (Deep Agents capability contract).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from .deepagents import DeepAgentsBackend
from .native import ModelDriver, NativeBackend

if TYPE_CHECKING:
    from pyagent_swarm.context import ChildContext
    from pyagent_swarm.contracts import AgentDefinition, Capability, Task, TaskAttempt

__all__ = [
    "AgentBackend",
    "BackendResult",
    "DeepAgentsBackend",
    "ModelDriver",
    "NativeBackend",
]


def _zero_usage() -> dict[str, int]:
    """A usage dict recording no tokens consumed and no price."""
    return {"input_tokens": 0, "output_tokens": 0, "price_minor": 0}


@dataclass
class BackendResult:
    """Outcome of one backend execution of a task attempt.

    ``usage`` carries ``input_tokens``, ``output_tokens`` and
    ``price_minor`` (integer minor currency units). ``checkpoint_ref`` is
    the backend checkpoint the runtime may resume from, or ``None`` when
    the backend produced no resumable checkpoint.
    """

    output: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=_zero_usage)
    checkpoint_ref: str | None = None
    backend_id: str = ""


@runtime_checkable
class AgentBackend(Protocol):
    """Execution backend for one agent definition (plan §2.1)."""

    name: str
    capabilities: frozenset[Capability]

    def execute(
        self,
        attempt: TaskAttempt,
        definition: AgentDefinition,
        task: Task,
        context: ChildContext,
    ) -> BackendResult:
        """Execute ``attempt`` and return its result."""
        ...

    def register_handler(self, definition_id: str, handler: Any) -> None:
        """Register a local handler for ``definition_id``.

        The runtime calls this for definitions that ship a local
        handler; backends that run real agents forward it to their
        native fallback so mixed-backend runtimes keep working.
        """
        ...
