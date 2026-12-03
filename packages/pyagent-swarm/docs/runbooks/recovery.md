# Runbook — Recovery

How to recover after a worker crash or a store outage, without
losing committed work or duplicating it. The procedure is code:
`pyagent_swarm.workers.LeaseManager.recover_worker` and
`PostgresRunStore.recover` / `SqliteRunStore.recover`.

## Worker crash

```python
# requires-live: postgres
import os

from pyagent_swarm.contracts import Run, RunLimits, Task, TaskState
from pyagent_swarm.postgres_store import PostgresRunStore
from pyagent_swarm.workers import LeaseManager, PostgresLeaseStore

# Setup: a store holding one running task leased to worker_a, which
# then crashes (never renews, never releases). In production the
# store is the run's live Postgres store.
store = PostgresRunStore(os.environ["PYAGENT_SWARM_PG_DSN"])
run_id = "run_recovery_doc"
store.save_run(Run(id=run_id, tenant="tenant_1", principal="host-1"))
store.save_task(Task(id="task_rec_1", run_id=run_id, tenant="tenant_1",
                     state=TaskState.RUNNING))
manager = LeaseManager(PostgresLeaseStore(store), store)
manager.acquire("task_rec_1", "worker_a", ttl_seconds=60)

# 1. Expire the crashed worker's leases (fences its old attempts)
#    and re-read committed state from the store.
report = manager.recover_worker("worker_a", run_id)

print(report.resumed_task_ids)   # non-terminal tasks: safe to resume
print(report.fenced_task_ids)    # terminal tasks: done, never re-run
print(report.in_doubt_task_ids)  # state could not be read: investigate
print(report.allocation)         # settled + reserved totals from the store

# 2. Verify the allocation survived the crash unchanged.
manager.check_allocation(run_id, RunLimits(total_tokens=100000))
```

Rules:

- **Resumed tasks are not re-created.** Recovery resumes the
  committed task record; a new task id would double-count the
  allocation and duplicate the work.
- **Terminal tasks are never re-run.** A task the store shows as
  `SUCCEEDED` / `FAILED` / `CANCELLED` / `TIMED_OUT` stays
  terminal even if the worker died before reporting it.
- **The old worker cannot commit afterwards.** Its leases are
  expired and its attempts marked `FENCED`; a late commit raises
  `FencedError`.
- **Allocation is checked, not assumed.** `check_allocation`
  raises `BudgetError` if settled + reserved exceeds the root
  limits — that means the store, not the worker, is corrupt, and
  no new work should be admitted until it is investigated.

## Store crash / reopen

```python
# requires-live: postgres
# After reopening, counts must match what was committed before
# the crash — that is the crash-injection test, run it live:
counts = store.recover()
# {"runs": ..., "tasks": ..., "attempts": ..., "receipts": ...,
#  "effects": ..., "messages": ..., "checkpoints": ..., "outbox": ...}
```

If a count is lower than before the crash, committed work was
lost: stop, preserve the database files, and investigate before
restarting workers. The regression tests for this are
`test_crash_injection_loses_no_committed_tasks` in
`tests/test_postgres_store.py` (live Postgres) and
`tests/test_workers.py` (SQLite).

## Rollback (plan §17, Phase 3)

If durable execution itself must be rolled back:

1. Stop new distributed admissions.
2. Drain or cancel owned work (`docs/runbooks/cancellation.md`).
3. Retain compatible workers and store readers for active runs.
4. Preserve accounting and unresolved effect records — the
   retention job never deletes them, and a rollback must not
   either.
