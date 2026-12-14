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
