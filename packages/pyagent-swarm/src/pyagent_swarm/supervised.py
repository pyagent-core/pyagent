"""Supervised worker profile: brokered credentials, limits, egress.

Implements plan section 13 / section 14.3 (supervised execution):
a supervised worker runs with

- **gateway-only credentials** — credentials live in the
  :class:`GatewayCredentialBroker` and are never handed to the
  worker. The worker holds only an opaque
  :class:`CredentialHandle` (a random token id); when it needs a
  credentialed call it asks the broker to perform the call, and the
  broker injects the credential itself. The worker's memory,
  environment, and audit trail never contain a secret value.
- **resource limits** — :class:`ResourceLimits` (max memory, max CPU
  seconds, max wall-clock seconds) enforced by
  :class:`SupervisedRunner` on a real subprocess: ``RLIMIT_AS`` and
  ``RLIMIT_CPU`` via ``preexec_fn`` plus a wall-clock timeout that
  kills the process group. A limit breach is reported as
  :class:`ResourceLimitExceeded`, never as a silent success.
- **egress controls** — :class:`EgressPolicy` is an allowlist of
  hostnames (exact matches and ``.suffix`` wildcards). Every egress
  attempt goes through :meth:`EgressGate.check`; a non-allowlisted
  destination is denied and written to the audit log.

:class:`SupervisedWorkerProfile` bundles the three controls plus
the audit log, so a deployment constructs one profile per worker
and the worker cannot bypass any of them. Standard library only.
Python 3.11+.
"""

from __future__ import annotations

import contextlib
import os
import resource
import secrets
import signal
import subprocess
import sys
import threading
import urllib.parse
import warnings
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .contracts import SwarmError

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "CredentialBroker",
    "CredentialHandle",
    "EgressDenied",
    "EgressGate",
    "EgressPolicy",
    "GatewayCredentialBroker",
    "ResourceLimitExceeded",
    "ResourceLimits",
    "SupervisedRunner",
    "SupervisedWorkerProfile",
]


class EgressDenied(SwarmError):  # noqa: N818 — name follows the plan wording
    """An egress attempt to a non-allowlisted destination was denied."""


class ResourceLimitExceeded(SwarmError):  # noqa: N818 — name follows the plan wording
    """A supervised worker exceeded its resource limits."""


# ---------------------------------------------------------------------------
# Gateway-only credentials
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CredentialHandle:
    """Opaque reference to a brokered credential.

    Carries only a random id and a human-readable name. It contains
    no secret material: presenting it to anything but the broker
    that issued it is useless, and revoking it at the broker
    invalidates every copy.
    """

    credential_id: str
    name: str


