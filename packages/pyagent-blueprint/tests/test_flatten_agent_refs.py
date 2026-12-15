"""Tests for `flatten_agent_refs`, shared by the reference and integration adapters."""

from __future__ import annotations

import pytest
from pyagent_blueprint.adapters.reference._common import flatten_agent_refs


@pytest.mark.parametrize(
    ("agents", "refs"),
    [
        ({"agent": "solo"}, ["solo"]),
        ({"stages": {"first": "a", "second": "b"}}, ["a", "b"]),
        ({"stages": ("a", "b")}, ["a", "b"]),
        (
            {"manager": "m", "teams": [{"name": "t", "lead": "a", "workers": ["b"]}]},
            ["m", "a", "b"],
        ),
        ({"layers": [{"name": "t", "agents": ["a", "b"]}]}, ["a", "b"]),
        ({"agents": [{"agent": "a", "reads": ["x"], "writes": ["y"]}]}, ["a"]),
        ({"routes": {"name": "a"}}, ["a"]),
    ],
)
def test_flatten_agent_refs(agents: dict, refs: list[str]) -> None:
    assert flatten_agent_refs(agents) == refs
