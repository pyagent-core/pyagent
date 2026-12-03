"""SwarmSpec / SwarmPlan: blueprint validation and compilation (plan §16.1).

A spec file (JSON, or YAML when PyYAML is installed) describes a
workflow, its limits, its agents, and its protocol. :func:`compile_spec`
validates it and resolves it into a :class:`SwarmPlan` the runtime can
execute.

Distribution note: the distribution is ``pyagent-swarm`` (namespace
``pyagent_swarm``, version 0.1.0), renamed Dec 2, 2026 from
``pyagent-mesh`` because that PyPI name is taken (``pyagentmesh``
0.0.3, Epsilla's AgentMesh). ``pyagent-swarm`` was checked Dec 2,
2026 and no PyPI project was found for it; it is not reserved, so
re-check before publication.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # PyYAML is optional; JSON specs always work.
    yaml = None  # type: ignore[assignment]

from pyagent_swarm.contracts import (
    AgentDefinition,
    RunLimits,
    SwarmError,
    canonical_digest,
)
from pyagent_swarm.protocols import ProtocolProfile, research_report_v1

__all__ = [
    "SwarmPlan",
    "SwarmSpec",
    "compile_spec",
    "default_recursive_research_spec",
    "load_spec_file",
]

#: Spec limit keys (§16.1), defaulted from RunLimits so the two stay in sync.
_LIMIT_KEYS = (
    "max_depth",
    "max_descendants",
    "max_active_executions",
    "max_attempts_per_task",
    "total_tokens",
    "deadline_seconds",
)
_DEFAULT_LIMITS: dict[str, int] = {
    key: getattr(RunLimits(), key) for key in _LIMIT_KEYS
}

#: Plausible ranges for the known limits ("within RunLimits ranges"):
#: every limit must be a positive integer, bounded well above the §16.1
#: defaults. Unknown limit keys are passed through unvalidated.
_LIMIT_RANGES: dict[str, tuple[int, int]] = {
    "max_depth": (1, 32),
    "max_descendants": (0, 100_000),
    "max_active_executions": (1, 1024),
    "max_attempts_per_task": (1, 10),
    "total_tokens": (1, 100_000_000),
    "total_cost_minor": (0, 1_000_000_000),
    "deadline_seconds": (1, 86_400),
}


@dataclass
class SwarmSpec:
    """A swarm blueprint as written (§16.1): flat fields, ``swarm`` optional.

    Defaults are the §16.1 recursive-research values. :func:`compile_spec`
    reads the raw spec dict (flat fields, with ``swarm`` sub-dict fallback)
    rather than this class; this dataclass is the typed view of the same
    shape.
    """

    api_version: str = "pyagent/v2alpha1"
    workflow: str = "recursive-research"
    version: str = "1.0.0"
    provider_model: str = "YOUR_TOOL_CAPABLE_MODEL"
    mode: str = "managed"
    storage: str = "sqlite"
    storage_path: str = ".pyagent-swarm/runs.db"
    context: str = "isolated"
    limits: dict[str, int] = field(default_factory=lambda: dict(_DEFAULT_LIMITS))
    agents: list[dict[str, Any]] = field(default_factory=list)
    protocol: str = "research-report/v1"
    children_ownership: str = "structured"
    on_parent_cancel: str = "cancel"
    requires: list[str] = field(
        default_factory=lambda: [
            "spawn_admission",
            "tool_admission",
            "usage_accounting",
        ]
    )


@dataclass
class SwarmPlan:
    """A compiled spec: resolved definitions, protocol, limits, digest."""

    spec_digest: str
    workflow: str
    version: str
    agents: list[AgentDefinition]
    protocol: ProtocolProfile
    limits: dict[str, int]
    storage_path: str


def _resolve_protocol(protocol_id: str) -> ProtocolProfile:
    """Return the profile for ``protocol_id`` or refuse unknown protocols."""
    if protocol_id != "research-report/v1":
        raise SwarmError(f"unsupported protocol: {protocol_id!r}")
    profile = research_report_v1()
    claimed = getattr(profile, "id", getattr(profile, "protocol_id", protocol_id))
    if claimed != protocol_id:
        raise SwarmError(
            f"protocol profile mismatch: expected {protocol_id!r}, got {claimed!r}"
        )
    return profile


def _validated_limits(raw: Any) -> dict[str, int]:
    """Merge ``raw`` limits over the §16.1 defaults and range-check them."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SwarmError("spec limits must be a mapping")
    limits = dict(_DEFAULT_LIMITS)
    for key, value in raw.items():
        limits[key] = value
    for key, (low, high) in _LIMIT_RANGES.items():
        if key not in limits:
            continue
        value = limits[key]
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or not low <= value <= high
        ):
            raise SwarmError(
                f"limit {key!r} must be an integer in [{low}, {high}], "
                f"got {value!r}"
            )
    return limits


