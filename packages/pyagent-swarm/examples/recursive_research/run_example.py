"""Runnable recursive-research example (plan §16.1-16.3).

Runs entirely locally with the stdlib plus this package on ``sys.path``:
no network, no provider, no PyYAML needed. Uses
:class:`~pyagent_swarm.backends.native.MockModelDriver` with canned
responses as the model driver, registers a coordinator handler (spawns a
researcher, waits, returns summary + sources) and a researcher handler
(spawns a researcher grandchild while depth < 2, waits, returns summary
+ 2 sources), runs :meth:`SwarmRuntime.run`, prints the task tree and the
result, and asserts the grandchild exists.

Usage (from the package root, ``packages/pyagent-swarm``)::

    PYTHONPATH=src python3 examples/recursive_research/run_example.py
    PYTHONPATH=src python3 examples/recursive_research/run_example.py --blueprint

``--blueprint`` loads ``research.swarm.json`` through
``SwarmRuntime.from_blueprint`` instead of building the runtime directly.
``from_spec`` already wires the canonical recursive-research handlers
for this workflow (the spec's researcher is ``deepagents`` by
declaration; the handlers are the Phase 1 native stand-in, since
DeepAgentsBackend refuses by design until Phase 4), and the blueprint
path re-registers the same handlers explicitly.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE_SRC = HERE.parent.parent / "src"
if str(PACKAGE_SRC) not in sys.path:
    sys.path.insert(0, str(PACKAGE_SRC))

from pyagent_swarm.backends.native import MockModelDriver  # noqa: E402
from pyagent_swarm.contracts import (  # noqa: E402
    AgentDefinition,
    TaskState,
)
from pyagent_swarm.runtime import (  # noqa: E402
    SwarmRuntime,
    recursive_research_coordinator_handler,
    recursive_researcher_handler,
)
from pyagent_swarm.storage import InMemoryRunStore  # noqa: E402

QUESTION = "Compare approaches to recursive delegation."
CANNED_RESPONSES = [
    "Mock model response: delegation needs bounded depth and budgets.",
    "Mock model response: admission must precede execution.",
]


def build_definitions() -> tuple[AgentDefinition, AgentDefinition]:
    coordinator = AgentDefinition.create(
        namespace="swarm",
        name="coordinator",
        version="1.0.0",
        backend="native",
        instructions="Coordinate research: spawn a researcher, wait, summarise.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )
    researcher = AgentDefinition.create(
        namespace="swarm",
        name="researcher",
        version="1.0.0",
        backend="native",
        instructions="Research a question, delegating one level deeper if useful.",
        tools=["search", "fetch"],
        protocols=("research-report/v1",),
    )
    return coordinator, researcher


# The handlers live in pyagent_swarm.runtime so the CLI `run` path uses the
# same ones; the example re-registers them explicitly here.
coordinator_handler = recursive_research_coordinator_handler
researcher_handler = recursive_researcher_handler


def build_runtime_from_blueprint() -> SwarmRuntime:
    """Load research.swarm.json, then override with the example handlers."""
    spec_path = HERE / "research.swarm.json"
    runtime = SwarmRuntime.from_blueprint(str(spec_path), store=InMemoryRunStore())
    coordinator, researcher = build_definitions()
    # The spec's definitions carry the same ids; re-registering with
    # handlers overrides the no-handler coordinator and the mock
    # researcher handler from from_spec.
    runtime.register_definition(
        coordinator, handler=coordinator_handler(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=researcher_handler(runtime, researcher)
    )
    return runtime


def build_runtime_direct() -> SwarmRuntime:
    """Build the runtime directly, with MockModelDriver canned responses."""
    driver = MockModelDriver(responses=list(CANNED_RESPONSES))
    from pyagent_swarm.backends.native import NativeBackend

    runtime = SwarmRuntime(store=InMemoryRunStore(), backend=NativeBackend(driver))
    coordinator, researcher = build_definitions()
    runtime.register_definition(
        coordinator, handler=coordinator_handler(runtime, researcher)
    )
    runtime.register_definition(
        researcher, handler=researcher_handler(runtime, researcher)
    )
    return runtime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the recursive-research example.")
    parser.add_argument(
        "--blueprint",
        action="store_true",
        help="Load research.swarm.json via SwarmRuntime.from_blueprint instead "
        "of building the runtime directly.",
    )
    args = parser.parse_args(argv)

    runtime = (
        build_runtime_from_blueprint() if args.blueprint else build_runtime_direct()
    )
    result = runtime.run(
        workflow="recursive-research",
        input={"question": QUESTION},
        idempotency_key="research-request-001",
    )
    root_task = runtime.get_task(result.task_id)
    run_id = root_task.run_id if root_task is not None else ""
    print(f"status: {result.status}")
    print(f"summary: {result.summary}")
    print(f"sources: {', '.join(result.sources)}")
    print("task tree:")
    print(runtime.task_tree_text(run_id))

    tree = runtime.task_tree(run_id)
    assert result.status == TaskState.SUCCEEDED, result
    assert tree["task"] is not None, "run has no root task"
    assert len(tree["children"]) == 1, "root must have exactly one child"
    child = tree["children"][0]
    assert len(child["children"]) == 1, "child must have exactly one grandchild"
    assert child["children"][0]["children"] == [], "grandchild must be a leaf"
    print("grandchild exists: OK (root -> child -> grandchild)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
