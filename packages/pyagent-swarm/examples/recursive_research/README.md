# Recursive research example (§16.1–16.3)

A runnable local version of the §16.1 blueprint: a coordinator spawns a
researcher, which spawns one deeper researcher (grandchild), and the
results flow back up. Everything runs in-process with
`MockModelDriver` canned responses — no network, no provider, no API
keys.

## Files

- `research.swarm.yaml` — the §16.1 blueprint in YAML (needs PyYAML to
  load; JSON always works).
- `research.swarm.json` — the same spec as JSON.
- `run_example.py` — the runnable example (stdlib + this package).

## How to run

From the package root (`packages/pyagent-swarm`):

```bash
PYTHONPATH=src python3 examples/recursive_research/run_example.py
```

Or load the spec file instead of building the runtime directly:

```bash
PYTHONPATH=src python3 examples/recursive_research/run_example.py --blueprint
```

Expected output: status `succeeded`, a coordinated summary, and a
three-level task tree (`root -> child -> grandchild`), ending with
`grandchild exists: OK`.

With the package installed (`pip install -e .`), the `PYTHONPATH=src`
prefix is unnecessary.

## CLI equivalents

```bash
pyagent-swarm validate examples/recursive_research/research.swarm.yaml
pyagent-swarm run examples/recursive_research/research.swarm.yaml \
  --workflow recursive-research \
  --input-file request.json
```

`request.json` should contain an object such as
`{"question": "Compare approaches to recursive delegation."}`.

Note: `pyagent-swarm run` with the stock spec will report the run as
failed. The spec declares no coordinator handler, so the coordinator
falls back to the mock model driver, whose output has no sources — and
`research-report/v1` requires at least one source. That is the
protocol working as designed: an unhandled coordinator cannot produce
a valid research report. `run_example.py` registers real handlers for
both agents, which is the working path in Phase 1.

## What the handlers do

- **Coordinator** (`coordinator_handler`): spawns one researcher with
  `ChildLimits(max_tokens=20000)` and idempotency key `research-1`,
  waits for it, and returns `summary + sources`.
- **Researcher** (`researcher_handler`): while `task.depth < 2` it
  spawns another researcher with `ChildLimits(max_tokens=5000)`, waits,
  and folds the child's summary into its own; at depth 2 it answers
  directly. Every report returns two sources, satisfying
  `research-report/v1`.
