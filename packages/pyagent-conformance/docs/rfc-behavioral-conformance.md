# RFC: behavioral conformance for PyAgent runtimes

Status: implemented in the first release. The data contracts, scenario format, assertions, comparison engine, runtime fixtures, probes for the PyAgent and LangGraph adapters, governed-effect runtimes, reports and the `pyagent-conformance` command exist. Not yet published to PyPI; it waits for a `pyagent-blueprint` release with the observation API.

## Problem

`AdapterConformanceSuite` checks that an adapter compiles, runs, reports
diagnostics and keeps runs isolated. It cannot say whether two runtimes
preserved the same policy decisions, external effects, recovery behavior or
causal relationships while doing so.

## Scope

A package, `pyagent-conformance`, that records normalized runtime evidence,
asserts invariants over it and compares runtimes, deterministically and with
no live model or network.

Not in scope: a policy engine, signing or PKI, a UI, other language SDKs, LLM
judges, and any change to the frozen `pyagent/v1` Blueprint schema.

`pyagent-blueprint` keeps structural conformance (`RuntimeAdapter`,
`AdapterConformanceSuite`, compile diagnostics). This package owns runtime
evidence, behavioral assertions, fault scenarios, comparison and reports.

## Design decisions

1. **Independent ground truth.** A fake external system counts real side
   effects. Exactly-once is asserted against that count, with runtime-emitted
   events cross-checked against it.
2. **Behavior mode has a runtime contract.** Third parties implement a
   `GovernedEffectRuntime`; the PyAgent and LangGraph implementations share no
   orchestration code.
3. **Faults fire from the recorder.** The triggering event is flushed to disk
   before the fault runs, so a process kill cannot lose it.
4. **`RuntimeAdapter` signatures do not change.** Observation arguments are
   passed only to adapters whose `run()` accepts them.
5. **Scripted models arrive through the execution context.** An adapter that
   does not consume it is never marked as passing a scripted-output check.
6. **Causality is explicit.** Events carry `caused_by`. The digest hashes each
   event with its causal ancestors and descendants, so the recording order of
   concurrent events does not matter.
7. **Crash evidence is durable.** Behavior mode appends and fsyncs each event;
   attempts merge into one bundle.
8. **The oracle shares no code with what it checks.** The package does not
   import `pyagent-swarm` or `pyagent-dns`. `AuthorityRecord` can hold a
   `pyagent-dns` decision, which a test verifies.
9. **Derived causality is labelled.** `TraceEvent` has no ids or links, so the
   native probe infers structure from nesting and marks it
   `evidence.derived`.

## Event model

`pyagent/control/v1` is a closed vocabulary of 20 kinds, validated as a
discriminated union on `kind`. Total order is never compared; assertions use
happens-before relationships from `caused_by`.

## Failure semantics

- Evidence a probe cannot observe is listed in `EvidenceBundle.unavailable`.
  It is a failure or a skip as the assertion declares, never a pass.
- Runtime errors are `error`, not `skip`.
- A bundle whose `canonical_digest` does not match its behavior is rejected.
  The digest is a determinism check, not a tamper seal.

## Scenarios and assertions

A scenario (`pyagent/conformance/v1`) is YAML or JSON. Loading rejects YAML
aliases, duplicate keys, unknown fields, unsupported schema keywords, files over
1 MiB and blueprint paths that leave the scenario's directory, and reports every
problem at once.

Sixteen assertions carry stable `CONF-*` codes. Three rules apply to all of them:

- Evidence an adapter does not supply is `fail` (or `skip` with
  `allow_unsupported`) and marked `unsupported`; it is never `pass`.
- Ordering is read from `caused_by` only, never from recording order.
- `exactly_once_effect` is checked against an external `ground-truth/effects`
  attachment written by the system that suffered the effect, because a runtime's
  own events say only what it believes it did.

An output is recorded as `output_shape`, its types and keys without values. A
schema may use only `type`, `properties`, `required`, `items`,
`additionalProperties`, `title` and `description`; any other keyword is an
error, not ignored.

## Comparison

Each bundle is reduced to facts by category: terminal state, workflow intent,
workflow path, authority decisions, effects per idempotency key, recovery,
error categories, state isolation and output structure. Event ids, counts,
timing, recording order, checkpoint counts and output text are excluded. A
category only one runtime could observe is a divergence named
`evidence_unavailable`, so a runtime cannot become equivalent by saying less.
Compile diagnostic differences are reported as information, not divergence.

## Faults and crashes

Faults fire from the evidence recorder, after the triggering event is on disk, so
a runtime does not have to cooperate and a terminated process loses no evidence.
The recorder adds each injected fault as a cause of every later event; without
that a fault would be a side branch and nothing could be shown to follow it.
Which faults are spent and which grants are revoked are read from the log, so
both survive a restart. Exactly-once is judged against an external bank that is
deliberately not idempotent.

## Compatibility

Existing adapters, blueprints and the `pyagent/v1` schema are unaffected.

## Delivery

| PR | Delivers |
|---|---|
| 1 | Models, hashing, schemas |
| 2 | Observation boundary in `pyagent-blueprint` |
| 3 | Scenario loader, assertions, comparison (this document's *Scenarios and assertions* and *Comparison*) |
| 4 | Recorder, scripted model, policy oracle, effect journal, crash harness |
| 5 | Probe framework, generic probe, runner, JSON report |
| 6 | Native PyAgent probe |
| 7 | LangGraph probe and cross-runtime comparison |
| 8 | Behavior mode and the native governed runtime |
| 9 | LangGraph governed runtime |
| 10 | Markdown and JUnit reports |
| 11 | CLI |
| 12 | Integration tests, docs and release wiring |
