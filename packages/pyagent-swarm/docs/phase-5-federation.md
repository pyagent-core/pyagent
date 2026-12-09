# Phase 5 — A2A federation and MCP tools

Phase 5 implements plan §15 (external protocols and trust boundaries)
and the §17 Phase 5 deliverables: a real A2A client/server, a real MCP
stdio client, and remote-delegation examples that run end to end over
the real transports. Everything in this page describes code that
exists in `packages/pyagent-swarm` and is covered by
`tests/test_a2a.py` (16 tests) and `tests/test_mcp.py` (11 tests); the
limitations at the end are stated as limitations, not as features.

Standard library only. No new dependency was needed, so no
`pyproject.toml` change is required for Phase 5: the `a2a` and `mcp`
extras remain empty.

## A2A — `src/pyagent_swarm/integrations/a2a.py`

A real JSON-RPC 2.0 client (`RemoteAgentClient`) and server
(`A2AServer`) over HTTP, using only `http.server` / `urllib`.

### Pinned version

The pinned A2A protocol version is **`0.3.0`**
(`SUPPORTED_A2A_VERSIONS == ("0.3.0",)`). The client fetches the
Agent Card and pins the version from it; the server checks the
`X-A2A-Version` header on every request. A peer speaking another
version gets an explicit `A2AVersionMismatchError` (JSON-RPC error
`-32002` on the wire) — never a silent fallback. This is tested with
both a card advertising `9.9.9` and a signed RPC request carrying a
`9.9.9` version header.

### Agent Card

The server serves a real agent-card document at
`/.well-known/agent-card.json` (and `/agent-card`): name, URL, agent
version, `protocolVersion`, description, capabilities, skills, and
`enforcementBoundary`. The client fetches it with
`RemoteAgentClient.fetch_agent_card()` and validates the protocol
version before doing anything else. The card is a public discovery
document and is served unsigned; everything that *acts* is signed
(see below).

### Authenticated registration — no trust-on-first-use

The shared secret is provisioned out of band to both deployments.
Registration (`POST /register`) and every JSON-RPC call are signed
with HMAC-SHA256 over `METHOD SP path` plus the exact request body
(`X-A2A-Signature` header). The server verifies the signature before
any other work. An unsigned or wrongly signed request is rejected
with HTTP 401 and creates no registration, task, or subscription.
Registration returns a registration id and a lease expiry
(`lease_seconds`, default 3600). Every JSON-RPC call must name a
live registration in the `X-A2A-Registration` header; a missing,
unknown or expired one is refused with JSON-RPC error -32003.
`RemoteAgentClient` registers and renews on its own; any other client
has to do both. There is no unauthenticated
first-contact path: a client constructed without a secret (or without
a base URL) is unconfigured, and `delegate()` refuses with
`A2A_UNSUPPORTED`, exactly as the Phase 1 stub did.

```python
import threading
from pyagent_swarm.integrations.a2a import (
    A2AServer,
    AgentCard,
    RemoteAgentClient,
)


def handler(task_input, cancel_event):
    return {
        "summary": f"Remote note on: {task_input.get('text', '')}",
        "sources": ["https://example.org/remote-source-1"],
    }


card = AgentCard(name="remote-researcher", url="", version="1.0.0")
server = A2AServer("127.0.0.1", 0, "shared-secret", card, handler)
with server:
    card.url = server.url
    client = RemoteAgentClient(card, tenant="tenant-1", secret="shared-secret", base_url=server.url)
    client.fetch_agent_card()  # pins A2A 0.3.0
    client.register(principal="host")  # HMAC-signed; 401 on a wrong secret
    done = client.wait_for(
        client.delegate({"question": "hi"}, idempotency_key="doc-001").remote_task_id
    )
    print(done.state, done.result["summary"])
```

### Remote task send / subscribe

JSON-RPC methods: `message/send`, `tasks/get`, `tasks/cancel`,
`tasks/subscribe`. `delegate()` sends a task and returns a
`RemoteDelegation` (local id, remote task id, remote context id,
mapped `TaskState`, result, artifacts, enforcement boundary).
`subscribe()` polls `tasks/subscribe` from a stored cursor and
returns state-update events (`submitted → working → completed`);
`wait_for()` polls `tasks/get` until the remote task is terminal.
Local and remote states map through the same table as Phase 1
(`completed` ↔ `SUCCEEDED`, `canceled` ↔ `CANCELLED`, unknown remote
states → `IN_DOUBT`).

### Delivery deduplication — sends are not assumed idempotent

