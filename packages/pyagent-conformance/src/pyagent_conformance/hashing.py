"""Canonical JSON, digests, and an order-independent digest of a causal event graph."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


def _normalize(value: Any) -> Any:
    """Reduce ``value`` to plain JSON types with one spelling per number."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical JSON cannot represent NaN or infinity")
        return int(value) if value.is_integer() else value
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("canonical JSON requires string keys")
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    # Never fall back to repr(): it can embed memory addresses and secrets.
    raise TypeError(f"canonical JSON cannot represent {type(value).__name__}")


def canonical_json(value: Any) -> bytes:
    """Serialize ``value`` with sorted keys, no whitespace and normalized numbers."""
    return json.dumps(
        _normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value: Any) -> str:
    """``sha256:<hex>`` of the canonical JSON of ``value``."""
    return f"sha256:{hashlib.sha256(canonical_json(value)).hexdigest()}"


def topological_order(causes: Mapping[str, Sequence[str]]) -> list[str]:
    """Order node ids so every cause precedes its effects.

    Raises:
        ValueError: If a cause is unknown or the graph contains a cycle.
    """
    pending: dict[str, int] = {}
    children: dict[str, list[str]] = {node: [] for node in causes}
    for node, parents in causes.items():
        for parent in parents:
            if parent not in children:
                raise ValueError(f"event {node!r} is caused by unknown event {parent!r}")
            children[parent].append(node)
        pending[node] = len(parents)

    ready = [node for node, count in pending.items() if count == 0]
    order: list[str] = []
    while ready:
        node = ready.pop()
        order.append(node)
        for child in children[node]:
            pending[child] -= 1
            if pending[child] == 0:
                ready.append(child)
    if len(order) != len(causes):
        raise ValueError("causal links between events contain a cycle")
    return order


def graph_signatures(content: Mapping[str, Any], causes: Mapping[str, Sequence[str]]) -> list[str]:
    """One signature per node, sorted, independent of ids and emission order.

    A node's signature covers its own content, everything that led to it and
    everything it led to. Concurrent events can therefore be recorded in any
    order without changing the result, while a change to what caused what does.
    """
    order = topological_order(causes)
    children: dict[str, list[str]] = {node: [] for node in causes}
    for node, parents in causes.items():
        for parent in parents:
            children[parent].append(node)

    own = {node: digest(content[node]) for node in causes}
    up: dict[str, str] = {}
    for node in order:
        up[node] = digest([own[node], sorted(up[parent] for parent in causes[node])])
    down: dict[str, str] = {}
    for node in reversed(order):
        down[node] = digest([own[node], sorted(down[child] for child in children[node])])
    return sorted(digest([up[node], down[node]]) for node in causes)
