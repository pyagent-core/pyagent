# pyagent-swarm

Governed runtime for recursive agents — bounded delegation, admission,
budget and protocol controls. This is the PyAgent Swarm package,
Phases 0–6 (all phases implemented).

## What it is

PyAgent Swarm lets one agent spawn another agent as a managed child task,
with the runtime — not the agent — enforcing (the run deadline cancels
cooperatively: a handler already running is not killed):

- **Admission** — depth, descendant count, deadlines, and permissions
  (a child may only use tools its parent holds).
- **Budget** — one hierarchical allocation ledger per run; the invariant
  `settled + reserved <= root allocation` is checked on every mutation.
- **Protocol** — outputs are validated against the task's protocol
  profile (Phase 1: `research-report/v1` requires a non-empty summary
  and at least one source).
- **Lifecycle** — tasks move through `TaskLifecycle` with fencing tokens
  and version checks; cancellation propagates to owned descendants.
- **Idempotency** — a parent reusing a key with the same definition and
  input gets the existing handle; anything else under that key raises
  `IdempotencyConflict`. Keys and budgets are rebuilt from the store
  after a restart.

Phase 1 execution is **local-only**: the native in-process backend
with registered Python handlers or a mock model driver. Deep Agents
execution is real (Phase 4, `backends/deepagents.py`, pinned
`deepagents==0.7.44`); Postgres is implemented in Phase 3; remote
delegation (A2A) and MCP tools are implemented in `integrations/`
(Phase 5, see below) as standalone clients — `SwarmSession.delegate`
itself still resolves local registrations only.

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
  `ModelDriver` (§7.4); `DeepAgentsBackend` (Phase 4, governed Deep
  Agents execution, `backends/`).
- `spec` — blueprint loading/compilation (`spec.py`).
- `runtime` — `SwarmRuntime` + `SwarmSession` (`runtime.py`).
- `cli` — `pyagent-swarm validate|run|agents list|tasks tree|cancel`
  (`cli.py`).

No stubs remain in the shipped code. What is still missing or
unvalidated lives in `OPEN_ITEMS.md` at the build root (async Deep
Agents subagents, exactly-once A2A execution across a server restart,
TLS on A2A, multi-host workers, real provider models).

## Phase 2 — Registration, protocols, communication

Implemented in `src/pyagent_swarm/` (stdlib only, no new dependencies;
documented in `docs/phase-2-registration.md`):

- **Registration** (`registry.py`) — `Registry` with HMAC-SHA256
  bootstrap admission (single-use, short-lived tokens; forged,
  expired, replayed, and wrong-tenant tokens rejected), registration
  leases with renewal/heartbeat, incarnation identity (re-registration
  after expiry bumps the incarnation), readiness, and capability
  discovery: hard filters (tenant visibility, authorization,
  protocol/schema compatibility, approved definitions, readiness,
  lease validity, endpoint policy, verified — never merely advertised
  — capabilities) applied before ranking by relevance and load.
  Cache entries never outlive their registration leases. Expired
  registrations are excluded from discovery and their commits are
  fenced via `check_commit_allowed()`.
- **Protocols** (`protocols.py`) — `ProtocolProfile` message schemas
  with a real small JSON-schema-style validator (`validate_schema`:
  types, required fields, enums, `minLength`/`maxLength`,
  `minItems`/`maxItems`, `minimum`/`maximum`, `properties`,
  `items`); a transition-validator registry that only accepts
  callable, reviewed code (agent-supplied descriptions can never
  become validators); and completion gates — a transition to a
  terminal protocol state fails when required evidence is absent
  (`ProtocolStateMachine`, `check_completion_gate`).
- **Messaging** (`messaging.py`) — explicit `PeerGrant` peer edges
  (default is parent-child only; grants are kind-scoped, expirable,
  revocable); cursor-based durable subscriptions
  (`SubscriptionRegistry`, cursors persisted through the store's
  checkpoint table); bounded delivery (`Mailbox`: max messages, max
  bytes, max message bytes, max retries with dead-lettering, message
  lifetime/TTL with expiry purge); idempotency conflicts on
  same-key/different-payload reuse.
