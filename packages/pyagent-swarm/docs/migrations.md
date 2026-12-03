# Migrations

## SQLite

`SqliteRunStore` creates its schema on construction (no migration
versions): tables `runs`, `tasks`, `attempts`, `receipts`,
`effects`, `messages`, `checkpoints`, `outbox`, plus indexes on
`run_id` / `task_id`. There is no SQLite migration history to
manage — a new file gets the current schema; an existing file is
left as-is (`CREATE TABLE IF NOT EXISTS`).

## Postgres

`PostgresRunStore` applies migrations 001–004 on construction
(`migrate=True`, the default), or explicitly with
`apply_migrations(conn)`. Each migration runs in its own
transaction and is recorded in `schema_migrations` only on
success; re-running is a no-op.

| Version | Name | Adds |
|---|---|---|
| 1 | `001_initial` | `schema_migrations`, `runs`, `tasks`, `attempts`, `receipts`, `effects`, `messages`, `checkpoints`, `outbox` |
| 2 | `002_reservations` | `reservations` (atomic allocation) |
| 3 | `003_leases` | `leases` (worker leasing / fencing) |
| 4 | `004_cancellations` | `cancellations` (cancellation intents) |

Records are one JSONB row each (`id` + `data`), with `run_id` /
`task_id` / `created_at` columns where they support the indexed
queries. All SQL uses parameterised queries; no value is ever
interpolated into SQL text.

## Rollback

Each migration ships a reversible `down` statement
(`rollback_migration(conn, migration)`). Roll back in reverse
version order, one migration at a time, verifying
`applied_migrations()` after each step.

- **Rolling back 004 is safe for data**: the `cancellations`
  table is dropped; runs, tasks, receipts, and effects survive
  untouched. Proven by the rehearsal in
  `tests/test_rollout_rehearsal.py`.
- **Never roll back 001 on a live database**: its `down` drops
  every Phase 3 table. It exists only to tear down a test
  database. The same rehearsal proves a full teardown (004 → 001)
  followed by re-applying all migrations restores a usable store.
- A bug the rehearsal caught and fixed: `rollback_migration`
  used to delete the `schema_migrations` row *after* running the
  down SQL, which failed for 001 because its down drops that
  table. The row is now deleted first, in the same transaction,
  so a failing down still rolls the delete back. See
  `BUILD_NOTES.md`.

## Staged rollout / rollback rehearsal

The procedure is a test, not a document:
`tests/test_rollout_rehearsal.py` applies 001–004, verifies the
schema, writes sentinel data, rolls back 004, proves the data
survives, re-applies 004, proves the store works again (including
a cancellation round-trip through the restored table), then
rehearses the full teardown and re-apply. Run it live with:

```console
PYTHONPATH=src python3 -m pytest tests/test_rollout_rehearsal.py -q
```

It skips cleanly when no live server is reachable. See
[runbooks/migration.md](runbooks/migration.md) for the operator
procedure.
