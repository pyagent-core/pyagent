"""Ids derived from what they name, so identical runs produce identical ids."""

from __future__ import annotations

from typing import Any

from pyagent_conformance.hashing import digest


def derive_id(prefix: str, *parts: Any) -> str:
    """``<prefix>-<16 hex chars>`` from the canonical JSON of ``parts``."""
    return f"{prefix}-{digest(list(parts)).removeprefix('sha256:')[:16]}"


def run_id_for(scenario_id: str, adapter_name: str) -> str:
    """A replay is the same run, so the id does not depend on the attempt."""
    return derive_id("run", scenario_id, adapter_name)


def effect_id_for(idempotency_key: str) -> str:
    return derive_id("effect", idempotency_key)
