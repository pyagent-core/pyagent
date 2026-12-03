# CLI reference

The `pyagent-swarm` command. Every command on this page is
exercised by the CLI tests (`tests/test_cli.py`,
`tests/test_report.py`, `tests/test_docs_accuracy.py`); a command
that is not tested is not documented.

`<store>` is a SQLite file path or a Postgres DSN. `<run-id>` and
`<task-id>` are ids from a recorded run (see `runs list`).
`<spec>` is a `.json` or `.yaml` swarm spec file. `<registry>` is
a registry snapshot file written by `Registry.dump_snapshot`.

## `validate`

Validate a spec file and print its digest.

```console
$ pyagent-swarm validate <spec>
```

## `run`

Run a workflow from a spec file. Prints the result and the task
tree. Exits 0 when the root task succeeds, 1 otherwise.

```console
$ pyagent-swarm run <spec> --store <store>
```

Options: `--workflow NAME` (default: the spec's workflow),
`--input-file FILE` (JSON object for the workflow input),
`--store PATH-OR-DSN` (default: in-memory store),
`--idempotency-key KEY` (reusing a key with the same input returns
the existing run).

## `agents list`

List agent definitions from a spec file, or from a registry
snapshot (which takes precedence when both are given).

```console
$ pyagent-swarm agents list --spec <spec>
$ pyagent-swarm agents list --registry <registry>
```

## `leases list`

List registration leases from a registry snapshot.

```console
$ pyagent-swarm leases list --registry <registry>
$ pyagent-swarm leases list --registry <registry> --tenant tenant_1 --status ready
```

`--status` is `ready`, `expired`, or `all` (default).

## `mailboxes list`

List stored messages per task mailbox for a run.

```console
$ pyagent-swarm mailboxes list --store <store> --run <run-id>
$ pyagent-swarm mailboxes list --store <store> --run <run-id> --task <task-id>
```

## `budgets show`

Show a run's limits and settled usage from a store.

```console
$ pyagent-swarm budgets show --store <store> --run <run-id>
```

Settled usage only: open reservations live in the runtime ledger,
not the store.

## `runs list`

List runs recorded in a store.

```console
$ pyagent-swarm runs list --store <store>
```

## `effects list`

List effect intents for a run, or for one task.

```console
$ pyagent-swarm effects list --store <store> --run <run-id>
$ pyagent-swarm effects list --store <store> --run <run-id> --task <task-id>
```

## `report`

Render a run as a self-contained HTML report (Studio view): task
tree, protocol state, budgets, effects, mailboxes, checkpoints,
outbox, enforcement boundaries.

```console
$ pyagent-swarm report --store <store> --run <run-id> --out <out>
$ pyagent-swarm report --store <store> --run <run-id> --out <out> --registry <registry>
```

## `tasks tree`

Print the task tree for a run.

```console
$ pyagent-swarm tasks tree <run-id> --store <store>
```

## `tasks cancel`

Mark a task and its owned descendants cancelled in the store.
Terminal tasks are left alone.

```console
$ pyagent-swarm tasks cancel <task-id> --reason "Request withdrawn" --store <store>
```

## No command

```console
$ pyagent-swarm
```

Prints help and exits 2.
