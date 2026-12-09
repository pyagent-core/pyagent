# Runbook — Retention

How to expire old records. The job is real code:
`pyagent_swarm.retention.RetentionJob` with
`pyagent_swarm.retention.RetentionPolicy`. It deletes (or, in
dry-run mode, counts) records older than the per-collection
retention period and returns a `RetentionReport` — that report is
the audit record of the run.

## Policy (defaults)

| Collection | Retention | Notes |
|---|---|---|
| runs, tasks | 90 days | Only finished tasks expire, with their attempts, messages, checkpoints. Unfinished tasks and their records are kept. |
| attempts | 90 days | Attempts have no `created_at` in Postgres JSONB, so they are preserved there; they are deleted with their task in the in-memory profile. |
| receipts | never deleted | Accounting evidence survives retention, always. |
| messages | 30 days | |
| checkpoints | 30 days | |
| outbox (dispatched) | 7 days | Pending (undispatched) outbox messages are never deleted — they are undelivered work. |
| effects | never deleted | They stop an operation from being dispatched twice; unresolved (`IN_DOUBT`) ones are counted in the report. |
| cancellations (unconfirmed) | never deleted | Unconfirmed cancellations are preserved whatever the policy says. |

## Procedure

```python
from datetime import datetime, timedelta, timezone

from pyagent_swarm.contracts import Run, Task, TaskState, UsageReceipt
from pyagent_swarm.retention import RetentionJob, RetentionPolicy
from pyagent_swarm.storage import InMemoryRunStore

# Setup: one task expired 100 days ago (with a receipt, which must
# survive) and one live run. In production the store is the run's
# durable store and the expired records are real ones.
store = InMemoryRunStore()
store.save_run(Run(id="run_1", tenant="tenant_1", principal="host-1"))
store.save_task(
    Task(
        id="task_old",
        run_id="run_1",
        tenant="tenant_1",
        state=TaskState.SUCCEEDED,
        created_at=datetime.now(timezone.utc) - timedelta(days=100),
    )
)
store.save_receipt(UsageReceipt(id="rcpt_1", task_id="task_old", input_tokens=10, output_tokens=5))

# 1. Dry run first. Nothing is deleted.
job = RetentionJob(store, RetentionPolicy(tasks_days=90))
dry = job.run(dry_run=True)
print(dry.deleted)  # {"tasks": 1}
print(dry.preserved)  # {"runs": 1, "receipts": 1, "effects_in_doubt": 0, "outbox_dispatched": 0}

# 2. Check the report: no receipts, IN_DOUBT effects, or unconfirmed
#    cancellations may appear in `deleted`. If they do, stop — the
#    job has a bug, not the data.
assert "receipts" not in dry.deleted
assert dry.preserved["receipts"] == 1
# 3. Run for real.
report = job.run(dry_run=False)
print(f"deleted {report.total_deleted} records")  # deleted 1 records
```

`RetentionJob(store)` with no policy uses the defaults above.
Pass `RetentionPolicy(tasks_days=30, messages_days=7)` to tighten
a deployment's policy, or `runs_days=None` to keep a collection
forever. Retention and sensitive-data configuration is a Phase 0
decision (§22) owned by the application and platform owners — the
defaults here are the starting point, not a deployment decision.

## Scheduling

Run the job on a schedule (daily is the usual choice) and keep
each run's `RetentionReport`. The job is idempotent: running it
twice deletes nothing the second time.
