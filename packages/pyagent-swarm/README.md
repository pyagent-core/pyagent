# pyagent-swarm

Governed runtime for recursive agents — bounded delegation, admission,
budget and protocol controls. This is the PyAgent Swarm package,
Phase 0–1.

## What it is

PyAgent Swarm lets one agent spawn another agent as a managed child task,
with the runtime — not the agent — enforcing:

- **Admission** — depth, descendant count, deadlines, and permissions
  (a child may only use tools its parent holds).
- **Budget** — one hierarchical allocation ledger per run; the invariant
  `settled + reserved <= root allocation` is checked on every mutation.
- **Protocol** — outputs are validated against the task's protocol
  profile (Phase 1: `research-report/v1` requires a non-empty summary
  and at least one source).
- **Lifecycle** — tasks move through `TaskLifecycle` with fencing tokens
  and version checks; cancellation propagates to owned descendants.
- **Idempotency** — reusing an idempotency key with the same input
  returns the existing handle; a different input raises
  `IdempotencyConflict`.

Phase 1 is **local-only**: the native in-process backend with registered
Python handlers or a mock model driver. Remote delegation (A2A),
MCP tools, Postgres, and Deep Agents are stubs or later phases.

## Naming

Distribution name: `pyagent-swarm`, import namespace `pyagent_swarm`,
version `0.1.0`. Renamed Dec 2, 2026 from `pyagent-mesh`, whose PyPI
name is taken (`pyagentmesh` 0.0.3, Epsilla's AgentMesh). `pyagent-swarm`
was checked Dec 2, 2026 and no PyPI project was found for it; it is not
reserved, so re-check before publication. See `BUILD_NOTES.md` in the
build root.

## Phase 0–1 scope

Implemented:

- `contracts` — task/run/attempt/receipt records, state machines,
  canonical digests (`contracts.py`).
- `policy` — `PolicyEngine` admission + `AllocationLedger` (`policy.py`).
- `protocols` — `TaskLifecycle`, `research-report/v1`, result validation
  (`protocols.py`).
- `messaging` — `EventBus`, task mailboxes, transactional outbox
  (`messaging.py`).
- `context` — isolated `ChildContext` for spawned agents (`context.py`).
- `storage` — `RunStore`, in-memory and SQLite (`storage.py`).
- `backends` — `NativeBackend` + `MockModelDriver`, structured
  `ModelDriver` (§7.4); `DeepAgentsBackend` is a refusal stub
  (`backends/`).
- `spec` — blueprint loading/compilation (`spec.py`).
- `runtime` — `SwarmRuntime` + `SwarmSession` (`runtime.py`).
- `cli` — `pyagent-swarm validate|run|agents list|tasks tree|cancel`
  (`cli.py`).

Stubs / not yet implemented:

- Deep Agents execution — `DeepAgentsBackend` always refuses with
  `SPAWN_CONTROL_UNSUPPORTED` (no supported SDK version range pinned).
- A2A remote agents and MCP tools — `integrations/` holds refusal
  stubs only.
- Postgres — the `postgres` extra exists (`psycopg[binary]`), but there
  is no Postgres `RunStore` yet; SQLite is the durable store.
- Retries, checkpoint resume, supervised deployment, retention — not
  configured (see `BUILD_NOTES.md`).

Branch note: this work is built on `feature/pyagent-swarm`, branched
from merged `main` (`67111f7e70ca0ee37e944cb1f5a2b09d15e96854`) plus the
`pyagent-dns` commit (`54eef6f263f8aba53aebfe0cb354a491a9398eb9`).

## Install

From the workspace root (the package is a workspace member):

```bash
uv pip install -e packages/pyagent-swarm
# or
pip install -e packages/pyagent-swarm
```

With dev tools:

```bash
pip install -e "packages/pyagent-swarm[dev]"
```

Python 3.11+ required. The Phase 1 core is stdlib-only; PyYAML is
optional (needed only to load `.yaml` specs — `.json` always works).

## Quickstart

```python
from pyagent_swarm import SwarmRuntime
from pyagent_swarm.contracts import (
    AgentDefinition, ChildLimits, TaskSpec,
)
from pyagent_swarm.storage import InMemoryRunStore

runtime = SwarmRuntime(store=InMemoryRunStore())

coordinator = AgentDefinition.create(
    namespace="swarm", name="coordinator", version="1.0.0",
    backend="native", instructions="Coordinate research.",
    tools=["search", "fetch"], protocols=("research-report/v1",),
)
researcher = AgentDefinition.create(
    namespace="swarm", name="researcher", version="1.0.0",
    backend="native", instructions="Research a question.",
    tools=["search", "fetch"], protocols=("research-report/v1",),
)

def researcher_handler(context, task):
    if task.depth < 2:
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(input={"question": context.task_input["question"]},
                     protocol="research-report/v1"),
            limits=ChildLimits(max_tokens=5000),
        )
        child = session.wait([handle], mode="all")[0]
        return {"summary": f"Researched: {child.summary}",
                "sources": ["https://example.org/source-1"]}
    return {"summary": "Leaf research.",
            "sources": ["https://example.org/source-1"]}

def coordinator_handler(context, task):
    session = runtime.session_for(task)
    handle = session.spawn(
        researcher,
        TaskSpec(input={"question": context.task_input["question"]},
                 protocol="research-report/v1"),
        limits=ChildLimits(max_tokens=20000),
    )
    child = session.wait([handle], mode="all")[0]
    return {"summary": f"Coordinated: {child.summary}",
            "sources": ["https://example.org/source-1"]}

runtime.register_definition(coordinator, handler=coordinator_handler)
runtime.register_definition(researcher, handler=researcher_handler)

result = runtime.run(
    workflow="recursive-research",
    input={"question": "Compare approaches to recursive delegation."},
    idempotency_key="research-request-001",
)
print(result.status, result.summary)
run_id = runtime.get_task(result.task_id).run_id
print(runtime.task_tree_text(run_id))
```

A runnable version of this lives in
`examples/recursive_research/run_example.py`.

## CLI

```bash
pyagent-swarm validate research.swarm.yaml
pyagent-swarm run research.swarm.yaml --workflow research --input-file request.json
pyagent-swarm agents list --spec research.swarm.yaml
pyagent-swarm tasks tree RUN_ID --store .pyagent-swarm/runs.db
pyagent-swarm tasks cancel TASK_ID --store .pyagent-swarm/runs.db --reason "Request withdrawn"
```

## Package layout

```
src/pyagent_swarm/
  __init__.py      public surface (SwarmRuntime, SwarmSession, contracts)
  runtime.py       SwarmRuntime + SwarmSession (the governed runtime)
  contracts.py     records, state machines, errors, digests
  policy.py        PolicyEngine admission + AllocationLedger
  protocols.py     TaskLifecycle, research-report/v1, validation
  messaging.py     EventBus, Mailbox, Outbox, MailboxRouter
  context.py       isolated ChildContext, redaction, summaries
  storage.py       RunStore, InMemoryRunStore, SqliteRunStore
  backends/        AgentBackend, NativeBackend, MockModelDriver,
                   DeepAgentsBackend (refusal stub)
  integrations/    A2A / MCP refusal stubs
  spec.py          SwarmSpec/SwarmPlan, load_spec_file, compile_spec
  cli.py           pyagent-swarm console entry point
tests/             pytest suite (stdlib only, no network)
examples/
  recursive_research/   §16.1 blueprint (YAML + JSON) + runnable example
```

## Tests

```bash
pytest packages/pyagent-swarm/tests -q
```

## Key rules for contributors

- Every descendant goes through `SwarmRuntime.spawn_child` — the single
  admission path. No handler may start work without it.
- A child may only use tools its parent holds (checked in `spawn_child`
  via `PolicyEngine.check_permissions`).
- Budget is enforced by the ledger, never by telemetry: a failed
  reservation raises `BudgetError` and creates no task.
- Handlers take `(context, task)` and return a result dict. A handler
  that raises is reported as a failed task, not a crashed worker.
- `Task` records carry only an input digest; the raw input travels in
  the child's isolated `ChildContext`.
