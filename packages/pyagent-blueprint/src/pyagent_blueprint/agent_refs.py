"""Find the agent names referenced by a workflow's ``agents:`` mapping."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

# Keys of a list entry (`teams:`, `layers:`, blackboard `agents:`) whose values
# are labels or state keys, not agent refs.
_NON_REF_ENTRY_KEYS = frozenset({"name", "reads", "writes"})


def iter_agent_refs(
    value: Any, path: str, *, list_entry: bool = False
) -> Iterator[tuple[str, str]]:
    """Yield ``(dotted path, agent name)`` for every agent ref nested in `value`."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            yield from iter_agent_refs(item, f"{path}.{index}", list_entry=True)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not (list_entry and key in _NON_REF_ENTRY_KEYS):
                yield from iter_agent_refs(item, f"{path}.{key}")