Deduplication is implemented, not assumed. The server deduplicates
by the stable `messageId`: resending the same message id returns the
same remote task without re-executing the handler. The client
deduplicates too: re-delegating with the same `idempotency_key`
returns the cached delegation, and subscription events are
deduplicated by stable event id. Both layers are tested, including a
raw second `message/send` with the same `messageId` against the
server.

### Reconnect

`reconnect()` re-fetches the Agent Card (re-pinning the version),
re-registers, and keeps every stored subscription cursor, so a
resumed subscription neither loses nor replays events. Tested:
subscribe, reconnect, subscribe again yields no replayed events.

### Cancellation reconciliation

`cancel()` returns a `CancellationResult` whose `status` is one of:

- `confirmed` — the remote task is now in the cancelled state
  (cancelled before execution started, or confirmed after the fact).
- `pending` — cancellation was requested and accepted, but the
  remote task is still running; its outcome is not yet known.
- `uncertain` — whether the remote work stopped cannot be
  established, e.g. the task already reached a terminal
  non-cancelled state, or the server does not know the task.

A send is never reported as confirmed-cancelled when it is not.
The server's handler receives a `threading.Event` that is set on
cancellation; if the handler returns while the event is set, the
recorded outcome is `canceled`, so a cancellation that races
completion is reconciled from what actually happened.

### Local / remote identity separation

`RemoteTaskMapping` is the explicit mapping table: a local task id
is never sent as a remote task id. The server mints its own remote
task and context ids; `RemoteAgentClient.mappings` (local →
mapping) and the reverse lookup are the only place the two
namespaces meet. Every `RemoteDelegation` carries both ids.

### Enforcement boundary

Every remote delegation reports its boundary. The default is
`external contract-only execution`; a deployment may advertise
`trusted remote extension` on its card when a stronger governance
arrangement exists. A remote capability claim alone never proves
transitive descendant control — the server's private internal
descendants stay outside the managed tree.

### Server handler contract

`A2AServer(host, port, secret, card, handler, tenant=...)` takes a
`handler(task_input, cancel_event) -> dict`. The input dict carries
the message text under `"text"` and the full message under
`"message"`. The returned dict becomes the task `result`; an
`"artifacts"` key (a list of `{"name", "content", "mediaType"}`
dicts) is returned as the task's artifacts. A handler that raises is
recorded as a failed task, not a server crash. `A2AServer` is a
context manager (`with server:` starts and stops it) and binds port
`0` for an OS-assigned port (`server.url` then gives the base URL).

## MCP — `src/pyagent_swarm/integrations/mcp.py`

A real JSON-RPC MCP client over the stdio transport: the gateway
spawns the server as a subprocess and speaks newline-delimited
JSON-RPC 2.0 over its stdin/stdout (reader thread + response queue,
one in-flight request at a time).

### Initialize with version negotiation

`start()` spawns the server, sends `initialize` with
`protocolVersion: "2025-06-18"`, then `notifications/initialized`.
The negotiated version must be in `SUPPORTED_MCP_VERSIONS`
(`"2025-06-18"`, `"2024-11-05"`); anything else raises
`MCPVersionMismatchError` and the process is closed. Tested with a
server that answers `1999-01-01`.

```python
import sys
from pyagent_swarm.integrations.mcp import MCPGateway

gateway = MCPGateway(
    tenant="tenant-1",
    command=[sys.executable, "examples/remote_delegation/mcp_server.py"],
    allowed_tools={"task-1": {"echo", "add", "read_note"}},
    credentials={"read_note": {"api_key": "fixture-secret-key"}},
)
gateway.start()  # negotiated_version == "2025-06-18"
print(gateway.list_tools())  # ['echo', 'add', 'read_note']
result = gateway.call_tool("task-1", "echo", {"text": "hello"})
print(result["content"][0]["text"])  # hello
gateway.close()
```

### tools/list vs tools/call — discovery is not authorization

`list_tools()` returns every tool the server discovers, including
tools the current task is *not* authorized to call.
`authorize_tool_call(task_id, tool_name, arguments)` checks, in
order and before any dispatch: the gateway is configured; the lease
has not expired; a task id was supplied; the tool was discovered;
the tool is allowed for *that* task (`allowed_tools` is either a
set of tool names, or a `task_id → set of tool names` mapping).
It returns a report dict — `authorized`, `reason`, `diagnostic`,
`enforcement_boundary`, `tool`, `task_id` — and stores it as
`last_authorization`. `call_tool()` authorizes first and raises
`AdmissionError` (carrying the boundary and reason) when refused.
A gateway constructed without a server `command` is unconfigured:
`list_tools()` returns `[]`, authorization denies with
`MCP_UNSUPPORTED`, and `call_tool()` raises
`UnsupportedCapabilityError` — the Phase 1 stub behaviour, preserved.

### Task-bound authorization and lease

