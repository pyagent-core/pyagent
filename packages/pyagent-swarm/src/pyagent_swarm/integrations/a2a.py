"""A2A remote delegation — explicit STUB (plan §15.1).

No A2A version is pinned, so no remote delegation is enabled and no
network connection is ever made. State mapping is implemented because
it is pure data translation with no network or trust implications;
:meth:`RemoteAgentClient.delegate` always refuses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import NoReturn

from pyagent_swarm.contracts import (
    A2A_UNSUPPORTED,
    TaskState,
    UnsupportedCapabilityError,
)

__all__ = [
    "ENFORCEMENT_BOUNDARY",
    "SUPPORTED_A2A_VERSIONS",
    "AgentCard",
    "RemoteAgentClient",
    "map_local_state",
    "map_remote_state",
]

#: No A2A version is pinned (§15.1); the pin is still to be decided.
SUPPORTED_A2A_VERSIONS: tuple = ()

#: The enforcement boundary this client advertises (plan §15.1): remote
#: agents run under contract only — no transitive descendant control is
#: assumed from a remote capability claim.
ENFORCEMENT_BOUNDARY = "external contract-only execution"

_LOCAL_TO_REMOTE: dict[TaskState, str] = {
    TaskState.SUCCEEDED: "completed",
    TaskState.FAILED: "failed",
    TaskState.CANCELLED: "canceled",
    TaskState.RUNNING: "working",
    TaskState.PENDING: "submitted",
    TaskState.IN_DOUBT: "unknown",
}

_REMOTE_TO_LOCAL: dict[str, TaskState] = {
    "completed": TaskState.SUCCEEDED,
    "failed": TaskState.FAILED,
    "canceled": TaskState.CANCELLED,
    "cancelled": TaskState.CANCELLED,
    "working": TaskState.RUNNING,
    "submitted": TaskState.PENDING,
    "unknown": TaskState.IN_DOUBT,
}


@dataclass
class AgentCard:
    """An A2A Agent Card describing one remote agent."""

    name: str = ""
    url: str = ""
    version: str = ""
    capabilities: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)


class RemoteAgentClient:
    """Client for one remote agent, identified by its Agent Card.

    Constructing the client only stores the card and tenant; it does
    NOT connect to the remote agent. Local task IDs are kept separate
    from remote task and context IDs.
    """

    enforcement_boundary: str = ENFORCEMENT_BOUNDARY

    def __init__(self, card: AgentCard, tenant: str) -> None:
        self.card = card
        self.tenant = tenant

    def delegate(self, task_payload: dict) -> NoReturn:
        """Refuse remote delegation: no A2A version is pinned."""
        raise UnsupportedCapabilityError(
            diagnostic_code=A2A_UNSUPPORTED,
            capability="remote_delegation",
            message="remote delegation is not enabled — no A2A version pinned",
        )

    @staticmethod
    def map_local_state(state: TaskState) -> str:
        """Map a local :class:`TaskState` to its A2A task-state string."""
        return _LOCAL_TO_REMOTE.get(state, "unknown")

    @staticmethod
    def map_remote_state(remote: str) -> TaskState:
        """Map an A2A task-state string back to a local :class:`TaskState`.

        Unknown remote states map to ``IN_DOUBT``: an unrecognised
        remote outcome must never be read as success or failure.
        """
        return _REMOTE_TO_LOCAL.get(remote.strip().lower(), TaskState.IN_DOUBT)


def map_local_state(state: TaskState) -> str:
    """Map a local :class:`TaskState` to its A2A task-state string."""
    return RemoteAgentClient.map_local_state(state)


def map_remote_state(remote: str) -> TaskState:
    """Map an A2A task-state string back to a local :class:`TaskState`."""
    return RemoteAgentClient.map_remote_state(remote)
