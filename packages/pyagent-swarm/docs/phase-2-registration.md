# Phase 2 — Registration, Protocols, Communication

Phase 2 implements plan §9 (authenticated self-registration and
discovery), §10 (protocol enforcement), §11 (communication), and §12
(context, artifacts, and memory) for the local, single-process
profile. Everything on this page is implemented and tested in
`pyagent_swarm`; anything that is not is called out under
[Not yet done](#not-yet-done).

Acceptance gate (plan §17, Phase 2): spoofed identities, expired
registrations, incompatible profiles, invalid transitions, and
conflicting duplicate commands produce deterministic outcomes;
discovery returns only eligible candidates; context compression
cannot remove pending task obligations.

## Registration and bootstrap admission — `registry.py`

`Registry` owns authenticated self-registration, leases, and
discovery. It holds one secret, generated with `secrets.token_bytes`
when none is supplied, used only to sign and verify bootstrap tokens.

### Bootstrap identity

The host issues a short-lived bootstrap identity with
`issue_bootstrap(tenant, ttl_seconds=60)`; the instance presents it
when registering. Verification is HMAC-SHA256 over the canonical
token payload, compared with `hmac.compare_digest` — never a plain
string compare. A token is single-use: once consumed, presenting it
again is rejected. Forged, tampered, expired, replayed, and
wrong-tenant tokens are all rejected with `AdmissionError`.

```python
from pyagent_swarm.contracts import Capability
from pyagent_swarm.registry import DiscoveryQuery, Registry, RegistrationRequest

registry = Registry(
    approved_definitions=frozenset({"digest-researcher"}),
    allowed_namespaces=frozenset({"pyagent"}),
)
token = registry.issue_bootstrap("tenant_1")
agent = registry.register(
    token,
    RegistrationRequest(
        tenant="tenant_1",
        principal="host-1",
        namespace="pyagent",
        name="researcher",
        version="1.0.0",
        definition_digest="digest-researcher",
        locator="local://researcher-1",
        protocols=frozenset({"research-report/v1"}),
        verified_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
    ),
)
print(agent.registration.incarnation)  # 1
found = registry.discover(
    DiscoveryQuery(
        tenant="tenant_1",
        requester="host-1",
        required_capabilities=frozenset({Capability.SPAWN_ADMISSION}),
    )
)
print(len(found))  # 1
```

### Admission checks

`register()` applies these checks, in order: the bootstrap token
verifies and belongs to the request's tenant; the readiness value is
one of `ready`, `not_ready`, `draining`; the definition digest is
approved (when an approval set is configured); the namespace is owned
(when a namespace set is configured); every claimed protocol is in
the supported set (default: `research-report/v1`); and the locator
passes endpoint policy (`EndpointPolicy`: allowed schemes, default
`local` and `https` — plain `http` is refused — plus a blocked-host
list).

### Leases, heartbeats, incarnation

Every registration carries a lease (`lease_seconds`, default 300).
`renew()` extends a live lease; `heartbeat()` renews the lease and
publishes readiness and load. A heartbeat establishes liveness, not
correctness: it never changes verified capabilities. Renewing or
heartbeating an expired lease is refused — the instance must
re-register, and re-registration after expiry bumps the incarnation
id, so a new incarnation is never confused with the old one.
`prune_expired()` drops expired registrations but keeps the
incarnation counters, so the next registration still bumps past the
pruned one.

Expiry removes a registration from discovery, and
`check_commit_allowed()` fences its state commits: an expired or
not-ready registration cannot commit, even though it may still have
tasks in flight. Removing an agent from search alone does not revoke
its access — the fence is the revocation mechanism.

### Advertised vs verified capabilities

A registration carries both. Advertised capabilities are claims;
verified capabilities are what the Swarm has actually probed. Only
verified capabilities satisfy discovery queries or admission, so a
capability claim never grants authority by itself.

### Discovery

`discover(DiscoveryQuery)` applies hard filters before any ranking:

1. the requester is authorized for the tenant (when a per-tenant
   authorization map is configured — otherwise any requester may query);
2. tenant visibility (candidate tenant matches the query tenant);
3. the definition is approved;
4. readiness is `ready`;
5. the lease is live;
6. the locator passes endpoint policy;
7. the candidate speaks every protocol the query requires;
8. every required capability is **verified** on the candidate.

Eligible candidates are then ranked by capability relevance
(verified capabilities matching the required + desired sets), then
ascending load, then registration id for determinism.

Results are cached, but a cache entry never outlives the shortest
lease among the candidates it holds, and cached results are
re-checked for lease validity on the way out.

### Registry admission in the delegation path

`PolicyEngine` accepts an optional registry
(`PolicyEngine(ledger, registry=registry)`). When one is wired in,
`admit()` additionally requires a live, ready registration for the
child's definition digest in the parent's tenant; without a registry
the check is skipped, preserving Phase 1 behaviour. The runtime does
not pass a registry yet — see [Not yet done](#not-yet-done).

### Snapshots

`Registry.dump_snapshot(path)` writes a JSON snapshot of every
registration (live and expired) for inspection. It carries no secret
and is read-only data, never admission input.
`load_registry_snapshot(path)` reads one back.

## Protocols — `protocols.py`

### Message schemas and the schema validator

`ProtocolProfile` now carries `message_schemas`: a mapping from
message kind to a declarative schema. `research-report/v1` declares
schemas for `question` (requires a non-empty `question` string) and
`report` (requires a non-empty `summary` and at least one source).
`validate_message(profile, kind, payload)` rejects unknown kinds and
validates declared ones; a kind with no declared schema is accepted
as-is — the profile chose not to constrain it.

`validate_schema(schema, value)` is a small, stdlib-only,
JSON-schema-style validator. Supported keywords: `type`
(`string`, `integer`, `number`, `boolean`, `array`, `object`,
`null`), `required`, `properties`, `items`, `enum`, `minLength` /
`maxLength`, `minItems` / `maxItems`, `minimum` / `maximum`. Unknown
keywords are ignored, never executed: a schema is data. Errors name
the JSON path of the offending value. `integer` is exact — a boolean
is not an integer and a float is not an integer.

```python
from pyagent_swarm.protocols import research_report_v1, validate_message

print(validate_message(research_report_v1(), "question", {"question": ""}))
# ["$.question: string length 0 is less than minLength 1"]
```

### Transition validators

`TransitionValidatorRegistry` maps `(protocol_id, from_state,
to_state)` to callables. Validators are registered, reviewed code:
`register()` requires a callable and raises `TypeError` for anything
else — a dict, a string, or a schema. There is deliberately no way to
register a validator from a protocol description or agent-supplied
text; an agent-supplied protocol description never becomes an
executable validator. The module-level `transition_validators`
registry ships the reviewed `research-report/v1` completion
validator.

### Protocol state machine and completion gates

`ProtocolStateMachine` enforces one profile's domain transitions,
separate from the task lifecycle (`TaskState`): a task can wait for
input while remaining in the domain's `reviewing` state.
`transition()` raises `ProtocolError` on an unlisted transition, on a
registered validator's errors, and — for a target state with no
outgoing transitions, the profile's terminal state — on a failed
completion gate. `check_completion_gate(profile, evidence)` requires
every `required_evidence` key to be present and non-empty (a blank
string, an empty list/dict, or `null` fails). A transition to
`completed` fails when required evidence is absent.

```python
from pyagent_swarm.protocols import ProtocolStateMachine, research_report_v1

machine = ProtocolStateMachine(research_report_v1())
state = machine.transition("accepted", "researching")
state = machine.transition(state, "evidence_ready")
state = machine.transition(state, "reviewing")
state = machine.transition(
    state,
    "completed",
    evidence={"summary": "Done.", "sources": ["https://example.org"]},
)
print(state)  # completed
```

## Messaging — `messaging.py`

### Peer grants

Default permissions cover parent-child communication only. The
`MailboxRouter` enforces this for tasks it knows about:
`register_task(task_id, parent_id)` records each managed task, and a
send between two registered tasks is allowed only when they are
parent and child, when sender and recipient are the same task, or
when a live `PeerGrant` covers the pair and kind. `grant_peer()`
issues an explicit, undirected peer edge for the listed kinds (empty
means every kind), optionally scoped to one conversation and
optionally expiring; `revoke_grant()` ends it immediately, and expiry
ends it too. A grant requires both tasks to be registered managed
tasks, and is refused for a parent-child pair (that edge needs no
grant). A send involving a task the router was never told about
cannot be checked against the tree and is allowed — enforcement only
applies once the runtime registers its task tree (see
[Not yet done](#not-yet-done)).

```python
from pyagent_swarm.messaging import MailboxRouter, MessageEnvelope

router = MailboxRouter()
router.register_task("root")
router.register_task("child_a", parent_id="root")
router.register_task("child_b", parent_id="root")
router.grant_peer("child_a", "child_b")
router.send(
    MessageEnvelope(
        message_id="msg_1",
        run_id="run_1",
        task_id="child_b",
        sender="child_a",
        recipient="child_b",
        kind="request",
        payload={"text": "hi"},
    )
)
print(router.mailbox_for("child_b").count())  # 1
```

### Bounded delivery

`Mailbox` bounds (plan §11): `max_messages` (queue capacity in
envelopes), `max_bytes` (queue capacity in payload bytes),
`max_message_bytes` (one envelope may not exceed this many payload
bytes; `None` disables it), `max_retries`, and message lifetime.

- `receive()` hands an envelope out and records it in-flight with its
  delivery attempt counted. `acknowledge(message_id)` confirms
  delivery; `nack(message_id)` rejects it for retry. A nack requeues
  the envelope while attempts are within `max_retries`; the next nack
  dead-letters it with reason `retries_exhausted`. Acking or nacking
  an unknown message id raises `ProtocolError`.
- An envelope whose `deadline` has passed is refused at send.
  `purge_expired()` moves queued envelopes past their deadline to the
  dead-letter list with reason `expired` (and `receive()` purges
  before delivering). `ttl_seconds` assigns a deadline to envelopes
  sent without one.
- `dead_letters()` lists every envelope the mailbox gave up on, with
  its reason and attempt count. Dead letters are kept for inspection
  and reconciliation; they are never silently dropped and never
  automatically redelivered.

```python
from pyagent_swarm.messaging import Mailbox, MessageEnvelope

mailbox = Mailbox("task_1", max_retries=1)
mailbox.send(
    MessageEnvelope(message_id="msg_1", task_id="task_1", payload={"text": "hi"})
)
mailbox.receive()
mailbox.nack("msg_1")
mailbox.receive()
mailbox.nack("msg_1")
print([(d.reason, d.attempts) for d in mailbox.dead_letters()])
# [('retries_exhausted', 2)]
```

### Deduplication and idempotency conflicts

Unchanged from Phase 1 and covered by the acceptance gate: sending an
envelope whose `message_id` was already seen with the same canonical
payload digest is silently dropped; reusing a `message_id` with a
different payload raises `IdempotencyConflict` naming the existing
message, and the conflicting command is not delivered and leaves no
outbox record.

### Durable cursor subscriptions

`SubscriptionRegistry` provides cursor-based subscriptions:
`subscribe()` creates a subscription at cursor 0, `poll()` returns
the matching events after the cursor and advances it to the last
delivered event, and `acknowledge()` advances it monotonically (a
cursor at or below the current one is a no-op, never a rewind).
When a `RunStore` is given, each subscription's cursor is persisted
through the store's checkpoint table under the namespaced key
`"subscription:<id>"`, so a fresh registry can `restore_from_store()`
and resume without redelivering acknowledged events. Without a store,
cursors live in memory only. A dedicated subscriptions table is Phase
3 work.

## Context, obligations, artifacts — `context.py`

### Obligations registry

`ObligationRegistry` is the authority on what a task still owes.
`add(task_id, kind, description)` records a pending obligation;
`pending_for(task_id)` lists pending ones; `fulfill()` and
`cancel()` move an obligation out of pending (fulfilling or
cancelling a non-pending obligation raises, so a double fulfilment is
a caller bug, not a silent no-op). `obligations_for(task_id)` builds
the `Obligations` snapshot for a task. The registry lives outside any
model history: compression reads from it but never writes to it.

### Compression that preserves obligations

`compress_context(context, obligations, max_chars=500)` reduces the
evidence *content* to a summary string that fits `max_chars`, and
carries the `Obligations` object — task handles, permissions, pending
messages, budgets, and obligation ids — through unmodified, along
with the artifact references verbatim. `verify_preserved(before,
compressed)` proves the carry-over: it returns one discrepancy per
changed field (empty means preserved).

```python
from pyagent_swarm.context import (
    ChildContext,
    ContextItem,
    Obligations,
    compress_context,
    verify_preserved,
)

context = ChildContext(
    task_id="child_1",
    tenant="tenant_1",
    evidence=[ContextItem(content="evidence " * 500, source="retrieval")],
)
obligations = Obligations(
    task_id="child_1",
    handles=["task_9"],
    permissions=frozenset({"search"}),
    pending_messages=2,
    budget_tokens_remaining=5000,
    obligation_ids=["obl_1"],
)
compressed = compress_context(context, obligations, max_chars=50)
print(len(compressed.summary), verify_preserved(obligations, compressed))
# 50 []
```

### Artifact references

`ArtifactRef` is a reference, not the artifact's bytes: it carries
the digest (so content can be verified on fetch), the owner tenant
and access policy, sensitivity, and provenance (which task produced
it, from what source). `check_artifact_access(ref,
requester_tenant)` allows the owner tenant always, and any other
tenant only when the access policy is `shared` or `public` — a
`private` artifact never crosses a tenant boundary.
`build_child_context()` accepts `artifacts=[...]`; they merge like
artifact refs under full-history inheritance, without duplicates.
Artifact references survive compression because they are references,
not content.

## CLI inspection commands — `cli.py`

Standalone inspection commands (plan §16.4). All of them are
exercised by `tests/test_cli.py`.

```console
pyagent-swarm agents list --registry PATH
pyagent-swarm leases list --registry PATH [--tenant TENANT] [--status ready|expired|all]
pyagent-swarm mailboxes list --store PATH --run RUN_ID [--task TASK_ID]
pyagent-swarm budgets show --store PATH --run RUN_ID
```

- `agents list --registry PATH` lists registered agents from a
  registry snapshot written by `Registry.dump_snapshot()`. It takes
  precedence over `--spec`; without either flag the command prints a
  hint. A missing snapshot file is an error.
- `leases list --registry PATH` lists registration leases with
  incarnation, status (`ready` or `expired`, from the lease expiry),
  lease expiry, and locator. `--status ready` / `--status expired`
  and `--tenant TENANT` filter the list.
- `mailboxes list --store PATH --run RUN_ID` lists, per task in the
  run, how many messages are stored for its mailbox, with message
  id, kind, sender, and sequence. `--task TASK_ID` shows one task's
  mailbox. A missing store file is an error, as is an unknown task.
- `budgets show --store PATH --run RUN_ID` shows the run's limits,
  task count, settled tokens and cost (summed from usage receipts),
  and the remaining tokens and cost. Open reservations live in the
  runtime ledger, not the store, so the remaining figures count
  settled usage only — the output says so. An unknown run is an
  error.

## Tests

- `tests/test_registry.py` (26 tests) — the acceptance-gate tests,
  named for what they prove: spoofed bootstrap identity rejected;
  expired registration excluded from discovery and its commits
  fenced; incompatible protocol profile rejected at admission;
  invalid lifecycle transition rejected deterministically;
  conflicting duplicate command produces an explicit conflict;
  discovery returns only eligible candidates, and ineligible ones
  are filtered even when they rank higher on relevance.
- `tests/test_protocols.py` — schema validation, message validation,
  the transition-validator registry (including the refusal of
  non-callable descriptions), the protocol state machine, and
  completion gates.
- `tests/test_messaging.py` — peer grants, bounded delivery
  (per-message size, TTL/expiry, ack/nack retries, dead letters),
  and durable cursor subscriptions.
- `tests/test_context.py` — the obligations registry and the
  acceptance-gate test that compression cannot remove pending task
  obligations, plus artifact references and tenant-scoped access.
- `tests/test_policy.py` — registry admission through the policy
  engine.
- `tests/test_cli.py` — every new inspection command, against a real
  registry snapshot and a real SQLite store.

## Not yet done

- **Runtime wiring (needs a coordinator decision, small hook):**
  `SwarmRuntime` does not yet pass a `Registry` to the
  `PolicyEngine` it builds in `create_run`, and does not register
  tasks with the `MailboxRouter`'s task tree. Until that hook lands,
  registry admission is available through `PolicyEngine` but not
  enforced on the runtime's spawn path, and peer-policy enforcement
  applies only to tasks explicitly registered with the router.
  `runtime.py` was not edited for this; the hook is reported to the
  coordinator.
- **Durable subscriptions:** cursors persist through the store's
  checkpoint table under a namespaced key. A dedicated subscriptions
  table is Phase 3 work (the store schema is Phase 3 scope).
- **Remote registration:** the registry admits `local://` and
  `https://` locators and validates them against endpoint policy, but
  no remote transport exists yet — remote delegation and A2A
  federation are Phase 5.
- **Deep Agents / MCP / Postgres:** untouched by this phase; owned by
  their own workers.
