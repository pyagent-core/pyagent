# Runbook — Migration

How to apply, inspect, and roll back the Postgres schema
migrations (plan §13/§20). The runner is real code:
`pyagent_swarm.postgres_store.apply_migrations` and
`rollback_migration`; the migrations are `MIGRATIONS` in the same
module.

## Migrations

| Version | Name | Adds |
|---|---|---|
| 1 | `001_initial` | `schema_migrations`, `runs`, `tasks`, `attempts`, `receipts`, `effects`, `messages`, `checkpoints`, `outbox` |
| 2 | `002_reservations` | `reservations` (atomic allocation) |
| 3 | `003_leases` | `leases` (worker leasing / fencing) |
| 4 | `004_cancellations` | `cancellations` (cancellation intents) |

Every migration is idempotent (`CREATE TABLE IF NOT EXISTS`,
`INSERT ... ON CONFLICT DO NOTHING`) and runs in its own
transaction, recorded in `schema_migrations` only on success.

## Apply

Migrations apply automatically when a `PostgresRunStore` is
constructed (`migrate=True`, the default). To apply explicitly:

```python
# requires-live: postgres
import os

from pyagent_swarm.postgres_store import PostgresRunStore, apply_migrations

store = PostgresRunStore(os.environ["PYAGENT_SWARM_PG_DSN"])
applied = apply_migrations(store.conn)  # [] when already up to date
print(store.applied_migrations())      # [1, 2, 3, 4]
```

Inspect from `psql`:

```sql
SELECT version, name, applied_at FROM schema_migrations ORDER BY version;
```

## Roll back

Each migration ships a `down` statement. Roll back one migration:

```python
# requires-live: postgres
from pyagent_swarm.postgres_store import (
    MIGRATIONS,
    apply_migrations,
    rollback_migration,
)

rollback_migration(store.conn, MIGRATIONS[3])  # drops `cancellations`
print(store.applied_migrations())  # [1, 2, 3]
# Put it back: the runbook leaves the database whole.
applied = apply_migrations(store.conn)
print(applied, store.applied_migrations())  # [4] [1, 2, 3, 4]
```

Rules (plan §20 — additive changes during compatibility windows):

- **Live rollback keeps the store readable.** Never roll back
  migration 001 on a live database: its `down` drops every Phase 3
  table. It exists only to tear down a test database.
- Roll back in reverse version order, one migration at a time,
  verifying `applied_migrations()` after each step.
- Do not run an older worker against a newer checkpoint format:
  a rollback that removes a table a running worker needs must
  wait until that worker is drained (see [recovery.md](recovery.md)).
- Accounting, outbox, and reconciliation records survive a
  feature disablement: rolling back never deletes `receipts`,
  `effects`, or unresolved `cancellations`.

## Compatibility

New fields are added as JSONB payload changes (no per-field
migration) or as additive tables/columns. A migration that would
drop or rename a column a live reader needs is not a Phase 3
migration — it needs a reviewed compatibility window first.
