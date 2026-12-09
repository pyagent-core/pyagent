# API reference

The real public surface of `pyagent_swarm`, by module. Every name
listed here resolves in the code — `tests/test_docs_accuracy.py`
imports each one and fails if it does not exist. Names not listed
here (leading-underscore helpers, test-only fixtures) are not part
of the public surface.

The package top level (`pyagent_swarm`) exports the most-used
names; everything else is imported from its module.

## `pyagent_swarm` (top level)

`__version__` (`"0.1.0"`), `SwarmRuntime`, `SwarmSession`,
`Registry`, `LeaseManager`, `RetryPolicy`, `EffectTracker`,
`CancellationManager`, `RetentionJob`, `SupervisedWorkerProfile`,
`PostgresRunStore`, `DeepAgentsBackend`, `A2AServer`,
`RemoteAgentClient`, `MCPGateway`.

Records and errors: `Run`, `RunLimits`, `Task`, `TaskSpec`,
`TaskAttempt`, `TaskHandle`, `TaskResult`, `TaskState`,
`AttemptState`, `AgentDefinition`, `AgentInstance`,
`AgentRegistration`, `Capability`, `ChildLimits`, `EffectStatus`,
`SettlementStatus`, `SwarmError`, `AdmissionError`, `BudgetError`,
`ProtocolError`, `IdempotencyConflict`,
`UnsupportedCapabilityError`.

Helpers: `new_id`, `utcnow`, `canonical_digest`.

## `pyagent_swarm.contracts`

All records, states, errors, and diagnostics above, plus:
`Artifact`, `EffectIntent`, `MessageEnvelope`, `UsageReceipt`,
`A2A_UNSUPPORTED`, `MCP_UNSUPPORTED`, `SPAWN_CONTROL_UNSUPPORTED`,
`DEEPAGENTS_NOT_INSTALLED`, `CHECKPOINT_RESUME_UNSUPPORTED`,
`TOOL_ADMISSION_UNSUPPORTED`, `USAGE_ACCOUNTING_UNSUPPORTED`,
`REMOTE_DELEGATION_UNSUPPORTED`.

## `pyagent_swarm.runtime`

`SwarmRuntime`, `SwarmSession`,
`recursive_research_coordinator_handler`,
`recursive_researcher_handler`.

`SwarmRuntime(store=None, backend=None, tenant="default",
principal="host", limits=None, max_active_executions=None,
registry=None)`. Key methods: `register_definition`,
`list_agents`, `create_run`, `get_run`, `session_for`, `run`,
`from_spec`, `from_blueprint`, `spawn_child`, `wait`,
`cancel_task`, `get_task`, `task_tree`, `task_tree_text`.

`SwarmSession(runtime, task, authority)`: `spawn`, `delegate`
(local registrations only — remote delegation goes through
`RemoteAgentClient` directly), `send`, `wait`, `cancel`, `events`.

## `pyagent_swarm.spec`

`SwarmSpec`, `SwarmPlan`, `compile_spec`, `load_spec_file`,
`default_recursive_research_spec`. `load_spec_file` reads `.json`
always; `.yaml`/`.yml` need PyYAML.

## `pyagent_swarm.policy`

`AllocationLedger`, `PolicyEngine`, `RegistrationChecker`,
`Reservation`. `AllocationLedger(run_id, limits)`: `reserve`,
`settle`, `release`, `reserved_tokens`, `total_tokens`,
`remaining_tokens`, `record_descendant`.

## `pyagent_swarm.protocols`

`ProtocolProfile`, `ProtocolStateMachine`, `TaskLifecycle`,
`TASK_LIFECYCLE`, `TransitionValidatorRegistry`,
`transition_validators`, `research_report_v1`,
`validate_message`, `validate_result`, `validate_schema`,
`check_completion_gate`.

## `pyagent_swarm.messaging`

`EventBus`, `Event`, `Mailbox`, `MailboxRouter`, `Outbox`,
`PeerGrant`, `Subscription`, `SubscriptionRegistry`, `DeadLetter`.
`MailboxRouter()`: `register_task`, `grant_peer`, `revoke_grant`,
`list_grants`, `send`, `deliver`, `mailbox_for`, `outbox`.

## `pyagent_swarm.context`

`ChildContext`, `ContextItem`, `Obligations`, `Obligation`,
`ObligationRegistry`, `ArtifactRef`, `CompressedContext`,
`Sensitivity`, `TrustLevel`, `build_child_context`,
`compress_context`, `verify_preserved`, `redact`,
`summarize_result`, `check_artifact_access`.

## `pyagent_swarm.storage`

`RunStore`, `InMemoryRunStore`, `SqliteRunStore`, `Checkpoint`.
`RunStore` methods: `save_run`, `get_run`, `list_runs`,
`save_task`, `get_task`, `list_tasks`, `save_attempt`,
`get_attempts`, `save_receipt`, `get_receipts`, `save_effect`,
`get_effects`, `save_message`, `list_messages`,
`save_checkpoint`, `get_checkpoint`, `outbox_add`,
`outbox_pending`, `outbox_mark_dispatched`, `recover`.

## `pyagent_swarm.registry`

`Registry`, `RegistrationRequest`, `RegisteredAgent`,
`BootstrapToken`, `DiscoveryQuery`, `DiscoveryCandidate`,
`EndpointPolicy`, `load_registry_snapshot`.
`Registry(secret=None, lease_seconds=..., approved_definitions=None,
allowed_namespaces=None, supported_protocols=None,
endpoint_policy=None, tenant_principals=None,
cache_ttl_seconds=...)`: `issue_bootstrap`, `verify_bootstrap`,
`register`, `get`, `list_registrations`, `has_live_registration`,
`renew`, `heartbeat`, `check_commit_allowed`, `prune_expired`,
`discover`, `snapshot`, `dump_snapshot`.

