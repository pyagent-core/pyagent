# Runbook — Failure

What to do when a worker, the store, or a destination fails.
The failure table is plan §13; the code that implements each row
is named so the runbook can be followed mechanically.

## Failure table

| Failure | What happens | Procedure |
|---|---|---|
| Crash before an operation starts | Nothing committed; retry within the existing logical task and remaining allocation. | Re-run the task; the idempotency key returns the existing handle. |
| Crash after task commit, before dispatch | Committed work is in the store and the outbox. | Restart the worker; `recover_worker` resumes it (see [recovery.md](recovery.md)). The outbox dispatches the committed message. |
| Completion before acknowledgement | Backend finished; the control store did not record it. | Reconcile with `LeaseManager.reconcile` using the backend execution id and the current fencing token. Do **not** launch another execution because the acknowledgement was lost. |
| Lease expires while the old worker runs | Old worker is fenced; its commits are rejected. | `expire_stale()` marks its attempts `FENCED`; a new worker acquires a new lease (fencing token +1). See [recovery.md](recovery.md). |
| External effect outcome cannot be established | Effect enters `IN_DOUBT`; it is never repeated automatically. | Resolve explicitly with `EffectTracker.resolve_in_doubt` and destination evidence — see below. |
| Store or mandatory policy service unavailable | Stop new admissions requiring those services. | Refuse new `spawn` with the service error; already-admitted work continues against its committed state. Do not admit on a guess. |
| Cancellation requested | Persist the intent, propagate, confirm only on proof. | See [cancellation.md](cancellation.md). |

## Unknown external effect — the IN_DOUBT procedure

```python
from pyagent_swarm.contracts import EffectStatus, Run, Task, TaskState
from pyagent_swarm.effects import EffectInDoubtError, EffectTracker
from pyagent_swarm.storage import InMemoryRunStore

# Setup: a store holding one running task and one effect whose
# dispatch failed, leaving it IN_DOUBT. (In production the effect
# is the real one found by list_in_doubt, not a fixture.)
store = InMemoryRunStore()
task_id = "task_1"
operation_id = "op_pay_1"
store.save_run(Run(id="run_1", tenant="tenant_1", principal="host-1"))
store.save_task(Task(id=task_id, run_id="run_1", tenant="tenant_1",
                     state=TaskState.RUNNING))
tracker = EffectTracker(store)
tracker.register(operation_id, task_id, {"amount": 10},
                 "https://pay.example")


def _failing_dispatch(intent):
    raise RuntimeError("destination unreachable")


try:
    tracker.dispatch(operation_id, _failing_dispatch)
except EffectInDoubtError:
    pass  # the dispatch failed; the outcome is unknown, hence IN_DOUBT

# 1. Find what is uncertain. Never guess from logs alone.
doubtful = tracker.list_in_doubt(task_id)
assert [d.operation_id for d in doubtful] == [operation_id]

# 2. Establish the outcome from the DESTINATION (query it: receipt
#    lookup, account statement, idempotency-key status). Do not
#    re-dispatch to find out.
# 3. Resolve with an explicit, authorized decision:
tracker.resolve_in_doubt(
    operation_id,
    EffectStatus.ACKNOWLEDGED,   # it happened (evidence proves it)
    # or EffectStatus.FAILED,    # evidence proves it did not happen
    # or EffectStatus.COMPENSATED,  # a compensation ran under its own auth
    authorization_ref="auth-1",
    evidence="destination receipt-123 confirmed",
)
```

A second `dispatch()` for an `IN_DOUBT` operation is refused with
`EffectInDoubtError` — the refusal is the safety mechanism, not a
bug to work around. `resolve_in_doubt` with an empty
`authorization_ref` or empty evidence raises `ValueError`.

## Worker crash — quick check

```bash
PYTHONPATH=src python3 -m pytest tests/test_workers.py tests/test_effects.py -q
PYTHONPATH=src python3 -m pytest tests/test_postgres_store.py -q
```

The crash-injection tests (`test_crash_injection_loses_no_committed_tasks`
in both `test_workers.py` and `test_postgres_store.py`) are the
regression gate for this runbook: if they fail, committed work is
at risk and the store must be inspected before any worker restarts.