- **Context** (`context.py`) — an `ObligationRegistry` that lives
  outside compressed model history, `compress_context()` that provably
  preserves task handles, permissions, pending messages, budgets, and
  obligations (`verify_preserved()` checks every field), and
  `ArtifactRef` references with provenance, sensitivity, and
  tenant-scoped access (`check_artifact_access()`).
- **Policy** (`policy.py`) — `PolicyEngine` accepts an optional
  registry; when wired in, admission requires a live, ready
  registration for the child's definition digest in the parent's
  tenant.
- **CLI** (`cli.py`) — standalone inspection commands:
  `agents list --registry PATH`, `leases list --registry PATH`,
  `mailboxes list --store PATH --run RUN_ID`, `budgets show --store
  PATH --run RUN_ID`.

Wired into the runtime (integration): `SwarmRuntime(registry=...)`
passes the registry to the per-run `PolicyEngine`, so delegation to
an unregistered definition is refused on the spawn path; every task
is registered with the `MailboxRouter`'s task tree. Proven by
`tests/test_integration.py`. Subscription cursors persist via the
checkpoint table; a dedicated subscriptions table is not implemented.

## Phase 3 — Durable supervised execution

Implemented in `src/pyagent_swarm/` (documented in
`docs/phase-3-durability.md`, runbooks in `docs/runbooks/`):

- **Postgres store** (`postgres_store.py`) — `PostgresRunStore`
  implements the same `RunStore` interface as the in-memory and
  SQLite stores, on real PostgreSQL via `psycopg`
  (`psycopg[binary]>=3.2`, validated against live PostgreSQL
  16.15). Ordered, idempotent, reversible migrations
  (`001_initial` through `004_cancellations`, recorded in
  `schema_migrations`); atomic reservations with a per-run
  advisory lock so `settled + reserved <= root` holds under
  concurrency; inbox/outbox persistence and checkpoint
  references. The `postgres` extra already existed in
  `pyproject.toml`; no new dependency was added.
- **Worker leasing** (`workers.py`) — `LeaseManager` with
  monotonic fencing tokens (stale-token commits raise
  `FencedError` and the attempt is persisted `FENCED`),
  acquire/renew/release/expiry, restart recovery
  (`recover_worker` resumes committed work without duplicating
  it and reports the run allocation), bounded retries with
  exponential backoff + jitter and a max-attempts cap that
  consumes the same run allocation, and reconciliation that
  marks unestablishable outcomes `IN_DOUBT`.
- **Effect intents** (`effects.py`) — `EffectTracker` with stable
  logical operation IDs and canonical input digests;
  dispatch-then-settle from destination evidence; usage
  settlement; an unknown external effect enters `IN_DOUBT` and
  a second dispatch is refused — it is never repeated
  automatically. Leaving `IN_DOUBT` requires an explicit,
  authorized resolution (`resolve_in_doubt`, audited).
- **Supervised workers** (`supervised.py`) — gateway-only
  credentials (`GatewayCredentialBroker`: the worker holds an
  opaque handle, never the secret), resource limits enforced on
  a real subprocess (`RLIMIT_AS` / `RLIMIT_CPU` / wall clock;
  the memory limit is not enforced on macOS),
  and allowlist-based egress (`EgressGate`: non-allowlisted
  destinations denied and audited).
- **Cancellation** (`cancellation.py`) — the intent is persisted
  first, propagated, and confirmed only after a worker
  acknowledgement or a fencing/termination proof; otherwise the
  record is `uncertain`, never `confirmed`.
- **Retention** (`retention.py`) — `RetentionJob` with a dry-run
  mode and a `RetentionReport`; receipts, `IN_DOUBT` effects,
  unconfirmed cancellations, and pending outbox messages are
  never deleted.
- **Runbooks** (`docs/runbooks/`) — cancellation, failure,
  migration, retention, and recovery, each paired with the real
  runnable procedure.

Wired into the runtime (integration): a Postgres DSN as the plan's
`storage_path` — or as CLI `run --store <DSN>` — selects
`PostgresRunStore` (`SwarmRuntime._store_for_plan`, proven by
`tests/test_integration.py` against a live server). No live
multi-host worker deployment or container supervision profile was
exercised — see `docs/phase-3-durability.md` for the full list.

