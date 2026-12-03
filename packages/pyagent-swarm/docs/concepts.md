# Concepts

## Runs, tasks, attempts

A **run** is one tenant's execution of one workflow under one set
of limits (`RunLimits`: total tokens, total cost, max descendants,
max active executions, max depth, deadline). A **task** is one unit
of work in a run, owned by a parent task or the run root. A task is
executed in **attempts**; each attempt is fenced by a monotonic
token, so a stale attempt cannot commit after it has been replaced.

Tasks move through `TaskLifecycle` — `pending → admitted →
running → waiting → succeeded | failed | cancelled | timed_out`
(with `in_doubt` for outcomes that could not be established).
Transitions return a new task with `state_version` incremented;
the input task is never mutated, and a transition from a terminal
state, an illegal edge, a stale fencing token, or a wrong version
raises `ProtocolError`.

```python
from pyagent_swarm.contracts import Task, TaskState
from pyagent_swarm.protocols import TaskLifecycle

task = Task(id="t1", run_id="r1", state=TaskState.ADMITTED)
running = TaskLifecycle.transition(task, TaskState.RUNNING, fencing_token="t1")
print(running.state, running.state_version)  # TaskState.RUNNING 1
print(task.state_version)  # 0 — the input is never mutated
```

## Admission

Spawning is the only admission path (`SwarmRuntime.spawn_child`,
reached through `SwarmSession.spawn`). Before a child exists, the
runtime checks, in order: idempotency (a repeated key with the same
input returns the existing handle; a different input raises
`IdempotencyConflict`), permissions (the child's declared tools must
be a subset of the parent's granted tools), policy (depth,
descendant count, deadline), and the ledger reservation. On any
failure nothing is created and no reservation is held.

## Budgets — the allocation ledger

One `AllocationLedger` per run tracks settled usage and open
reservations. The invariant `settled + reserved <= root allocation`
is checked on every mutation:

```python
from pyagent_swarm.contracts import BudgetError, RunLimits
from pyagent_swarm.policy import AllocationLedger

ledger = AllocationLedger("run_1", RunLimits(total_tokens=1000))
ledger.reserve("task_a", 300, 0)
print(ledger.reserved_tokens(), ledger.remaining_tokens())  # 300 700
ledger.settle("task_a", 250, 0)
print(ledger.settled_tokens, ledger.remaining_tokens())  # 250 750
try:
    ledger.reserve("task_b", 800, 0)
except BudgetError as exc:
    print("refused:", exc)  # 250 settled + 800 > 1000
```

Reservations are per child: spawning reserves the child's
`max_tokens` from the run budget, so a run whose reservations
exceed the budget fails admission with `BudgetError` before any
work runs. Settled usage comes from usage receipts, one per task
attempt.

## Protocols

Every task carries a protocol profile. Outputs are validated
against it before a task may complete: `research-report/v1`
requires a non-empty summary and at least one source. Protocol
messages are validated against JSON-schema-style declarations,
and domain state machines (`accepted → researching →
evidence_ready → reviewing → completed`) refuse illegal
transitions and completion without the required evidence. A
handler returning a protocol-invalid result fails its task — it
does not succeed with bad output.

## Mailboxes and the outbox

Tasks communicate through mailboxes (`MailboxRouter`). The default
is parent/child only; peer delivery needs an explicit, expirable,
revocable `PeerGrant`. Delivery is bounded (queue/byte limits,
per-message bytes, retries with dead-lettering, TTL expiry) and
deduplicated: an exact duplicate message id is dropped, the same
id with a different payload is an `IdempotencyConflict`. Sends are
also recorded in a transactional outbox so committed messages
survive a crash.

## Context

Each child gets an isolated `ChildContext`: its own task input,
evidence, and permissions — never the parent's full history.
`compress_context` can shrink a context, but obligations (handles,
permissions, pending messages, budgets, obligation ids) live in
an `ObligationRegistry` outside the compressed history, and
`verify_preserved` proves they survive. Artifacts are referenced
by `ArtifactRef` with provenance and sensitivity, and access is
checked against the tenant boundary.

## Effects — external consequences

Anything that touches the outside world is an effect intent with a
stable operation id, registered *before* dispatch. Dispatch marks
the intent `DISPATCHED` first, then calls the destination:

- Evidence returned → `ACKNOWLEDGED`.
- No evidence, or the dispatch raises → `IN_DOUBT`, and the
  original error is re-raised as `EffectInDoubtError`. An
  `IN_DOUBT` effect is never re-dispatched automatically; it is
  resolved explicitly with destination evidence and an
  authorization reference (`resolve_in_doubt`).
- Usage settlement is idempotent: settling the same receipt twice
  does not double-count.

## Registration and leases

Agents self-register against a `Registry` with a short-lived,
single-use HMAC-SHA256 bootstrap token. Discovery applies hard
filters before ranking (tenant, authorization, protocol/schema
compatibility, approved definitions, readiness, lease validity,
endpoint policy, verified-only capabilities). Leases carry
monotonic fencing tokens: when a lease expires and a replacement
is issued, the old holder's commits are refused with
`FencedError`.

## Supervised workers

Workers run under a `SupervisedWorkerProfile`: credentials are
brokered (the worker gets an opaque handle; secrets are scrubbed
from results and never appear in audit logs), resource limits are
enforced with subprocess rlimits, and egress passes an allowlist
gate (`EgressGate`) that audits every denial. Cancellation is
confirmed only on a termination proof (worker acknowledgement,
fencing proof, or process termination) — never on request alone.

## Stores

`RunStore` is the durable interface: runs, tasks, attempts,
receipts, effects, messages, checkpoints, outbox. Three
implementations: `InMemoryRunStore` (tests), `SqliteRunStore`
(single file), `PostgresRunStore` (JSONB, migrations 001–004,
advisory-lock reservations). A run can move between profiles
without changing callers. See [migrations](migrations.md).

## Backends

- `NativeBackend` — in-process, trusted-code handlers or a
  structured `ModelDriver`. `MockModelDriver` is the deterministic
  driver for tests and examples.
- `DeepAgentsBackend` — real Deep Agents execution against
  `deepagents==0.7.44`, governed: the default subagent is disabled,
  the only delegation tool is `swarm_spawn`, filesystem writes are
  denied, usage is deduplicated per attempt, and interrupted runs
  resume from checkpoint. Non-deepagents definitions forward to
  an injected native backend (mixed dispatch).

## Federation

- **A2A** (`RemoteAgentClient` / `A2AServer`): real JSON-RPC 2.0
  over HTTP, Agent Card, HMAC-signed registration, A2A version
  pinned to `0.3.0`, dedup by stable message id, cancellation
  reconciliation. No trust on first use: without a secret and a
  URL, delegation refuses with `A2A_UNSUPPORTED`.
- **MCP** (`MCPGateway`): real JSON-RPC MCP stdio client,
  protocol version negotiated (`2025-06-18`, `2024-11-05`
  supported), task-bound tool authorization, credential brokerage
  per call. Discovery is not authorization: listing a tool never
  authorizes calling it.

## Enforcement boundaries

Every run is subject to the same boundaries: admission, budget,
protocol, lifecycle, mailbox, effects, credentials. The Studio
report (`pyagent_swarm report`) lists them per run with the
evidence the run's own data shows. What a boundary does *not*
cover is listed in the [capability matrix](capability-matrix.md),
not hidden.