Authorization is per task and per call, and the gateway lease bounds
it: a gateway whose `lease_expiry` has passed refuses every call
with diagnostic `lease_expired`. The default policy is deny:
`allowed_tools=None` authorizes nothing.

### Credential brokerage

Credentials are held by the gateway (`credentials: {tool_name:
{field: value}}`) and injected per call into the arguments the
*server* receives; injected fields win over anything the caller
supplied under the same key. The caller never sees them: there is
no accessor that returns them, and `call_tool()` redacts any
credential value from the result before returning it (the example
server deliberately echoes the received key back, so the redaction
is observable in tests — the caller sees `[redacted]`).

### Enforcement-boundary reporting

Every authorization report states the boundary
(`local managed execution` — the gateway authorizes and brokers)
and that the tool itself executes in the external MCP server
process (`tool_execution` field in the report), plus exactly what
was or was not authorized and why.

## Remote-delegation example — `examples/remote_delegation/`

`run_example.py` runs end to end over the real transports, with
nothing mocked: a real `A2AServer` (loopback HTTP) executes a
research task and returns a `research-note.md` artifact; the client
subscribes to its state updates; a second slow delegation is
cancelled mid-flight (`pending`, then settles `cancelled`); then a
real `MCPGateway` spawns `mcp_server.py` over stdio and calls
`echo`, `add`, and `read_note` (credential injected by the gateway).
`mcp_server.py` is the same server `tests/test_mcp.py` runs against.
`README.md` in that directory documents the trust notes for the
example secret and fixture credential.

```bash
# from packages/pyagent-swarm
PYTHONPATH=src python3 examples/remote_delegation/run_example.py
```

Expected output (ids vary): agent card fetched at A2A `0.3.0`,
registration succeeds, delegation reports the
`external contract-only execution` boundary, subscription events
`['submitted', 'working', 'completed']`, the remote result and its
artifact arrive, the slow task's cancellation is `pending` and then
settles `cancelled`, and the MCP calls return their results with the
injected credential shown as `[redacted]`.

## Acceptance gate (§17 Phase 5) — status

- Independent deployments exchange tasks and artifacts: tested
  (`test_two_deployments_exchange_tasks_and_artifacts` — two servers
  with different secrets delegate to each other and both receive
  artifacts).
- Network interruption preserves tracking and reconciles outcomes:
  tested (`test_server_restart_mid_task_preserves_tracking_and_reconciles`
  — server restarted mid-task; the client keeps its local task id,
  idempotency key, and mapping, re-issues under the same stable
  message id, and reconciles a successful outcome with its artifact).
  See the limitation below: the *remote work itself* may run again
  after a restart.
- Version mismatch and unsupported governance are explicit: version
  mismatch raises on both transports; unconfigured clients/gateways
  refuse with `A2A_UNSUPPORTED` / `MCP_UNSUPPORTED`; unauthorized
  tool calls raise with the boundary reported.
- Remote cancellation uncertainty and private descendant boundaries
  are represented accurately: `confirmed` / `pending` / `uncertain`
  cancellation states, and the contract-only boundary on every
  remote delegation.

## Limitations — what this does not do

- **Server state is in-memory.** `A2AServer` keeps tasks,
  registrations, and subscription cursors in memory. A restart
  loses in-flight remote tasks: the client reconciles by re-issuing
  under the same stable message id, but the remote work runs again
  on the new server. Exactly-once remote execution across a server
  restart needs durable server-side state (a Phase 3 `RunStore`
  backing for the server), which is not implemented here.
- **No TLS.** The A2A transport is plain HTTP. It is intended for
  loopback or a trusted network behind a terminating reverse proxy;
  confidentiality on an untrusted network needs TLS termination in
  front of the server, which is a deployment concern, not part of
  this module.
- **Shared-secret provisioning is out of band.** This module signs
  and verifies; it does not distribute, rotate, or store secrets.
  The example secret is an example value only.
- **MCP server is one subprocess, unsandboxed.** The gateway spawns
  the configured command and brokers its credentials; it does not
  sandbox the server process, restrict its egress, or enforce
  resource limits — those belong to supervised deployment (Phase 3).
- **No `SwarmSession.delegate` wiring yet.** `RemoteAgentClient`
  is a standalone client; `SwarmSession.delegate` still resolves
  local registrations only (runtime-owned; another worker's scope).
  Remote delegation through the session API is a follow-up, not
  part of this phase's code.

## Running the tests

```bash
# from packages/pyagent-swarm
PYTHONPATH=src python3 -m pytest tests/test_a2a.py tests/test_mcp.py -q
PYTHONPATH=src python3 -m pytest tests -q   # full suite
```
