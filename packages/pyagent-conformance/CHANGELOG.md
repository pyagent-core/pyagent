# Changelog

## [Unreleased]

### Added

- Package foundation: `pyagent/control/v1` event and evidence models,
  `pyagent/receipt/v1`, `pyagent/conformance-report/v1`, canonical JSON, an
  order-independent causal digest, and generated JSON Schemas.
- `pyagent/conformance/v1` scenario format with a loader that rejects YAML
  aliases, duplicate keys, unknown fields, unsupported schema keywords, oversized
  files and blueprint paths outside the scenario's directory.
- Sixteen assertions with stable `CONF-*` codes, evaluated against recorded
  evidence. Unsupported evidence is a failure unless the scenario allows a skip,
  and a handler that raises becomes an `error` result.
- External ground truth (`ground-truth/effects`) so effect counts are checked
  against what the downstream system recorded, not only what the runtime claims.
- Pairwise runtime comparison and a consensus summary.
- `EvidenceBundle.output_shape`, a values-free structure of the output, replacing
  the caller-supplied `output_schema_digest`, which is now derived.
- `FaultRecord.grant_id` and `AssertionResult.unsupported`.
- `pyagent_conformance.runtime`: a fsynced evidence recorder that resumes after a
  restart, fault injection driven by it, a scripted model, a policy oracle, a
  SQLite effect journal, a deliberately non-idempotent external bank and a child
  process harness that restarts a runtime after a real crash.
- Scenario runner (`run_scenario`) with a probe per runtime, receipts and JSON,
  Markdown and JUnit reports. Probes are found through the
  `pyagent_conformance.probes` entry-point group; `PyAgentProbe` and
  `LangGraphProbe` ship with the package and know which patterns run agents in
  order.
- Behavior-mode scenarios: a `BehaviorProbe` runs governed-effect runtimes in a
  child process, with two independent reference runtimes (`native` and
  `langgraph`) in `pyagent_conformance.governed` and five golden scenarios
  covering allow, deny, idempotency conflict, crash before and after the commit,
  and revocation.
- `pyagent-conformance` command: `validate`, `run`, `compare`, `inspect`,
  `probes` and `schema`, with exit codes 0 (conformed), 1 (did not conform),
  2 (invalid input) and 3 (harness error).
- Examples under `examples/` and negative controls: runtimes that pay twice,
  bypass policy, ignore revocation, never finish and hang are each caught by the
  assertion written for that mistake.

### Changed

- Requires `pyagent-blueprint>=0.4.0`.
- The comparison's workflow-path category now carries the agent list, so a
  runtime that reports no agents is shown as missing evidence rather than as a
  difference of intent.
