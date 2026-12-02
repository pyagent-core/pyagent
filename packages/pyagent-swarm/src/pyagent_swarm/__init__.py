"""PyAgent Swarm — public package surface (component A).

Distribution name: ``pyagent-swarm``, version 0.1.0.

NOTE: renamed Dec 2, 2026 from ``pyagent-mesh`` — that PyPI name is
taken (``pyagentmesh`` 0.0.3, Epsilla's AgentMesh). ``pyagent-swarm``
was checked Dec 2, 2026 and no PyPI project was found for it; it is
not reserved, so re-check before publication.
"""

from pyagent_swarm.contracts import (
    AdmissionError,
    AgentDefinition,
    AgentInstance,
    AgentRegistration,
    AttemptState,
    BudgetError,
    Capability,
    ChildLimits,
    EffectStatus,
    IdempotencyConflict,
    ProtocolError,
    Run,
    RunLimits,
    SettlementStatus,
    SwarmError,
    Task,
    TaskAttempt,
    TaskHandle,
    TaskResult,
    TaskSpec,
    TaskState,
    UnsupportedCapabilityError,
    canonical_digest,
    new_id,
    utcnow,
)
from pyagent_swarm.runtime import SwarmRuntime, SwarmSession

__version__ = "0.1.0"

__all__ = [
    "AdmissionError",
    "AgentDefinition",
    "AgentInstance",
    "AgentRegistration",
    "AttemptState",
    "BudgetError",
    "Capability",
    "ChildLimits",
    "EffectStatus",
    "IdempotencyConflict",
    "ProtocolError",
    "Run",
    "RunLimits",
    "SettlementStatus",
    "SwarmError",
    "SwarmRuntime",
    "SwarmSession",
    "Task",
    "TaskAttempt",
    "TaskHandle",
    "TaskResult",
    "TaskSpec",
    "TaskState",
    "UnsupportedCapabilityError",
    "__version__",
    "canonical_digest",
    "new_id",
    "utcnow",
]
