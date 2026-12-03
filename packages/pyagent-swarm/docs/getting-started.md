# Getting started

Run the first workflow in five minutes. Everything here runs
locally with the standard library plus this package: no network,
no provider, no keys.

## Install

```console
pip install pyagent-swarm
```

From this repository (the package lives in
`packages/pyagent-swarm` of the `pyagent` workspace):

```console
cd packages/pyagent-swarm
pip install -e ".[deepagents]"   # Deep Agents execution (optional)
pip install -e ".[postgres]"     # PostgresRunStore (optional)
```

Python 3.12 is the tested version (see
[supported-versions.md](supported-versions.md)). The base install
has no third-party runtime dependencies; the extras add
`deepagents==0.7.44` and `psycopg[binary]>=3.2,<3.4`.

## First run — in code

The recursive-research workflow: a coordinator spawns a researcher,
which spawns one deeper researcher, all under one budget. The
model is the deterministic mock driver, so this runs anywhere.

```python
from pyagent_swarm.backends.native import MockModelDriver, NativeBackend
from pyagent_swarm.contracts import AgentDefinition, TaskState
from pyagent_swarm.runtime import (
    SwarmRuntime,
    recursive_research_coordinator_handler,
    recursive_researcher_handler,
)
from pyagent_swarm.storage import InMemoryRunStore

runtime = SwarmRuntime(
    store=InMemoryRunStore(),
    backend=NativeBackend(MockModelDriver()),
)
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
runtime.register_definition(
    coordinator,
    handler=recursive_research_coordinator_handler(runtime, researcher),
)
runtime.register_definition(
    researcher,
    handler=recursive_researcher_handler(runtime, researcher),
)
result = runtime.run(
    workflow="recursive-research",
    input={"question": "Compare approaches to recursive delegation."},
    idempotency_key="quickstart-001",
)
assert result.status == TaskState.SUCCEEDED
print(result.status.value)
print(result.summary)
root = runtime.get_task(result.task_id)
print(runtime.task_tree_text(root.run_id))
```

Expected output: `succeeded`, a coordinated summary, and a
three-task tree (root → researcher → grandchild).

## First run — from a spec file

The same workflow as a blueprint. `research.swarm.json` declares
the agents, the workflow, and the limits; the CLI validates it and
runs it:

```console
pyagent-swarm validate examples/recursive_research/research.swarm.json
pyagent-swarm run examples/recursive_research/research.swarm.json --store runs.db
```

`--store` takes a SQLite file path (durable) or a Postgres DSN;
without it the run uses an in-memory store. The run prints its
result and task tree; the store keeps the run for inspection:

```console
pyagent-swarm runs list --store runs.db
pyagent-swarm tasks tree <run-id> --store runs.db
pyagent-swarm budgets show --store runs.db --run <run-id>
pyagent-swarm report --store runs.db --run <run-id> --out run.html
```

See [CLI reference](cli-reference.md) for every command and
[examples](examples.md) for the three runnable examples.

## What to read next

- [Concepts](concepts.md) — what the runtime enforces and why.
- [Capability matrix](capability-matrix.md) — what is enforced,
  what is refused, and what is not yet validated.
- [Deployment](deployment.md) — pick a deployment profile.