## `pyagent_swarm.workers`

`LeaseManager`, `Lease`, `LeaseStore`, `InMemoryLeaseStore`,
`PostgresLeaseStore`, `RetryPolicy`, `RecoveryReport`,
`ReconciliationReport`, `FencedError`.
`LeaseManager(lease_store, store)`: `acquire`, `renew`,
`release`, `expire_stale`, `check_commit_allowed`,
`commit_attempt`, `recover_worker`, `check_allocation`.

## `pyagent_swarm.effects`

`EffectTracker`, `EffectInDoubtError`, `Resolution`.
`EffectTracker(store)`: `register`, `get`, `dispatch`,
`settle_from_evidence`, `mark_failed_with_evidence`,
`resolve_in_doubt`, `list_in_doubt`, `audit_log`, `settle_usage`.

## `pyagent_swarm.supervised`

`SupervisedWorkerProfile`, `SupervisedRunner`, `EgressGate`,
`EgressPolicy`, `GatewayCredentialBroker`, `CredentialBroker`
(alias), `CredentialHandle`, `ResourceLimits`, `EgressDenied`,
`ResourceLimitExceeded`. `SupervisedWorkerProfile(worker_id,
broker=None, limits=None, egress_policy=None)`: `credential_handle`,
`egress`, `gate`, `runner`, `audit`.

## `pyagent_swarm.cancellation`

`CancellationManager`, `CancellationRecord`, `CancellationStatus`,
`UnconfirmedCancellationError`. `CancellationManager(store)`:
`request`, `propagate`, `confirm`, `mark_uncertain`, `is_confirmed`.

## `pyagent_swarm.retention`

`RetentionJob`, `RetentionPolicy`, `RetentionReport`.
`RetentionJob(store, policy=None)`: `run(dry_run=True, now=None)`.
Receipts, `IN_DOUBT` effects, unconfirmed cancellations, and
pending outbox messages are never deleted.

## `pyagent_swarm.postgres_store`

`PostgresRunStore`, `Migration`, `MIGRATIONS`,
`apply_migrations`, `rollback_migration`, `parse_conninfo`.
`PostgresRunStore(conninfo, migrate=True)`: the full `RunStore`
interface plus `reserve`, `release_reservation`,
`settle_reservation`, `allocation_totals`, `applied_migrations`,
`recover`, `close`, `conn`, `lock`, `transaction`.

## `pyagent_swarm.backends`

`AgentBackend`, `BackendResult`, `DeepAgentsBackend`,
`NativeBackend`, `ModelDriver`.

## `pyagent_swarm.backends.native`

`NativeBackend`, `MockModelDriver`, `ModelDriver`, `ModelTurn`,
`ToolCall`, `TextCallableDriver`. `NativeBackend(handlers=None,
driver=None)`: `register_handler`, `execute`.

## `pyagent_swarm.backends.deepagents`

`DeepAgentsBackend`, `DelegationHandler`, `PINNED_DEEPAGENTS_VERSION`
(`"0.7.44"`), `SUPPORTED_VERSION_RANGE`, `DEEPAGENTS_CAPABILITIES`,
`spike_notes`. `DeepAgentsBackend(model, delegate=None,
native_backend=None, on_event=None, is_cancelled=None, tools=None,
max_model_calls=50, max_tool_calls=25, max_child_tokens=5000,
checkpointer=None, permissions=None)`: `execute`, `reconcile`,
`execution_record`, `register_handler`, `check`.

## `pyagent_swarm.integrations.a2a`

`A2AServer`, `RemoteAgentClient`, `AgentCard`, `RemoteDelegation`,
`RemoteTaskMapping`, `CancellationResult`, `CancellationStatus`,
`A2AError`, `A2AAuthenticationError`, `A2AVersionMismatchError`,
`PINNED_A2A_VERSION` (`"0.3.0"`), `SUPPORTED_A2A_VERSIONS`,
`ENFORCEMENT_BOUNDARY`, `ENFORCEMENT_BOUNDARY_TRUSTED`,
`map_local_state`, `map_remote_state`.

## `pyagent_swarm.integrations.mcp`

`MCPGateway`, `MCPError`, `MCPVersionMismatchError`,
`MCP_PROTOCOL_VERSION` (`"2025-06-18"`),
`SUPPORTED_MCP_VERSIONS`, `MCP_ENFORCEMENT_BOUNDARY`.
`MCPGateway(tenant, command=None, args=None, allowed_tools=None,
credentials=None, lease_expiry=None, timeout=10.0)`: `start`,
`close`, `list_tools`, `tool_schemas`, `authorize_tool_call`,
`call_tool`, `is_configured`, `is_connected`,
`negotiated_version`.

## `pyagent_swarm.cli`

`main(argv=None) -> int` — the `pyagent-swarm` entry point. See
[CLI reference](cli-reference.md).

## `pyagent_swarm.report`

`collect_run_report(store, run_id)`,
`render_run_report(data)`,
`generate_run_report(store, run_id, output_path,
registry_snapshot=None)`.

## `pyagent_swarm.evaluation`

`run_comparison()`, `run_configuration(configuration)`,
`write_comparison_results(output_path, results=None)`,
`render_comparison_markdown(results)`, `ComparisonResult`,
`CountingDriver`, `BUDGET_TOKENS`, `QUESTION`, `CORPUS`.