def compile_spec(spec: dict[str, Any]) -> SwarmPlan:
    """Validate a raw spec dict and compile it into a :class:`SwarmPlan`.

    Validates the ``api_version`` prefix, a non-empty workflow,
    a non-empty agents list (each entry with ``name``, ``backend`` and
    ``protocol``), and the limits ranges; resolves the protocol
    profile and one :class:`AgentDefinition` per agent. ``may_spawn``
    entries are descriptive only — the definition carries no spawn
    list; spawn permission is a runtime admission decision.
    """
    if not isinstance(spec, dict):
        raise SwarmError("spec must be a mapping")
    api_version = spec.get("api_version", "")
    if not isinstance(api_version, str) or not api_version.startswith("pyagent/"):
        raise SwarmError(
            f"unsupported api_version: {api_version!r} (expected 'pyagent/...')"
        )
    workflow = spec.get("workflow", "")
    if not isinstance(workflow, str) or not workflow:
        raise SwarmError("spec workflow must be a non-empty string")
    version = str(spec.get("version", "1.0.0"))
    swarm = spec.get("swarm", {})
    if swarm is None:
        swarm = {}
    if not isinstance(swarm, dict):
        raise SwarmError("spec 'swarm' section must be a mapping")
    agents_raw = spec.get("agents")
    if not isinstance(agents_raw, list) or not agents_raw:
        raise SwarmError("spec agents must be a non-empty list")
    protocol_id = spec.get("protocol", "research-report/v1")
    if not isinstance(protocol_id, str) or not protocol_id:
        raise SwarmError("spec protocol must be a non-empty string")
    protocol = _resolve_protocol(protocol_id)
    limits = _validated_limits(spec.get("limits", {}))
    definitions: list[AgentDefinition] = []
    for agent in agents_raw:
        if not isinstance(agent, dict):
            raise SwarmError(f"spec agent entries must be mappings, got {agent!r}")
        for key in ("name", "backend", "protocol"):
            if not agent.get(key):
                raise SwarmError(f"spec agent entry is missing {key!r}: {agent!r}")
        tools_raw = agent.get("tools") or []
        if isinstance(tools_raw, str):
            tools_raw = [tools_raw]
        definitions.append(
            AgentDefinition.create(
                namespace="swarm",
                name=str(agent["name"]),
                version=str(agent.get("version", "1.0.0")),
                backend=str(agent["backend"]),
                instructions=str(agent.get("instructions", "")),
                tools=tuple(tools_raw),
                protocols=(str(agent.get("protocol") or protocol_id),),
            )
        )
    storage_path = str(
        swarm.get("storage_path", spec.get("storage_path", ".pyagent-swarm/runs.db"))
    )
    return SwarmPlan(
        spec_digest=canonical_digest(spec),
        workflow=workflow,
        version=version,
        agents=definitions,
        protocol=protocol,
        limits=limits,
        storage_path=storage_path,
    )


def load_spec_file(path: str | Path) -> dict[str, Any]:
    """Load a spec file: ``.json`` always works, ``.yaml``/``.yml`` need PyYAML."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    elif suffix in (".yaml", ".yml"):
        if yaml is None:
            raise SwarmError("PyYAML is not installed — use a .json spec file")
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    else:
        raise SwarmError(
            f"unsupported spec file type: {path.suffix!r} (use .json or .yaml)"
        )
    if data is None:
        raise SwarmError(f"spec file is empty: {path}")
    if not isinstance(data, dict):
        raise SwarmError(f"spec file must contain a mapping: {path}")
    return data


def default_recursive_research_spec() -> dict[str, Any]:
    """The §16.1 recursive-research example spec.

    The researcher agent declares the ``deepagents`` backend, which will
    refuse until the Deep Agents spike lands; for the runnable example
    the runtime maps researcher definitions to native with a mock driver
    (see ``SwarmRuntime.from_spec``). The spec itself stays honest about
    the intended backend.
    """
    return {
        "api_version": "pyagent/v2alpha1",
        "workflow": "recursive-research",
        "version": "1.0.0",
        "provider_model": "YOUR_TOOL_CAPABLE_MODEL",
        "swarm": {
            "mode": "managed",
            "storage": "sqlite",
            "storage_path": ".pyagent-swarm/runs.db",
            "context": "isolated",
        },
        "limits": dict(_DEFAULT_LIMITS),
        "children_ownership": "structured",
        "on_parent_cancel": "cancel",
        "requires": ["spawn_admission", "tool_admission", "usage_accounting"],
        "protocol": "research-report/v1",
        "completion_validator": "source-reference-check/v1",
        "agents": [
            {
                "name": "coordinator",
                "backend": "native",
                "protocol": "research-report/v1",
                "may_spawn": ["researcher"],
            },
            {
                "name": "researcher",
                "backend": "deepagents",
                "protocol": "research-report/v1",
                "may_spawn": ["researcher"],
            },
        ],
    }
