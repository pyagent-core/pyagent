"""Tests for pyagent_swarm.supervised (Phase 3, plan section 13/14.3).

- a credential never reaches the worker;
- non-allowlisted egress is denied and audited;
- resource limits are enforced.
"""

from __future__ import annotations

import sys

import pytest

from pyagent_swarm.contracts import SwarmError
from pyagent_swarm.supervised import (
    EgressDenied,
    EgressPolicy,
    GatewayCredentialBroker,
    ResourceLimitExceeded,
    ResourceLimits,
    SupervisedRunner,
    SupervisedWorkerProfile,
)

# ---------------------------------------------------------------------------
# Gateway-only credentials
# ---------------------------------------------------------------------------


def test_credential_never_reaches_the_worker() -> None:
    broker = GatewayCredentialBroker()
    handle = broker.register("payment-api", "sk-live-SECRET-VALUE-123")
    # The handle carries no secret material.
    assert "sk-live-SECRET-VALUE-123" not in repr(handle)
    assert "sk-live-SECRET-VALUE-123" not in handle.credential_id
    assert "sk-live-SECRET-VALUE-123" not in handle.name
    # The worker asks the broker to perform the call; the broker
    # injects the credential and scrubs it from the result.
    seen_by_worker: list[str] = []

    def operation(secret: str, payload: dict) -> str:
        assert secret == "sk-live-SECRET-VALUE-123"
        return f"called with {secret}"

    result = broker.invoke(handle, operation, {"amount": 10})
    seen_by_worker.append(result)
    assert "sk-live-SECRET-VALUE-123" not in result
    assert result == "called with [REDACTED]"
    # The broker's audit log names the credential, never its value.
    assert broker.call_log() == [
        {"credential_id": handle.credential_id, "name": "payment-api"}
    ]
    assert all(
        "sk-live-SECRET-VALUE-123" not in str(entry)
        for entry in broker.call_log()
    )


def test_revoked_credential_cannot_be_used() -> None:
    broker = GatewayCredentialBroker()
    handle = broker.register("api", "secret-1")
    broker.revoke(handle)
    with pytest.raises(SwarmError, match="revoked"):
        broker.invoke(handle, lambda secret, payload: "ok")


def test_unknown_credential_cannot_be_used() -> None:
    from pyagent_swarm.supervised import CredentialHandle

    broker = GatewayCredentialBroker()
    handle = CredentialHandle(credential_id="cred_nope", name="nope")
    with pytest.raises(SwarmError, match="unknown credential"):
        broker.invoke(handle, lambda secret, payload: "ok")


# ---------------------------------------------------------------------------
# Egress controls
# ---------------------------------------------------------------------------


def test_non_allowlisted_egress_denied_and_audited() -> None:
    profile = SupervisedWorkerProfile(
        worker_id="worker_1",
        egress_policy=EgressPolicy(
            allowed_hosts=frozenset({"api.example.org", ".trusted.example"})
        ),
    )
    assert profile.egress("https://api.example.org/v1/search") is not None
    assert profile.egress("https://deep.trusted.example/x") is not None
    with pytest.raises(EgressDenied, match="not on the allowlist"):
        profile.egress("https://evil.example.com/steal")
    with pytest.raises(EgressDenied):
        profile.egress("https://example.org/")  # bare host, only .trusted allowed
    audit = profile.audit()
    assert audit["egress_denied"] == [
        "https://evil.example.com/steal",
        "https://example.org/",
    ]
    assert len(audit["egress_allowed"]) == 2


def test_empty_allowlist_denies_everything() -> None:
    profile = SupervisedWorkerProfile(worker_id="worker_1")
    with pytest.raises(EgressDenied):
        profile.egress("https://api.example.org/")


def test_egress_policy_matching_is_case_insensitive() -> None:
    policy = EgressPolicy(allowed_hosts=frozenset({"API.Example.ORG"}))
    assert policy.allows_url("https://api.example.org/x") is True
    assert policy.allows_url("https://other.example.org/x") is False


# ---------------------------------------------------------------------------
# Resource limits
# ---------------------------------------------------------------------------


def test_resource_limits_reject_non_positive_values() -> None:
    with pytest.raises(ValueError):
        ResourceLimits(max_memory_mb=0).validate()
    with pytest.raises(ValueError):
        ResourceLimits(max_cpu_seconds=0).validate()
    with pytest.raises(ValueError):
        ResourceLimits(max_wall_seconds=0).validate()


def test_wall_clock_limit_enforced() -> None:
    runner = SupervisedRunner(
        ResourceLimits(max_memory_mb=512, max_cpu_seconds=60,
                       max_wall_seconds=0.5)
    )
    with pytest.raises(ResourceLimitExceeded, match="wall-clock"):
        runner.run_checked(
            [sys.executable, "-c", "import time; time.sleep(10)"]
        )


def test_memory_limit_enforced() -> None:
    runner = SupervisedRunner(
        ResourceLimits(max_memory_mb=64, max_cpu_seconds=60,
                       max_wall_seconds=30.0)
    )
    with pytest.raises(ResourceLimitExceeded):
        runner.run_checked(
            [sys.executable, "-c", "x = bytearray(512 * 1024 * 1024)"]
        )


def test_command_within_limits_succeeds() -> None:
    runner = SupervisedRunner(ResourceLimits())
    result = runner.run_checked(
        [sys.executable, "-c", "print('hello supervised')"]
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "hello supervised"


def test_nonzero_exit_is_not_a_limit_breach() -> None:
    runner = SupervisedRunner(ResourceLimits())
    with pytest.raises(SwarmError, match="exited 3"):
        runner.run_checked([sys.executable, "-c", "raise SystemExit(3)"])