class GatewayCredentialBroker:
    """Holds credentials at the gateway; workers never see them.

    A credential is registered under a name with a value the broker
    keeps in memory (in a real deployment the value comes from the
    deployment secret store, never from a worker). The worker
    receives a :class:`CredentialHandle` and asks the broker to
    perform a credentialed call:
    ``broker.invoke(handle, operation, payload)``. The broker looks
    up the secret, calls the supplied ``operation`` callable with
    ``(secret, payload)``, and returns the result — the secret
    never crosses the broker/worker boundary. Results are scrubbed
    of the secret value before they are returned.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._revoked: set[str] = set()
        self._calls: list[dict[str, str]] = []

    def register(self, name: str, secret: str) -> CredentialHandle:
        """Register a credential; return its handle (no secret in it)."""
        if not name or not secret:
            raise ValueError("credential name and secret must be non-empty")
        credential_id = f"cred_{secrets.token_hex(12)}"
        with self._lock:
            self._secrets[credential_id] = secret
            self._names[credential_id] = name
        return CredentialHandle(credential_id=credential_id, name=name)

    def revoke(self, handle: CredentialHandle) -> None:
        """Revoke a credential: later invokes fail, secrets are dropped."""
        with self._lock:
            self._revoked.add(handle.credential_id)
            self._secrets.pop(handle.credential_id, None)

    def invoke(
        self,
        handle: CredentialHandle,
        operation: Callable[[str, dict[str, Any]], Any],
        payload: dict[str, Any] | None = None,
    ) -> Any:
        """Perform a credentialed call on the worker's behalf.

        ``operation`` receives ``(secret, payload)`` and its return
        value is scrubbed of the secret before it is handed back.
        The broker records the call (handle id, name, time) in its
        audit log — never the secret.
        """
        payload = dict(payload or {})
        with self._lock:
            if handle.credential_id in self._revoked:
                raise SwarmError(f"credential {handle.name} has been revoked")
            secret = self._secrets.get(handle.credential_id)
            if secret is None:
                raise SwarmError(f"unknown credential {handle.name}")
            self._calls.append({"credential_id": handle.credential_id, "name": handle.name})
        try:
            result = operation(secret, payload)
        except Exception as exc:
            if secret and secret in f"{exc} {exc!r}":
                # ``from None``: the original traceback would carry the secret.
                message = str(exc).replace(secret, "[REDACTED]")
                raise SwarmError(f"credentialed call {handle.name} failed: {message}") from None
            raise
        return _redact(result, secret)

    def call_log(self) -> list[dict[str, str]]:
        """Brokered calls made, in order (ids and names only)."""
        with self._lock:
            return [dict(entry) for entry in self._calls]


# Backwards-friendly alias used by the runbook and docs.
CredentialBroker = GatewayCredentialBroker


def _redact(value: Any, secret: str) -> Any:
    """Remove ``secret`` from ``value`` at any depth.

    Containers are rebuilt. Any other object whose ``repr`` shows the
    secret is replaced whole.
    """
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, (bytes, bytearray)):
        return type(value)(value.replace(secret.encode(), b"[REDACTED]"))
    if isinstance(value, dict):
        return {_redact(k, secret): _redact(v, secret) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_redact(item, secret) for item in value]
        for kind in (list, tuple, set, frozenset):
            if isinstance(value, kind):
                return kind(items)
    return "[REDACTED]" if secret in repr(value) else value


# Host variables a worker may see. Everything else, secrets included, stays out.
_WORKER_ENV_KEYS = ("PATH", "LANG", "LC_ALL")


# ---------------------------------------------------------------------------
# Resource limits
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourceLimits:
    """Enforced limits for one supervised worker process."""

    max_memory_mb: int = 512
    max_cpu_seconds: int = 60
    max_wall_seconds: float = 300.0

    def validate(self) -> None:
        """Raise ``ValueError`` for a non-positive limit."""
        if self.max_memory_mb <= 0:
            raise ValueError("max_memory_mb must be positive")
        if self.max_cpu_seconds <= 0:
            raise ValueError("max_cpu_seconds must be positive")
        if self.max_wall_seconds <= 0:
            raise ValueError("max_wall_seconds must be positive")


class SupervisedRunner:
    """Runs worker commands under real resource limits.

    :meth:`run_command` starts ``argv`` as a subprocess in its own
    process group, with only ``PATH``/``LANG``/``LC_ALL`` from the host
    environment, ``RLIMIT_AS`` (max memory; not enforced on macOS) and
    ``RLIMIT_CPU`` (max CPU seconds) set in the child before exec, and a
    wall-clock timeout. On timeout or on a limit breach the process group is
    killed and :class:`ResourceLimitExceeded` is raised; the
    command's captured output is attached to the exception. A
    non-zero exit that is not a limit breach raises
    :class:`SwarmError` with the exit code and output.
    """

    def __init__(self, limits: ResourceLimits) -> None:
        limits.validate()
        self.limits = limits

    def _preexec(self) -> None:
        if sys.platform != "darwin":  # macOS rejects RLIMIT_AS
            resource.setrlimit(
                resource.RLIMIT_AS,
                (self.limits.max_memory_mb * 1024 * 1024, resource.RLIM_INFINITY),
            )
        resource.setrlimit(
            resource.RLIMIT_CPU,
            (self.limits.max_cpu_seconds, resource.RLIM_INFINITY),
        )

    def run_command(
        self, argv: list[str], *, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run ``argv`` under the limits; return the completed process."""
        if sys.platform == "darwin":
            warnings.warn("max_memory_mb is not enforced on macOS", RuntimeWarning, stacklevel=2)
        with subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={key: os.environ[key] for key in _WORKER_ENV_KEYS if key in os.environ},
            start_new_session=True,
            preexec_fn=self._preexec,
        ) as process:
            try:
                stdout, stderr = process.communicate(
                    input_text, timeout=self.limits.max_wall_seconds
                )
            except BaseException as exc:
                # The whole group, so grandchildren do not outlive the limit.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise ResourceLimitExceeded(
                        f"worker exceeded wall-clock limit of {self.limits.max_wall_seconds}s"
                    ) from exc
                raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    def run_checked(
        self, argv: list[str], *, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run ``argv``; raise unless it exits 0 within the limits.

        A negative return code means the child died on a signal:
        ``SIGXCPU`` (24) is a CPU-limit breach, ``SIGKILL`` (9)
        after a memory blow-out is a memory-limit breach; both raise
        :class:`ResourceLimitExceeded`. Any other non-zero exit
        raises :class:`SwarmError`.
        """
        result = self.run_command(argv, input_text=input_text)
        if result.returncode == 0:
            return result
        if result.returncode in (-signal.SIGXCPU, -signal.SIGKILL):
            raise ResourceLimitExceeded(
                f"worker killed by signal {-result.returncode} "
                f"(resource limit); stdout={result.stdout!r} "
                f"stderr={result.stderr!r}"
            )
        if "MemoryError" in result.stderr:
            # RLIMIT_AS makes the interpreter fail allocations with
            # MemoryError (exit 1) instead of being SIGKILLed: the
            # allocation itself is the limit breach.
            raise ResourceLimitExceeded(
                f"worker exceeded memory limit of "
                f"{self.limits.max_memory_mb}MB; stderr={result.stderr!r}"
            )
        raise SwarmError(
            f"worker command exited {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


# ---------------------------------------------------------------------------
# Egress controls
# ---------------------------------------------------------------------------


@dataclass
class EgressPolicy:
    """Allowlist of hosts a supervised worker may reach.

    Entries are hostnames; an entry starting with ``.`` matches
    that domain and all its subdomains (``.example.org`` allows
    ``api.example.org`` but not ``example.org`` itself — list the
    bare host too when it is needed). Matching is case-insensitive.
    An empty allowlist denies everything.
    """

    allowed_hosts: frozenset[str] = frozenset()

    def allows_host(self, host: str) -> bool:
        """True when ``host`` is on the allowlist."""
        host = host.strip().lower().rstrip(".")
        for entry in self.allowed_hosts:
            entry = entry.strip().lower().rstrip(".")
            if entry.startswith("."):
                if host.endswith(entry):
                    return True
            elif host == entry:
                return True
        return False

    def allows_url(self, url: str) -> bool:
        """True when the URL's host is on the allowlist."""
        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except ValueError:
            return False
        return self.allows_host(host)


class EgressGate:
    """Enforces an :class:`EgressPolicy` and audits every denial."""

    def __init__(self, policy: EgressPolicy) -> None:
        self.policy = policy
        self._lock = threading.RLock()
        self._denied: list[str] = []
        self._allowed: list[str] = []

    def check(self, url: str) -> str:
        """Allow ``url`` or raise :class:`EgressDenied` and audit it.

        Returns the URL unchanged when allowed, so callers can
        write ``gate.check(url)`` inline before fetching.
        """
        with self._lock:
            if self.policy.allows_url(url):
                self._allowed.append(url)
                return url
            self._denied.append(url)
        raise EgressDenied(
            f"egress to {url} denied: host is not on the allowlist "
            f"({sorted(self.policy.allowed_hosts)})"
        )

    def denied(self) -> list[str]:
        """Denied URLs, in order (the audit trail)."""
        with self._lock:
            return list(self._denied)

    def allowed(self) -> list[str]:
        """Allowed URLs, in order."""
        with self._lock:
            return list(self._allowed)


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


@dataclass
class SupervisedWorkerProfile:
    """One supervised worker's complete control profile.

    Bundles the broker, the resource limits, and the egress gate so
    a deployment constructs one profile and the worker cannot
    bypass any control. :meth:`audit` returns the combined audit
    trail: brokered calls, allowed egress, and denied egress.
    """

    worker_id: str
    broker: GatewayCredentialBroker = field(default_factory=GatewayCredentialBroker)
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    egress_policy: EgressPolicy = field(default_factory=EgressPolicy)
    _gate: EgressGate | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.limits.validate()
        self._gate = EgressGate(self.egress_policy)

    @property
    def gate(self) -> EgressGate:
        """The egress gate for this profile (created in ``__post_init__``)."""
        assert self._gate is not None
        return self._gate

    @property
    def runner(self) -> SupervisedRunner:
        """A runner enforcing this profile's resource limits."""
        return SupervisedRunner(self.limits)

    def credential_handle(self, name: str, secret: str) -> CredentialHandle:
        """Register a credential with the broker; return its handle."""
        return self.broker.register(name, secret)

    def egress(self, url: str) -> str:
        """Check ``url`` against the egress allowlist (raises if denied)."""
        return self.gate.check(url)

    def audit(self) -> dict[str, list[Any]]:
        """Combined audit trail: broker calls, allowed, denied egress."""
        return {
            "broker_calls": self.broker.call_log(),
            "egress_allowed": self.gate.allowed(),
            "egress_denied": self.gate.denied(),
        }
