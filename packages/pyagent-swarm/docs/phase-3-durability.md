# Phase 3 — Durable Supervised Execution

Phase 3 implements plan §13 (persistence, recovery, and external
effects) for the distributed-worker profile. Everything on this page
is implemented and tested in `pyagent_swarm`; anything that is not
is called out under [Not yet done](#not-yet-done).

Acceptance gate (plan §17, Phase 3): crash injection loses no
committed tasks; old attempts cannot commit after lease
replacement; recovery preserves allocation; unknown external
effects are not repeated automatically; cancellation is reported
as confirmed only after managed termination is established.

## Live validation status

PostgreSQL integration tests ran against a **real PostgreSQL
16.15 server** on this VM (Ubuntu, installed with
`apt install postgresql`, cluster `16/main`, database `swarm_test`,
user `swarm_test`). Server version reported by the server itself:

```text
PostgreSQL 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1) on x86_64-pc-linux-gnu
```

What ran against that live server: migrations (apply, idempotency,
rollback of 004 and re-apply), the full `RunStore` round-trip,
crash injection (close and reopen, counts compared), atomic
reservations under 5 concurrent connections, reserve-then-settle,
inbox/outbox persistence, checkpoint references, Postgres lease
fencing across a reopened connection, Postgres cancellation
persistence, and the Postgres retention job — see
`tests/test_postgres_store.py`.

What did **not** run against a live server: nothing in Phase 3
needs a live service beyond PostgreSQL, and the PostgreSQL tests
above all ran live. The non-live checks in
`tests/test_postgres_store.py` (connection-string parsing,
migration ordering, SQL shape) are labelled `non_live` and run
without a server; the live tests skip cleanly with a reason when
no server is reachable (`PYAGENT_SWARM_PG_DSN` overrides the
default DSN). No Postgres behaviour was ever validated with
SQLite and called Postgres.

## Postgres store — `postgres_store.py`

`PostgresRunStore` implements the same `RunStore` interface as
`InMemoryRunStore` and `SqliteRunStore` (same methods, same
round-trip behaviour), so a run can move between profiles without
changing callers. One JSONB row per record (`id` + `data`), with
`run_id` / `task_id` / `created_at` columns where they support the
indexed queries. Driver: `psycopg` (`psycopg[binary]>=3.2`),
imported lazily — importing the module without the driver
installed only fails when a store is actually constructed, with a
message naming the install command. All SQL uses parameterised
queries (`%s` placeholders); no value is ever interpolated into
SQL text. The DSN comes from `PYAGENT_SWARM_PG_DSN` — the
connection string is never written into code or docs.

```python
# requires-live: postgres
import os

from pyagent_swarm.postgres_store import PostgresRunStore

store = PostgresRunStore(os.environ["PYAGENT_SWARM_PG_DSN"])
print(store.applied_migrations())  # [1, 2, 3, 4]
```

### Migrations

`apply_migrations(conn)` applies pending migrations in version
order; each runs in its own transaction and is recorded in
`schema_migrations` only on success; re-running is a no-op.
Each migration ships a reversible `down` statement
(`rollback_migration`).

| Version | Name | Adds |
|---|---|---|
| 1 | `001_initial` | `schema_migrations`, `runs`, `tasks`, `attempts`, `receipts`, `effects`, `messages`, `checkpoints`, `outbox` |
| 2 | `002_reservations` | `reservations` |
| 3 | `003_leases` | `leases` |
| 4 | `004_cancellations` | `cancellations` |

### Atomic reservations

`reserve(run_id, task_id, tokens, cost_minor, limits_tokens,
limits_cost_minor)` takes a per-run advisory lock
(`pg_advisory_xact_lock` on the run id) inside its transaction,
recomputes settled usage from `receipts` plus open reservations,
and inserts only if `settled + reserved + requested <= root` for
both tokens and cost — otherwise it raises `BudgetError` and
inserts nothing. Five concurrent connections reserving 300 tokens
each against a 1000-token root provably yield exactly 3 successes
and 900 reserved tokens (live test). `settle_reservation` records
the receipt and deletes the reservation in one transaction, so
usage moves from reserved to settled atomically — never counted
twice or lost. `allocation_totals(run_id)` returns the
authoritative settled + reserved totals.

A subtlety found while testing: psycopg leaves a connection in an
open transaction after a read-only `SELECT`, so a later write
nested as a savepoint could be rolled back by `close()`. The
store (and the lease/cancellation readers) therefore commit
after every read. The live lease/cancellation tests reopen the
connection to prove the rows survived — that is what caught it.

## Worker leasing, fencing, recovery, retries — `workers.py`

`LeaseManager` hands out one lease per task. A lease carries a
monotonic `fencing_token` (per task, starting at 1, +1 on every
new lease). `acquire` refuses when another worker holds an
unexpired lease; `renew` and `commit_attempt` raise `FencedError`
on a stale token, and a fenced attempt is persisted as `FENCED`
so a late commit is rejected even if it presents its token.
`expire_stale` marks expired leases and fences their running
attempts. `PostgresLeaseStore` keeps leases in the `leases`
table on the same connection as the run store;
`InMemoryLeaseStore` is the deterministic in-process equivalent.

Restart recovery: `recover_worker(worker_id, run_id)` expires the
crashed worker's leases, then re-reads committed state from the
store — terminal tasks stay terminal (never re-run), non-terminal
tasks are listed resumable, unreadable tasks are `IN_DOUBT` — and
returns the run's settled + reserved totals so the caller can
verify the allocation survived unchanged.
`check_allocation(run_id, limits)` raises `BudgetError` if the
totals violate the root limits.

Bounded retries: `RetryPolicy` gives exponential backoff with
jitter (`base * 2 ** (attempt - 1)`, capped at `max_delay`, plus
uniform jitter up to `jitter_fraction * delay`) and a
`max_attempts` cap. `should_retry` also refuses when the run's
`max_attempts_per_task` is exhausted or when the retry's tokens
would push `settled + reserved + retry` over the root allocation —
retries consume the same allocation as first attempts.

Reconciliation: `reconcile(worker_states, worker_fencing)`
compares store state with worker-reported state. Agreement
reconciles; a worker-reported terminal state is applied only
with a current fencing token; a stale-token report, or a task the
store never saw, is `IN_DOUBT` — never silently created or
re-executed.

## Effect intents and IN_DOUBT — `effects.py`

`EffectTracker` is the only writer of effect intents. The rules:

1. Register before dispatch, with a stable `operation_id` and a
   canonical input digest (`canonical_digest` of the input
   payload). Same id + same digest returns the existing intent;
   same id + different digest raises `IdempotencyConflict`.
2. `dispatch` marks the intent `DISPATCHED` in the store *before*
   calling the destination, then settles from destination
   evidence (`ACKNOWLEDGED`).
3. If dispatch raises or returns no evidence, the intent enters
   `IN_DOUBT` and the caller gets `EffectInDoubtError` — the
   effect is uncertain, not failed.
4. A second dispatch for an `IN_DOUBT` (or `ACKNOWLEDGED` /
   `COMPENSATED`) operation is refused and the destination is
   never called again. A `FAILED` intent (destination evidence
   proves non-execution) may be dispatched again under the same
   operation id.
5. Leaving `IN_DOUBT` requires `resolve_in_doubt` with a
   non-empty `authorization_ref` and destination evidence, to
   `ACKNOWLEDGED`, `FAILED`, or `COMPENSATED`. Every resolution
   is recorded in the tracker's audit log (`audit_log()`).
   `settle_from_evidence` settles a `DISPATCHED` intent whose
   acknowledgement arrived late; it refuses `IN_DOUBT` intents.

`settle_usage` marks a receipt settled; on a `PostgresRunStore`
the receipt and the reservation release happen in one
transaction, and an already-settled receipt is returned
unchanged (no double counting).

## Supervised workers — `supervised.py`

`SupervisedWorkerProfile` bundles three controls; a deployment
constructs one profile per worker and the worker cannot bypass
any of them.

- **Gateway-only credentials.** `GatewayCredentialBroker` holds
  secrets; the worker receives only a `CredentialHandle` (a
  random id and a name, no secret material). The worker asks the
  broker to perform the call (`broker.invoke(handle, operation,
  payload)`); the broker injects the secret and scrubs it from
  the result. Revocation invalidates every copy. The broker's
  call log names credentials, never values.
- **Resource limits.** `ResourceLimits` (max memory MB, max CPU
  seconds, max wall-clock seconds) are enforced by
  `SupervisedRunner.run_checked` on a real subprocess:
  `RLIMIT_AS` and `RLIMIT_CPU` via `preexec_fn`, plus a
  wall-clock timeout that kills the process group. A breach
  raises `ResourceLimitExceeded` — including the `MemoryError`
  exit a Python child produces when `RLIMIT_AS` makes an
  allocation fail, which is not a signal death.
- **Egress controls.** `EgressPolicy` is a hostname allowlist
  (exact matches and `.suffix` wildcards, case-insensitive).
  `EgressGate.check(url)` allows or raises `EgressDenied` and
  audits the denial. An empty allowlist denies everything.

## Cancellation — `cancellation.py`

`CancellationManager` persists the intent before anything is
told to the worker (`request`), records delivery (`propagate`,
which also moves the task to `CANCELLED` in the store), and
confirms only with a termination proof (`confirm` with a worker
acknowledgement `worker-ack:<worker-id>:<attempt-id>`, a fencing
proof `fenced:<token>`, or a process termination
`terminated:<pid>`). Confirming with an empty proof raises
`UnconfirmedCancellationError`. When termination cannot be
established, `mark_uncertain` records that honestly. The
cancellation status is separate from task state: a task can be
`CANCELLED` in the store while its cancellation is still
`uncertain`. On Postgres, intents persist in the `cancellations`
table (migration 004) and survive a reopen.

## Retention job — `retention.py`

`RetentionJob` is real code with a test, not prose. Defaults:
runs/tasks/attempts/receipts 90 days, messages/checkpoints 30
days, dispatched outbox 7 days. Dry-run first (`run(dry_run=True)`
counts without deleting), then run for real; the returned
`RetentionReport` is the audit record. Receipts, `IN_DOUBT`
effects, unconfirmed cancellations, and pending outbox messages
are never deleted, whatever the policy says. One honest
limitation: in Postgres, attempts, messages, and checkpoints
carry no `created_at` in their JSONB payload, so the Postgres
job cannot age-delete them — they are counted as preserved, and
are deleted only with their task in the in-memory profile. See
[runbooks/retention.md](runbooks/retention.md).

## Runbooks

Each runbook in `docs/runbooks/` is paired with the real
procedure it describes:

- [cancellation.md](runbooks/cancellation.md) — persist, propagate, confirm-on-proof.
- [failure.md](runbooks/failure.md) — the plan §13 failure table, with the IN_DOUBT procedure.
- [migration.md](runbooks/migration.md) — apply, inspect, roll back migrations.
- [retention.md](runbooks/retention.md) — dry-run, then run the retention job.
- [recovery.md](runbooks/recovery.md) — worker crash, store reopen, Phase 3 rollback.

## Worked example

The following runs as written (verified against the code on
2026-12-02; it uses the in-memory store, so no server is needed):

```python
from pyagent_swarm.cancellation import CancellationManager
from pyagent_swarm.contracts import Run, Task, TaskState
from pyagent_swarm.effects import EffectTracker
from pyagent_swarm.storage import InMemoryRunStore
from pyagent_swarm.supervised import EgressPolicy, SupervisedWorkerProfile
from pyagent_swarm.workers import InMemoryLeaseStore, LeaseManager

store = InMemoryRunStore()
store.save_run(Run(id="run_1", tenant="tenant_1", principal="host-1"))
store.save_task(Task(id="task_1", run_id="run_1", tenant="tenant_1",
                     state=TaskState.RUNNING))

# Worker leasing with fencing tokens.
manager = LeaseManager(InMemoryLeaseStore(), store)
lease = manager.acquire("task_1", "worker_a", ttl_seconds=60)
print("lease fencing token:", lease.fencing_token)  # 1

# Effect intents: register before dispatch, settle from evidence.
tracker = EffectTracker(store)
tracker.register("op_pay_1", "task_1", {"amount": 10},
                 "https://pay.example")
settled = tracker.dispatch("op_pay_1", lambda intent: "receipt-123")
print("effect status:", settled.status.value)  # acknowledged

# Cancellation: confirmed only after a termination proof.
cancels = CancellationManager(store)
cancels.request("task_1", "run_1", "request withdrawn", "host-1")
print("confirmed before proof:", cancels.is_confirmed("task_1"))  # False
cancels.confirm("task_1", "worker-ack:worker_a:attempt_1")
print("confirmed after proof:", cancels.is_confirmed("task_1"))  # True

# Supervised worker: brokered credentials, egress allowlist.
profile = SupervisedWorkerProfile(
    worker_id="worker_a",
    egress_policy=EgressPolicy(allowed_hosts=frozenset({"api.example.org"})),
)
handle = profile.credential_handle("payment-api", "sk-live-SECRET")
result = profile.broker.invoke(handle, lambda secret, p: f"called with {secret}")
print("broker result:", result)  # called with [REDACTED]
print("egress allowed:", profile.egress("https://api.example.org/v1"))
```

Expected output:

```text
lease fencing token: 1
effect status: acknowledged
confirmed before proof: False
confirmed after proof: True
broker result: called with [REDACTED]
egress allowed: https://api.example.org/v1
```

## Tests

```bash
PYTHONPATH=src python3 -m pytest tests -q
```

Full suite: **315 passed, 2 skipped** (baseline 251 passed, 2
skipped; Phase 3 adds 64 tests). New files:
`tests/test_postgres_store.py` (live Postgres + labelled
non-live checks), `tests/test_workers.py` (leasing, fencing,
crash injection, recovery, retries, reconciliation,
cancellation, retention), `tests/test_effects.py`,
`tests/test_supervised.py`. Ruff (repo rule set
`E,F,I,N,UP,B,SIM,TCH,RUF`, line-length 100): clean on all
Phase 3 files; one pre-existing finding remains in Phase 4's
`examples/deepagents_interop/run_example.py` (N814), untouched
here. mypy `--strict` on the six new modules: clean; default
mypy on those modules: clean (9 pre-existing errors in
`runtime.py`, `spec.py`, `backends/deepagents.py` are out of
scope for this phase).

## Not yet done

- **Postgres store is not wired into the runtime.** `SwarmRuntime`
  still constructs `InMemoryRunStore` / `SqliteRunStore`; passing
  a `PostgresRunStore` in works through the `RunStore` interface
  (it is exercised that way in tests), but no CLI flag or
  blueprint option selects it yet. That wiring is a coordinator
  decision.
- **No live multi-host worker deployment was exercised.** Leasing,
  fencing, and recovery were validated against one Postgres
  server with concurrent connections, not against workers on
  separate hosts. The fencing protocol is the same, but
  cross-host clock skew and network partitions were not tested.
- **No container supervision.** Resource limits are enforced on
  subprocesses (`RLIMIT_AS` / `RLIMIT_CPU` / wall clock); there
  is no container or cgroup profile yet — that is a deployment
  decision (§22: first supervised deployment).
- **Retention ageing for attempts/messages/checkpoints in
  Postgres** is not implemented (no `created_at` in their JSONB
  payloads — see above); they are preserved rather than deleted.
- **Dependency:** the package already declares the `postgres`
  extra as `psycopg[binary]>=3.2`; the exact installed version
  validated here is `psycopg 3.3.9`. No `pyproject.toml` change
  was needed — but the coordinator should pin the extra to the
  validated version if the release process requires a pin.
