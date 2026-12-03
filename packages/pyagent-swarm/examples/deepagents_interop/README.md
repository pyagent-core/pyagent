# Deep Agents interop examples

Native-to-Deep-Agents interoperability for PyAgent Swarm (plan §14,
§17 Phase 4). Everything here runs offline with a deterministic fake
model — no API keys, no network.

## `run_example.py`

The native → Deep Agents → native recursion from the Phase 4
acceptance gate: a native coordinator spawns a Deep Agents researcher,
whose model delegates through the governed `swarm_spawn` tool to a
native leaf researcher, all under one run ledger.

```bash
PYTHONPATH=src python3 examples/deepagents_interop/run_example.py
```

Prints the run status, the combined summary, the three-level task
tree, the ledger totals, and the typed `swarm.backend.deepagents.*`
events. Exits non-zero if the run does not succeed.

## `spike.py`

The Phase 0 delegation-control spike, re-runnable: exercises the
default, custom, synchronous, asynchronous, and nested delegation
paths against the real SDK and prints PASS / REFUSED per path.

```bash
PYTHONPATH=src python3 examples/deepagents_interop/spike.py
```

Measured results are recorded in `SPIKE.md`.

## Setup

Both scripts need the `deepagents` extra:

```bash
pip install 'deepagents==0.7.44' 'langchain-core==1.8.5'
```

(`deepagents==0.7.44` is the pinned version the backend was built and
tested against; see `docs/phase-4-deepagents.md`.)
