---
description: "How pyagent-conformance observes agent runtimes, normalizes what they did into evidence, and judges it — the observation boundary, probes, governed-effect runtimes and what a comparison can and cannot prove."
---

# Behavioral conformance

**Verb: Verify.** `pyagent-conformance` is a separate package that checks what runtimes did. It
does not execute agents for you, and nothing else in PyAgent depends on it.

## What it solves

Two runtimes can produce the same text and still differ in what matters operationally: one pays
twice after a restart, one skips an authorization check, one never reports that a run ended.
Comparing outputs finds none of that. Comparing normalized evidence does.

## How it fits together

```mermaid
flowchart LR
    S[Scenario YAML] --> R[Runner]
    R --> P1[Probe: PyAgent]
    R --> P2[Probe: LangGraph]
    R --> P3[Probe: governed-effect runtime]
    P1 --> E1[Evidence bundle]
    P2 --> E2[Evidence bundle]
    P3 --> E3[Evidence bundle]
    E1 & E2 & E3 --> A[Assertions]
    E1 & E2 & E3 --> C[Pairwise comparison]
    A & C --> REP[report.json · report.md · junit.xml]
```

1. **Scenario.** A reviewable file names the subject, the faults to inject and the assertions.
2. **Probe.** One per runtime. It runs the subject and turns what happened into `pyagent/control/v1`
   events: a closed vocabulary covering lifecycle, agents, authority, effects, recovery and faults.
3. **Evidence bundle.** The events, plus which categories the runtime could not observe, and an
   order-independent canonical digest that ignores ids, timing and environment.
4. **Judgement.** Assertions read the bundles. A comparison reduces each bundle to the facts
   runtimes must agree on and names every difference.

## The observation boundary

A runtime reports what it does through `pyagent-blueprint`'s adapter contract, not through
conformance-specific hooks. An adapter that declares `RUNTIME_EVENTS` emits workflow and agent
events to an event sink the probe provides, and one that declares `SCRIPTED_MODEL` answers from a
script instead of calling a model. Both are optional. The reference `pyagent` and `langgraph`
adapters implement both, and the probe never imports LangGraph.

## Where causal order comes from

Assertions about order read `caused_by` links only. Events with no path between them are
concurrent and are never required to appear in one order. For adapters the probe knows run their
agents in order, such as a pipeline, each agent's start is caused by the previous agent's end. For
parallel patterns only the structure is recorded: every agent starts after the workflow starts and
the workflow ends after every agent ends. Such links are marked `derived`, because a probe
inferred them rather than the runtime asserting them.

## Governed-effect runtimes

Behavior scenarios test the hard case: an action with a side effect, under authority, across a
crash. The runtime runs in a child process. A fault, such as `terminate_process` right after
`effect.committed`, fires from the evidence recorder after the event is on disk, and the harness
restarts the process. The runtime recovers from an effect journal it was given, and an
independent fake bank counts what it was actually asked to do. A runtime that reports one commit
while the bank recorded two fails, whatever its events say.

## What a comparison can and cannot prove

- Equivalence means the compared facts matched: terminal state, intent, workflow path, policy
  decisions, effects, recovery, errors, state isolation and output structure.
- A runtime does not become equivalent by saying less: a category only one side could observe is
  a reported divergence.
- Outputs are compared by structure, not text, and evidence never holds raw payloads.
- The scripted model and fake bank make runs deterministic. They also mean a pass is evidence about
  the control behavior the scenario exercised, not about live models or real systems.

See the [package page](../packages/conformance.md) for the CLI, scenarios and assertions.
