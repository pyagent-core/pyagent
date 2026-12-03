# Remote delegation example (Phase 5)

Two independent deployments exchange a task and an artifact over A2A,
and a tool gateway calls tools over MCP — over the real transports,
with nothing mocked.

## Files

- `run_example.py` — the runnable example. Starts a real A2A server
  (stdlib `http.server` in a thread), delegates a research task to it
  with a real `RemoteAgentClient`, subscribes to state updates, waits
  for completion, receives an artifact, then cancels a slow second
  delegation mid-flight to show cancellation reconciliation. Then it
  spawns `mcp_server.py` over stdio through a real `MCPGateway`,
  negotiates the MCP protocol version, lists tools, and calls `echo`,
  `add`, and `read_note` (the last with a gateway-injected credential).
- `mcp_server.py` — a real MCP server over stdio (`initialize`,
  `tools/list`, `tools/call`). It is also the server fixture used by
  `tests/test_mcp.py`.

## Run

From the package root (`packages/pyagent-swarm`):

```bash
PYTHONPATH=src python3 examples/remote_delegation/run_example.py
```

Expected output (ids vary): the agent card is fetched and the A2A
version pinned, registration succeeds, the delegation returns a remote
task id and the `external contract-only execution` boundary, the
subscription reports the `submitted → working → completed` states, the
remote result and its `research-note.md` artifact arrive, the slow
task's cancellation is first reported `pending` and then settles, and
the MCP calls return their results without the injected credential
ever appearing in the caller's output.

## Trust notes

- The A2A shared secret (`example-shared-secret`) is an example value
  provisioned to both sides out of band. Real deployments must use a
  per-deployment secret distributed through their own secret
  management, never a value committed to a repository.
- The MCP `read_note` credential (`fixture-secret-key`) is likewise a
  fixture value. The gateway holds it and injects it per call; the
  example asserts it never appears in the result the caller receives.
