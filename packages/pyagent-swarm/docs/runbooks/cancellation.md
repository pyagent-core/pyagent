# Runbook — Cancellation

How to cancel a Swarm task, and how to know whether it actually
stopped. The rule (plan §13, Phase 3 acceptance gate): **cancellation
is reported as confirmed only after managed termination is
established** — a worker acknowledgement or a fencing/termination
proof. Anything else is `uncertain`, never `confirmed`.

The procedure is code, not just this page:
`pyagent_swarm.cancellation.CancellationManager`.

## Procedure

```python
from pyagent_swarm.cancellation import CancellationManager
from pyagent_swarm.contracts import Run, Task, TaskState
from pyagent_swarm.storage import InMemoryRunStore  # or PostgresRunStore

# Setup: a store holding one running task. (In production the store
# is the run's durable store and the task is the live task.)
store = InMemoryRunStore()
run_id = "run_1"
task_id = "task_1"
store.save_run(Run(id=run_id, tenant="tenant_1", principal="host-1"))
task = Task(id=task_id, run_id=run_id, tenant="tenant_1",
            state=TaskState.RUNNING)
store.save_task(task)

manager = CancellationManager(store)

# 1. Persist the intent FIRST, before telling the worker anything.
record = manager.request(task_id, run_id, reason="request withdrawn",
                         requested_by="operator-1")

# 2. Propagate to the worker (lease release / backend cancel / message).
#    This also moves the task to CANCELLED in the store, so no new
#    work is admitted for it — but the cancellation is NOT confirmed.
manager.propagate(task_id, task)

# 3. Confirm ONLY with a termination proof:
#    - worker acknowledgement: "worker-ack:<worker-id>:<attempt-id>"
#    - fencing proof:          "fenced:<new-fencing-token>"
#    - process termination:    "terminated:<process-id>"
manager.confirm(task_id, "worker-ack:worker_a:attempt_1")

# 4. If no proof arrives, record uncertainty honestly:
manager.mark_uncertain(task_id, "worker silent after 60s")
```

`manager.confirm(task_id, "")` raises
`UnconfirmedCancellationError` and leaves the record unchanged.
`manager.is_confirmed(task_id)` is the only check callers should
use to decide whether termination is proven; the task being
`CANCELLED` in the store does **not** mean the worker stopped.

## States

| Status | Meaning |
|---|---|
| `requested` | Intent persisted, not yet delivered. |
| `propagated` | Delivered to the worker; task is `CANCELLED` in the store. |
| `confirmed` | Termination established with proof. Terminal. |
| `uncertain` | Termination could not be established. Terminal; the task may still be running somewhere. |

A duplicate `request()` for the same task returns the existing
record — requesting twice never resets a `confirmed` record.

## On Postgres

Intents persist in the `cancellations` table (migration 004) and
survive a store reopen; `list_for_run(run_id)` lists a run's
cancellations in request order. Unconfirmed cancellations are
never deleted by the retention job.

## Cancellation races with completion

One valid terminal transition wins (plan §18): if the task
completed before the cancellation propagated, the completion
stands and the cancellation record is still persisted (the intent
was real, the work finished first). Late effects from the
cancelled attempt are accounted for and reconciled — see
[recovery.md](recovery.md).
