# Examples

Three runnable examples ship in `examples/`. Each runs locally
with no network and no provider; each is executed as a subprocess
by `tests/test_evaluation_regression.py`, so a broken example
fails the suite.

## Recursive research — `examples/recursive_research/`

The §23 first increment: one native root, one recursively spawning
child, shared limits, structured results. `research.swarm.yaml` /
`research.swarm.json` is the §16.1 spec; `run_example.py` runs it
directly and via `--blueprint` (`SwarmRuntime.from_blueprint`).

```console
PYTHONPATH=src python3 examples/recursive_research/run_example.py
PYTHONPATH=src python3 examples/recursive_research/run_example.py --blueprint
```

```python
import sys

sys.path.insert(0, "examples/recursive_research")
import run_example

# main([]): no CLI flags — the runner's own argv must not leak in.
assert run_example.main([]) == 0
```

Both modes assert the same shape: root → child → grandchild, all
succeeded.

## Deep Agents interop — `examples/deepagents_interop/`

Native → Deep Agents → native, with the deterministic fake chat
model (no keys, no network). `run_example.py` runs the mixed
dispatch; `spike.py` is the delegation-control spike (its measured
results are in `SPIKE.md`: default subagent disabled, custom
subagent spec refused, filesystem writes denied).

```console
PYTHONPATH=src python3 examples/deepagents_interop/run_example.py
PYTHONPATH=src python3 examples/deepagents_interop/spike.py
```

## Remote delegation — `examples/remote_delegation/`

Real A2A + MCP end to end over local transports: a real
`A2AServer` (stdlib HTTP in a thread) serves an Agent Card and
executes a research task for a real `RemoteAgentClient`, including
a mid-flight cancellation; a real `MCPGateway` spawns
`mcp_server.py` over stdio and calls `echo` and `read_note`
(the latter with a brokered credential).

```console
PYTHONPATH=src python3 examples/remote_delegation/run_example.py
```

Both deployments are local (`127.0.0.1` + a subprocess); no network
beyond loopback and no provider are involved.
