# Operations

## Inspect a run

```console
pyagent-swarm runs list --store <store>
pyagent-swarm tasks tree <run-id> --store <store>
pyagent-swarm budgets show --store <store> --run <run-id>
pyagent-swarm mailboxes list --store <store> --run <run-id>
pyagent-swarm effects list --store <store> --run <run-id>
pyagent-swarm report --store <store> --run <run-id> --out run.html
```

`report` renders the Studio view: task tree, budgets, effects,
mailboxes, checkpoints, pending outbox, and the enforcement
boundaries with the evidence from that run's own data. Pass
`--registry <snapshot>` to join registry lease state.

## Recovery after a crash

1. Stop new admissions.
2. Reopen the store and check `store.recover()` counts against
   what was committed before the crash. A lower count means
   committed work was lost: stop, preserve the database files,
   investigate before restarting workers.
3. `LeaseManager.recover_worker(worker_id, run_id)`: expires the
   crashed worker's leases (fencing its old attempts), lists
   resumable tasks (non-terminal, safe to resume), fenced tasks
   (terminal, never re-run), and in-doubt tasks (investigate).
4. `check_allocation(run_id, limits)`: raises `BudgetError` if
   settled + reserved exceeds the root limits — that means the
   store is corrupt, not the worker.

Rules: resumed tasks are not re-created (a new task id would
double-count the allocation); terminal tasks are never re-run;
the old worker cannot commit afterwards (its attempts are
`FENCED`). Full procedure:
[runbooks/recovery.md](runbooks/recovery.md).

## Cancellation

Persist the intent first, propagate, confirm only on a
termination proof (worker acknowledgement, fencing proof, or
process termination). Anything else is `uncertain`, never
`confirmed`. `pyagent-swarm tasks cancel <task-id> --reason ...
--store <store>` marks a task and its owned descendants cancelled
in the store. Full procedure:
[runbooks/cancellation.md](runbooks/cancellation.md).

## Failure — unknown external effects

An effect whose outcome cannot be established is `IN_DOUBT`. Do
not re-dispatch to find out: establish the outcome from the
destination (receipt lookup, account statement, idempotency-key
status), then resolve explicitly with `resolve_in_doubt` and an
authorization reference. A second dispatch is refused with
`EffectInDoubtError` — the refusal is the safety mechanism.
Full procedure: [runbooks/failure.md](runbooks/failure.md).

## Retention

`RetentionJob(store, policy)` with `RetentionPolicy` (defaults:
runs/tasks/attempts 90 days, messages/checkpoints 30 days,
dispatched outbox 7 days). Dry-run first, check the report, then
run for real. Receipts, `IN_DOUBT` effects, unconfirmed
cancellations, and pending outbox messages are never deleted.
The job is idempotent. No schedule has been chosen for this
project yet — that is a deployment decision. Full procedure:
[runbooks/retention.md](runbooks/retention.md).

## Migrations

See [migrations](migrations.md) and
[runbooks/migration.md](runbooks/migration.md). The staged
rollout / rollback rehearsal is `tests/test_rollout_rehearsal.py`.

## Runbooks

- [Cancellation](runbooks/cancellation.md)
- [Failure](runbooks/failure.md)
- [Migration](runbooks/migration.md)
- [Recovery](runbooks/recovery.md)
- [Retention](runbooks/retention.md)