## Phase 4 — Deep Agents integration

Implemented in `src/pyagent_swarm/backends/deepagents.py` (requires
the `deepagents` extra; documented in
`docs/phase-4-deepagents.md`, spike results in
`examples/deepagents_interop/SPIKE.md`):

- **Real `DeepAgentsBackend`** against pinned `deepagents==0.7.44`
  (PyPI re-checked 2026-12-02; any other installed version refuses
  with `SPAWN_CONTROL_UNSUPPORTED`). The SDK default
  `general-purpose` subagent is disabled via a harness profile and
  `task` / `execute` are excluded; filesystem writes (including
  `edit_file` / `delete`) are denied by permission rule; reads stay
  allowed against the ephemeral state backend.
- **Governed delegation** — the only delegation tool the agent sees
  is `swarm_spawn`, bound to the current Swarm task; every call goes
  through the host-wired delegate (`SwarmSession.spawn` + `wait`), so
  admission, permissions, and the run ledger apply. Caller-supplied
  synchronous subagents and async subagents are refused at
  construction with `SPAWN_CONTROL_UNSUPPORTED`; SDK-native nesting
  is refused by the SDK's own fork middleware.
- **Accounting & reconciliation** — usage reported exactly once per
  attempt (single receipt id); repeat `execute` for a completed
  attempt returns the recorded result without re-running;
  `reconcile()` returns the recorded outcome from the persisted
  backend execution id; interrupted runs resume from their
  checkpoint; typed `swarm.backend.deepagents.*` events for progress,
  delegation, usage, interruption, and cancellation.
- **Example** (`examples/deepagents_interop/`) — native coordinator
  → Deep Agents researcher → native leaf under one ledger, plus a
  re-runnable spike script covering all five delegation paths:

  ```bash
  PYTHONPATH=src python3 examples/deepagents_interop/run_example.py
  PYTHONPATH=src python3 examples/deepagents_interop/spike.py
  ```

  Limitations: all runs use a fake model (no live provider usage or
  pricing); the async path needs a remote Agent Protocol server and
  is refused, not validated; execution records are in-memory per
  backend instance (the durable mapping rides on the `TaskAttempt`
  row). See `docs/phase-4-deepagents.md` for the full list.

## Phase 5 — A2A federation and MCP tools

Implemented in `src/pyagent_swarm/integrations/` (stdlib only, no new
dependencies; documented in `docs/phase-5-federation.md`):

- **A2A** (`a2a.py`) — a real JSON-RPC 2.0 client (`RemoteAgentClient`)
  and server (`A2AServer`) over HTTP. Pinned A2A version `0.3.0`;
  Agent Card publication at `/.well-known/agent-card.json`;
  HMAC-signed authenticated registration (no trust-on-first-use);
  `message/send`, `tasks/get`, `tasks/cancel`, `tasks/subscribe`;
  reconnect resumes from stored cursors without losing or duplicating
  events; delivery deduplication by stable message/event ids;
  cancellation reported as `confirmed` / `pending` / `uncertain`;
  explicit local↔remote id mapping; every remote delegation reports
  its enforcement boundary (`external contract-only execution` by
  default). A client without a shared secret refuses with
  `A2A_UNSUPPORTED`.
- **MCP** (`mcp.py`) — a real JSON-RPC MCP client over the stdio
  transport (`MCPGateway`). `initialize` with protocol-version
  negotiation (preferred `2025-06-18`); `tools/list` (discovery,
  separate from authorization) and `tools/call`; task-bound
  authorization checked against the task, the allowed-tool set, and
  the gateway lease before dispatch; credentials held by the gateway
  and injected per call, never exposed to the caller (results are
  scrubbed of credential values); every authorization report states
  the `local managed execution` boundary. A gateway without a server
  command refuses with `MCP_UNSUPPORTED`.
- **Example** (`examples/remote_delegation/`) — two deployments
  exchange a task and an artifact over real A2A, a slow delegation is
  cancelled mid-flight, and MCP tools are called over real stdio:

  ```bash
  PYTHONPATH=src python3 examples/remote_delegation/run_example.py
  ```

  Limitations: the A2A server keeps task state in memory, so a
  restart loses in-flight remote tasks (the client reconciles by
  re-issuing under the same stable message id, but the remote work
  may run again); the transport is plain HTTP with no TLS; the MCP
  server subprocess is unsandboxed. See
  `docs/phase-5-federation.md` for the full list.

