# PyAgent Swarm — Documentation

Governed runtime for recursive agents: bounded delegation, admission,
budget and protocol controls, durable supervised execution, Deep
Agents execution, and A2A / MCP federation. Version 0.1.0.

## Start here

- [Getting started](getting-started.md) — install, run the first
  workflow in five minutes, then run it from a spec file.
- [Concepts](concepts.md) — runs, tasks, admission, budgets,
  protocols, mailboxes, effects, and the enforcement boundaries.
- [Examples](examples.md) — the three runnable examples and what
  each one proves.

## Reference

- [API reference](api-reference.md) — the real public surface, by
  module. Every name listed resolves in the code; see
  `tests/test_docs_accuracy.py`.
- [CLI reference](cli-reference.md) — every `pyagent-swarm`
  command, with working examples. Every command is exercised by
  the CLI tests.
- [Capability matrix](capability-matrix.md) — what is enforced,
  what is refused by design, and what is not yet validated. Written
  from measured results and `OPEN_ITEMS.md`, not from aspirations.
- [Supported versions](supported-versions.md) — the versions
  actually tested, and the limitations measured on this build.

## Operating

- [Deployment](deployment.md) — deployment profiles (local,
  supervised workers, Postgres, federation).
- [Migrations](migrations.md) — SQLite and Postgres schemas, the
  001–004 migrations, and the tested rollback rehearsal.
- [Operations](operations.md) — recovery, cancellation, retention,
  and the runbooks.
- [Evaluation results](evaluation-results.md) — the measured
  controlled-budget comparison (single-agent vs flat-team vs
  recursive).

## Per-phase detail

- [Phase 2 — Registration, protocols, communication](phase-2-registration.md)
- [Phase 3 — Durability](phase-3-durability.md)
- [Phase 4 — Deep Agents](phase-4-deepagents.md)
- [Phase 5 — Federation](phase-5-federation.md)

## Runbooks

- [Cancellation](runbooks/cancellation.md)
- [Failure](runbooks/failure.md)
- [Migration](runbooks/migration.md)
- [Recovery](runbooks/recovery.md)
- [Retention](runbooks/retention.md)

## Honesty rule

No page in this set describes stubbed, unimplemented, or
unvalidated behaviour as if it works. Where something needs a live
service, a decision, or a further measurement, the page says so —
and `OPEN_ITEMS.md` at the build root is the single list of what is
still open.
