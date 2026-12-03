"""PyAgent Swarm — public package surface (component A).

Distribution name: ``pyagent-swarm``, version 0.1.0.

NOTE: renamed Dec 2, 2026 from ``pyagent-mesh`` — that PyPI name is
taken (``pyagentmesh`` 0.0.3, Epsilla's AgentMesh). ``pyagent-swarm``
was checked Dec 2, 2026 and no PyPI project was found for it; it is
not reserved, so re-check before publication.
"""

from pyagent_swarm.backends import DeepAgentsBackend
from pyagent_swarm.cancellation import CancellationManager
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
from pyagent_swarm.effects import EffectTracker
from pyagent_swarm.integrations.a2a import A2AServer, RemoteAgentClient
from pyagent_swarm.integrations.mcp import MCPGateway
from pyagent_swarm.postgres_store import PostgresRunStore
from pyagent_swarm.registry import Registry
from pyagent_swarm.retention import RetentionJob
from pyagent_swarm.runtime import SwarmRuntime, SwarmSession
from pyagent_swarm.supervised import SupervisedWorkerProfile
from pyagent_swarm.workers import LeaseManager, RetryPolicy

__version__ = "0.1.0"

__all__ = [
    "A2AServer",
    "AdmissionError",
    "AgentDefinition",
    "AgentInstance",
    "AgentRegistration",
    "AttemptState",
    "BudgetError",
    "CancellationManager",
    "Capability",
    "ChildLimits",
    "DeepAgentsBackend",
    "EffectStatus",
    "EffectTracker",
    "IdempotencyConflict",
    "LeaseManager",
    "MCPGateway",
    "PostgresRunStore",
    "ProtocolError",
    "Registry",
    "RemoteAgentClient",
    "RetentionJob",
    "RetryPolicy",
    "Run",
    "RunLimits",
    "SettlementStatus",
    "SupervisedWorkerProfile",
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