Branch note: this work is built on `feature/pyagent-swarm`, the
follow-up to PR #2 (base remote main `385f33b9`, the PR #1 dns merge).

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
    AgentDefinition,
    ChildLimits,
    TaskSpec,
)
from pyagent_swarm.storage import InMemoryRunStore

runtime = SwarmRuntime(store=InMemoryRunStore())

coordinator = AgentDefinition.create(
    namespace="swarm",
    name="coordinator",
    version="1.0.0",
    backend="native",
    instructions="Coordinate research.",
    tools=["search", "fetch"],
    protocols=("research-report/v1",),
)
researcher = AgentDefinition.create(
    namespace="swarm",
    name="researcher",
    version="1.0.0",
    backend="native",
    instructions="Research a question.",
    tools=["search", "fetch"],
    protocols=("research-report/v1",),
)


def researcher_handler(context, task):
    if task.depth < 2:
        session = runtime.session_for(task)
        handle = session.spawn(
            researcher,
            TaskSpec(
                input={"question": context.task_input["question"]}, protocol="research-report/v1"
            ),
            limits=ChildLimits(max_tokens=5000),
        )
        child = session.wait([handle], mode="all")[0]
        return {
            "summary": f"Researched: {child.summary}",
            "sources": ["https://example.org/source-1"],
        }
    return {"summary": "Leaf research.", "sources": ["https://example.org/source-1"]}


def coordinator_handler(context, task):
    session = runtime.session_for(task)
    handle = session.spawn(
        researcher,
        TaskSpec(input={"question": context.task_input["question"]}, protocol="research-report/v1"),
        limits=ChildLimits(max_tokens=20000),
    )
    child = session.wait([handle], mode="all")[0]
    return {"summary": f"Coordinated: {child.summary}", "sources": ["https://example.org/source-1"]}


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
pyagent-swarm agents list --registry registry.json
pyagent-swarm leases list --registry registry.json
pyagent-swarm mailboxes list --store .pyagent-swarm/runs.db --run RUN_ID
pyagent-swarm budgets show --store .pyagent-swarm/runs.db --run RUN_ID
pyagent-swarm runs list --store .pyagent-swarm/runs.db
pyagent-swarm effects list --store .pyagent-swarm/runs.db --run RUN_ID
pyagent-swarm report --store .pyagent-swarm/runs.db --run RUN_ID --out run.html
pyagent-swarm tasks tree RUN_ID --store .pyagent-swarm/runs.db
pyagent-swarm tasks cancel TASK_ID --store .pyagent-swarm/runs.db --reason "Request withdrawn"
```

`--store` takes a SQLite file path or a Postgres DSN for every
inspection command. Full reference: `docs/cli-reference.md`.

## Package layout

```
src/pyagent_swarm/
  __init__.py      public surface (SwarmRuntime, SwarmSession, contracts)
  runtime.py       SwarmRuntime + SwarmSession (the governed runtime)
  contracts.py     records, state machines, errors, digests
  policy.py        PolicyEngine admission + AllocationLedger (Phase 2:
                   optional registry admission)
  protocols.py     TaskLifecycle, research-report/v1, validation;
                   Phase 2: message schemas, schema validator,
                   transition validators, completion gates
  messaging.py     EventBus, Mailbox, Outbox, MailboxRouter;
                   Phase 2: peer grants, durable subscriptions,
                   bounded delivery, dead letters
  context.py       isolated ChildContext, redaction, summaries;
                   Phase 2: obligations registry, compression that
                   preserves obligations, artifact references
  registry.py      Phase 2: bootstrap admission, leases, incarnation,
                   discovery (plan §9)
  storage.py       RunStore, InMemoryRunStore, SqliteRunStore
  postgres_store.py Phase 3: PostgresRunStore, migrations 001-004,
                   atomic reservations (plan §13)
  workers.py       Phase 3: worker leasing/fencing, recovery, bounded
                   retries, reconciliation
  effects.py       Phase 3: effect intents, dispatch-then-settle,
                   IN_DOUBT handling, usage settlement
  supervised.py    Phase 3: gateway-only credentials, resource limits,
                   egress allowlist
  cancellation.py  Phase 3: persisted cancellation, confirm-on-proof
  retention.py     Phase 3: RetentionJob (dry-run + report)
  backends/        AgentBackend, NativeBackend, MockModelDriver,
                   DeepAgentsBackend (Phase 4, governed; deepagents==0.7.44)
  integrations/    real A2A client/server + MCP stdio gateway (Phase 5)
  spec.py          SwarmSpec/SwarmPlan, load_spec_file, compile_spec
  cli.py           pyagent-swarm console entry point (Phase 2 adds
                   agents list --registry, leases list, mailboxes list,
                   budgets show; Phase 6 adds runs list, effects list,
                   report)
  report.py        Phase 6: Studio HTML run report (collect/render/generate)
  evaluation.py    Phase 6: controlled-budget comparison runner
                   (single-agent / flat-team / recursive)
  docs/            per-phase docs (phase-2-registration.md, ...)
                   plus the final docs set: index, getting-started,
                   concepts, api-reference, cli-reference, examples,
                   capability-matrix, deployment, migrations,
                   operations, supported-versions, evaluation-results
