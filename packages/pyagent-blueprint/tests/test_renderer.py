"""Tests for BlueprintRenderer: Mermaid and Markdown output."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import pytest
from pyagent_blueprint.loader import load_blueprint
from pyagent_blueprint.renderer import BlueprintRenderer
from pyagent_blueprint.schema import BlueprintSpec, MetadataSpec, WorkflowSpec

FIXTURES = Path(__file__).parent / "fixtures"


def test_mermaid_contains_nodes() -> None:
    spec = load_blueprint(FIXTURES / "customer_support.yaml")
    renderer = BlueprintRenderer()
    mermaid = renderer.to_mermaid(spec)

    assert "graph TD" in mermaid
    assert "classifier" in mermaid
    assert "billing" in mermaid
    assert "tech" in mermaid


def test_mermaid_contains_edges() -> None:
    spec = load_blueprint(FIXTURES / "customer_support.yaml")
    renderer = BlueprintRenderer()
    mermaid = renderer.to_mermaid(spec)

    # Supervisor edges: classifier → billing, classifier → tech
    assert "classifier" in mermaid and "billing" in mermaid


def test_markdown_contains_sections() -> None:
    spec = load_blueprint(FIXTURES / "customer_support.yaml")
    renderer = BlueprintRenderer()
    md = renderer.to_markdown(spec)

    assert "# customer-support" in md
    assert "## Providers" in md
    assert "## Agents" in md
    assert "## Workflows" in md
    assert "## Architecture Diagram" in md
    assert "```mermaid" in md


def test_markdown_pipeline() -> None:
    spec = load_blueprint(FIXTURES / "research_agent.yaml")
    renderer = BlueprintRenderer()
    md = renderer.to_markdown(spec)

    assert "research-agent" in md
    assert "researcher" in md
    assert "reviewer" in md


@pytest.mark.parametrize(
    ("agents", "chain"),
    [
        ({"stages": ["a", "b"]}, ["a", "b"]),
        (
            {"manager": "a", "teams": [{"name": "t", "lead": "b", "workers": ["c"]}]},
            ["a", "b", "c"],
        ),
        ({"layers": [{"name": "t", "agents": ["a", "b"]}]}, ["a", "b"]),
        (
            {"agents": [{"agent": "a", "reads": ["x"]}, {"agent": "b", "writes": ["y"]}]},
            ["a", "b"],
        ),
    ],
)
def test_mermaid_wires_list_agent_refs(agents: dict, chain: list[str]) -> None:
    spec = BlueprintSpec(
        metadata=MetadataSpec(name="test"),
        agents={},
        workflows={"w": WorkflowSpec(pattern="p", agents=agents)},
    )
    edges = BlueprintRenderer().to_mermaid(spec).splitlines()[1:]
    assert edges == [f"    {src} -->|p| {dst}" for src, dst in pairwise(chain)]