tests/             pytest suite (stdlib only, no network — except the
                   Phase 3 Postgres tests, which run against a live
                   server when one is reachable and skip otherwise)
examples/
  recursive_research/   §16.1 blueprint (YAML + JSON) + runnable example
  deepagents_interop/   Phase 4: native->Deep Agents->native example + spike
  remote_delegation/    Phase 5: real A2A + MCP example + stdio MCP server
```

## Tests

```bash
pytest packages/pyagent-swarm/tests -q
```

443 tests, all passing (10 doc-snippet parameterisations skip
when a page has no Python blocks). Postgres tests run against a
live server when one is reachable and skip otherwise.

## Phase 6 — Evaluation, Studio, release

- **Evaluation suites** (`tests/test_evaluation_*.py`):
  conformance (same workload, same shape across backends and
  stores), fault injection (crash, lease expiry, duplicate
  delivery/spawn/run, duplicate effect dispatch), security
  boundaries (spoofed identity, cross-tenant access, credential
  leakage, egress denial — each proved by a refusal),
  compatibility (SQLite vs Postgres equivalence, native/Deep Agents
  mixed dispatch, A2A and MCP version mismatch), regression (the
  §23 first increment end to end plus the three runnable examples
  as subprocesses).
- **Controlled-budget comparison** (`src/pyagent_swarm/evaluation.py`,
  results in `docs/evaluation-results.md`): the same workload
  under a fixed 10,000-token budget, mock model driver —
  single-agent 459 tokens / 1 task, flat-team 629 / 4 tasks,
  recursive 463 / 3 tasks; all succeeded within budget.
- **Studio views**: `pyagent-swarm report` renders a run as a
  self-contained HTML file (task tree, budgets, effects, mailboxes,
  checkpoints, outbox, enforcement boundaries) from any store;
  `runs list` and `effects list` complete the CLI inspection set.
- **Staged rollout / rollback rehearsal**
  (`tests/test_rollout_rehearsal.py`): migrations 001–004 apply,
  rollback of 004 keeps sentinel data, full teardown (004 → 001)
  + re-apply restores a usable store. The rehearsal caught and
  fixed a real bug: `rollback_migration` deleted the
  `schema_migrations` row after running the down SQL, which failed
  for 001 because its down drops that table.
- **Documentation**: the full docs set under `docs/` (see the
  layout above). Accuracy is validated by
  `tests/test_docs_accuracy.py`: every Python block in every doc
  executes, every API name in `api-reference.md` resolves, every
  CLI command in `cli-reference.md` is exercised.
- **Decision 5 (measured numbers)**: the comparison numbers above
  are mock-model measurements (`chars // 4` tokens, instant
  responses on a test VM). They do not support a production
  latency/throughput target, so Decision 5 stays open. See
  `BUILD_NOTES.md`.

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
