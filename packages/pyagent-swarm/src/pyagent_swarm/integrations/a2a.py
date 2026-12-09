"""A2A remote delegation — real JSON-RPC 2.0 client and server (plan §15.1).

Standard library only (``http.server`` / ``urllib``). The pinned A2A
protocol version is ``0.3.0``; anything else is an explicit
:class:`A2AVersionMismatchError`, never a silent fallback.

Trust model (no trust-on-first-use): the shared secret is provisioned
out of band to both deployments. Registration and every JSON-RPC call
are HMAC-SHA256 signed over ``METHOD SP path`` plus the exact request
body; the server verifies the signature before doing anything else.
An unsigned or wrongly signed request is rejected with HTTP 401 and no
registration, task, or subscription is created for it.

What is implemented here:

- Agent Card publication: the server serves a real agent-card document
  at ``/.well-known/agent-card.json`` (and ``/agent-card``); the client
  fetches it and pins the negotiated version from it.
- Authenticated remote registration with a renewable lease.
- Version selection/pinning on every request (header + card).
- Remote task send/subscribe over JSON-RPC 2.0 (``message/send``,
  ``tasks/get``, ``tasks/cancel``, ``tasks/subscribe``).
- Reconnect: the client re-fetches the card, re-registers, and resumes
  subscription from its stored cursor — no event is lost or duplicated.
- Delivery deduplication: the server deduplicates by stable
  ``messageId`` (a resend returns the same remote task without
  re-executing it) and the client deduplicates subscription events by
  stable event id.
- Cancellation reconciliation: a remote cancellation is reported as
  ``confirmed`` (the task is now cancelled), ``pending`` (requested,
  the remote task is still running), or ``uncertain`` (the outcome
  cannot be established — e.g. the task already reached a terminal
  state, or the server lost track of it). A send is never reported as
  confirmed-cancelled when it is not.
- Local/remote identity separation: an explicit mapping table keeps
  local task ids apart from remote task/context ids.
- Enforcement boundary: every remote delegation reports which boundary
  applies — ``local managed execution`` never applies remotely;
  the default is ``external contract-only execution`` and a deployment
  may advertise ``trusted remote extension`` on its card. A remote
  capability claim alone never proves transitive descendant control.

A client constructed without a shared secret (or without a base URL)
is unconfigured and :meth:`RemoteAgentClient.delegate` refuses with
``A2A_UNSUPPORTED``, exactly as the Phase 1 stub did — constructing a
client never connects to anything.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from pyagent_swarm.contracts import (
    A2A_UNSUPPORTED,
    TaskState,
    UnsupportedCapabilityError,
    new_id,
    utcnow,
)

__all__ = [
    "ENFORCEMENT_BOUNDARY",
    "ENFORCEMENT_BOUNDARY_TRUSTED",
    "SUPPORTED_A2A_VERSIONS",
    "A2AAuthenticationError",
    "A2AError",
    "A2AServer",
    "A2AVersionMismatchError",
    "AgentCard",
    "CancellationResult",
    "CancellationStatus",
    "RemoteAgentClient",
    "RemoteDelegation",
    "RemoteTaskMapping",
    "map_local_state",
    "map_remote_state",
]

#: Pinned A2A protocol version (§15.1: pin supported versions).
PINNED_A2A_VERSION = "0.3.0"
SUPPORTED_A2A_VERSIONS: tuple[str, ...] = (PINNED_A2A_VERSION,)

#: Enforcement boundaries (§15.1). Remote work is contract-only by
#: default; a deployment may advertise the trusted-extension boundary
#: on its agent card when a stronger governance arrangement exists.
ENFORCEMENT_BOUNDARY = "external contract-only execution"
ENFORCEMENT_BOUNDARY_TRUSTED = "trusted remote extension"

_LOCAL_TO_REMOTE: dict[TaskState, str] = {
    TaskState.SUCCEEDED: "completed",
    TaskState.FAILED: "failed",
    TaskState.CANCELLED: "canceled",
    TaskState.RUNNING: "working",
    TaskState.PENDING: "submitted",
    TaskState.IN_DOUBT: "unknown",
}

_REMOTE_TO_LOCAL: dict[str, TaskState] = {
    "completed": TaskState.SUCCEEDED,
    "failed": TaskState.FAILED,
    "canceled": TaskState.CANCELLED,
    "cancelled": TaskState.CANCELLED,
    "working": TaskState.RUNNING,
    "submitted": TaskState.PENDING,
    "input-required": TaskState.WAITING,
    "auth-required": TaskState.WAITING,
    "unknown": TaskState.IN_DOUBT,
}

_TERMINAL_REMOTE_STATES = frozenset({"completed", "failed", "canceled", "cancelled", "rejected"})


class A2AError(Exception):
    """Base error for A2A transport / protocol failures."""


class A2AAuthenticationError(A2AError):
    """A request was rejected: missing or invalid HMAC signature."""


class A2AVersionMismatchError(A2AError):
    """The peer speaks an A2A version this deployment does not pin."""

    def __init__(self, remote_version: str, supported: tuple[str, ...]) -> None:
        self.remote_version = remote_version
        self.supported = supported
        super().__init__(
            f"A2A version mismatch: remote speaks {remote_version!r}, "
            f"supported (pinned) versions are {list(supported)}"
        )


class _LeaseRefusedError(A2AError):
    """The server refused a call for want of a live registration."""


def _canonical_json(payload: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, compact separators."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign(secret: bytes, method: str, path: str, body: bytes) -> str:
    """HMAC-SHA256 hex signature over ``METHOD SP path`` + body."""
    message = method.encode("ascii") + b" " + path.encode("ascii") + b"\n" + body
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _as_secret(secret: str | bytes) -> bytes:
    return secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)


# ---------------------------------------------------------------------------
# Agent Card
# ---------------------------------------------------------------------------


@dataclass
class AgentCard:
    """An A2A Agent Card describing one remote agent.

    ``version`` is the agent's own version; ``protocol_version`` is the
    pinned A2A protocol version the agent speaks.
    """

    name: str = ""
    url: str = ""
    version: str = ""
    capabilities: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    protocol_version: str = PINNED_A2A_VERSION
    description: str = ""
    enforcement_boundary: str = ENFORCEMENT_BOUNDARY

    def to_dict(self) -> dict[str, Any]:
        """Serialise the card as served by the server."""
        return {
            "name": self.name,
            "url": self.url,
            "version": self.version,
            "protocolVersion": self.protocol_version,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "skills": list(self.skills),
            "enforcementBoundary": self.enforcement_boundary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentCard:
        """Parse a card document; unknown fields are ignored."""
        return cls(
            name=str(data.get("name", "")),
            url=str(data.get("url", "")),
            version=str(data.get("version", "")),
            capabilities=[str(c) for c in data.get("capabilities", []) or []],
            skills=[str(s) for s in data.get("skills", []) or []],
            protocol_version=str(data.get("protocolVersion", PINNED_A2A_VERSION)),
            description=str(data.get("description", "")),
            enforcement_boundary=str(data.get("enforcementBoundary", ENFORCEMENT_BOUNDARY)),
        )


# ---------------------------------------------------------------------------
# Records: mapping, delegation, cancellation
# ---------------------------------------------------------------------------


@dataclass
class RemoteTaskMapping:
    """One row of the local↔remote identity mapping table (§15.1).

    Local task ids are never sent as remote task ids: the remote side
    mints its own task and context ids, and this table is the only place
    the two namespaces meet.
    """

    local_task_id: str
    remote_task_id: str
    remote_context_id: str
    registration_id: str = ""


@dataclass
class RemoteDelegation:
    """The outcome of one remote delegation, as the caller sees it."""

    local_task_id: str
    remote_task_id: str
    remote_context_id: str
    state: TaskState
    result: dict[str, Any] = field(default_factory=dict[str, Any])
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    enforcement_boundary: str = ENFORCEMENT_BOUNDARY
    registration_id: str = ""


class CancellationStatus:
    """Explicit remote-cancellation outcomes (§15.1).

    ``confirmed`` — the remote task is now in the cancelled state.
    ``pending`` — cancellation was requested and accepted, but the
    remote task is still running; its outcome is not yet known.
    ``uncertain`` — whether the remote work stopped cannot be
    established (e.g. the task already reached a terminal state, or
    the server lost track of it). Never reported as confirmed.
    """

    CONFIRMED = "confirmed"
    PENDING = "pending"
    UNCERTAIN = "uncertain"


@dataclass
class CancellationResult:
    """The reconciled outcome of a remote cancellation request."""

    remote_task_id: str
    status: str  # one of CancellationStatus.*
    detail: str = ""
    state: TaskState | None = None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


#: JSON-RPC error code for a missing, unknown or expired registration.
_LEASE_ERROR = -32003


class _RemoteTaskRecord:
    """Server-side state for one remote task."""

    def __init__(self, task_id: str, context_id: str, message: dict[str, Any]) -> None:
        self.task_id = task_id
        self.context_id = context_id
        self.message = message
        self.state = "submitted"
        self.result: dict[str, Any] = {}
        self.artifacts: list[dict[str, Any]] = []
        self.error: str | None = None
        self.cancel_requested = False
        self.cancel_event = threading.Event()
        self.events: list[dict[str, Any]] = []
        self.cursor = 0
        self.lock = threading.Lock()
        self._record_event("submitted")

    def _record_event(self, state: str) -> dict[str, Any]:
        self.cursor += 1
        event = {
            "eventId": f"evt_{self.task_id}_{self.cursor}",
            "cursor": self.cursor,
            "taskId": self.task_id,
            "state": state,
            "timestamp": utcnow().isoformat(),
        }
        self.events.append(event)
        return event

    def set_state(self, state: str) -> dict[str, Any]:
        with self.lock:
            return self.set_state_locked(state)

    def set_state_locked(self, state: str) -> dict[str, Any]:
        """:meth:`set_state` for a caller already holding ``lock``."""
        self.state = state
        return self._record_event(state)

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self.task_id,
                "contextId": self.context_id,
                "status": {"state": self.state, "timestamp": utcnow().isoformat()},
                "artifacts": list(self.artifacts),
                "history": [self.message],
                "result": dict(self.result),
                "error": self.error,
                "cancelRequested": self.cancel_requested,
            }


class A2AServer:
    """A real A2A server: Agent Card + signed JSON-RPC 2.0 over HTTP.

    ``handler`` is the deployment's remote work function. It receives
    the task input dict and a :class:`threading.Event` that is set when
    a cancellation is requested; it must return a result dict (with
    optional ``artifacts`` — a list of ``{"name", "content",
    "mediaType"}`` dicts — and ``summary``/``sources``). If the handler
    returns while the cancel event is set, the task is recorded as
    cancelled rather than completed, so a cancellation that races
    completion is reconciled from what actually happened.
    """

    def __init__(
        self,
        host: str,
        port: int,
        secret: str | bytes,
        card: AgentCard,
        handler: Callable[[dict[str, Any], threading.Event], dict[str, Any]],
        tenant: str = "default",
        lease_seconds: int = 3600,
    ) -> None:
        self.host = host
        self.port = port
        self._secret = _as_secret(secret)
        self.card = card
        self.handler = handler
        self.tenant = tenant
        self.lease_seconds = lease_seconds
        self._registrations: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, _RemoteTaskRecord] = {}
        self._by_message_id: dict[str, str] = {}
        self._lock = threading.RLock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ------------------------------------------------------

    @property
    def url(self) -> str:
        """Base URL of this server (usable as an AgentCard ``url``)."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> A2AServer:
        """Bind and serve in a background thread; returns ``self``."""
        server = self
        handler_cls = self._make_handler_class()
        httpd = ThreadingHTTPServer((self.host, self.port), handler_cls)
        # The OS may assign a port when ``port=0`` was requested.
        self.port = httpd.server_address[1]
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="pyagent-swarm-a2a", daemon=True
        )
        self._thread.start()
        return server

    def stop(self) -> None:
        """Stop serving. In-flight handler threads are daemon threads."""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> A2AServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- auth -----------------------------------------------------------

    def _verify(self, method: str, path: str, body: bytes, headers: Any) -> None:
        signature = headers.get("X-A2A-Signature", "")
        if not signature or not hmac.compare_digest(
            signature, _sign(self._secret, method, path, body)
        ):
            raise A2AAuthenticationError("missing or invalid HMAC signature — request refused")

    def _check_version(self, headers: Any) -> None:
        version = headers.get("X-A2A-Version", "")
        if version not in SUPPORTED_A2A_VERSIONS:
            raise A2AVersionMismatchError(version or "<missing>", SUPPORTED_A2A_VERSIONS)

    # -- registration ---------------------------------------------------

    def _handle_register(self, body: bytes, headers: Any) -> tuple[int, dict[str, Any]]:
        try:
            self._check_version(headers)
        except A2AVersionMismatchError as exc:
            return 400, {"error": str(exc)}
        try:
            self._verify("POST", "/register", body, headers)
        except A2AAuthenticationError as exc:
            return 401, {"error": str(exc)}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 400, {"error": "invalid JSON body"}
        principal = str(payload.get("principal", ""))
        if not principal:
            return 400, {"error": "registration requires a principal"}
        registration_id = new_id("reg")
        lease_expiry = utcnow().timestamp() + self.lease_seconds
        with self._lock:
            self._registrations[registration_id] = {
                "registrationId": registration_id,
                "principal": principal,
                "tenant": self.tenant,
                "leaseExpiry": lease_expiry,
                "protocolVersion": PINNED_A2A_VERSION,
                "enforcementBoundary": self.card.enforcement_boundary,
            }
        return 200, dict(self._registrations[registration_id])

    # -- JSON-RPC dispatch ----------------------------------------------

    def _handle_rpc(self, body: bytes, headers: Any) -> tuple[int, dict[str, Any]]:
        try:
            self._check_version(headers)
        except A2AVersionMismatchError as exc:
            return 200, self._rpc_error(None, -32002, str(exc))
        try:
            self._verify("POST", "/", body, headers)
        except A2AAuthenticationError as exc:
            return 401, self._rpc_error(None, -32001, str(exc))
        registration_id = headers.get("X-A2A-Registration", "")
        with self._lock:
            registration = self._registrations.get(registration_id)
        if registration is None or utcnow().timestamp() >= registration["leaseExpiry"]:
            return 200, self._rpc_error(
                None, _LEASE_ERROR, "no live registration: register (again) before calling"
            )
        try:
            request = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 200, self._rpc_error(None, -32700, "parse error")
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return 200, self._rpc_error(None, -32600, "invalid request")
        method = str(request.get("method", ""))
        params = request.get("params", {})
        request_id = request.get("id")
        if not isinstance(params, dict):
            return 200, self._rpc_error(request_id, -32602, "params must be an object")
        dispatch = {
            "message/send": self._rpc_send,
            "tasks/get": self._rpc_get,
            "tasks/cancel": self._rpc_cancel,
            "tasks/subscribe": self._rpc_subscribe,
        }
        fn = dispatch.get(method)
        if fn is None:
            return 200, self._rpc_error(request_id, -32601, f"method not found: {method}")
        try:
            result = fn(params)
        except A2AError as exc:
            return 200, self._rpc_error(request_id, -32602, str(exc))
        return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }

    def _rpc_send(self, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict):
            raise A2AError("message/send requires a message object")
        message_id = str(message.get("messageId", ""))
        if not message_id:
            raise A2AError("message/send requires message.messageId")
        with self._lock:
            existing_id = self._by_message_id.get(message_id)
            if existing_id is not None:
                record = self._tasks.get(existing_id)
                if record is not None:
                    # Duplicate delivery: same stable message id, same
                    # remote task, no re-execution (§15.1, §18).
                    return record.to_dict()
            task_id = new_id("rtask")
            context_id = str(message.get("contextId") or new_id("rctx"))
            record = _RemoteTaskRecord(task_id, context_id, message)
            self._tasks[task_id] = record
            self._by_message_id[message_id] = task_id
        threading.Thread(
            target=self._execute_task,
            args=(record,),
            name=f"pyagent-swarm-a2a-{task_id}",
            daemon=True,
        ).start()
        return record.to_dict()

    def _execute_task(self, record: _RemoteTaskRecord) -> None:
        with record.lock:
            # One step, so a cancel cannot confirm between check and start.
            if record.cancel_event.is_set():
                # Cancelled before execution started: never run the handler.
                if record.state == "submitted":
                    record.set_state_locked("canceled")
                return
            record.set_state_locked("working")
        parts = record.message.get("parts") or []
        text = " ".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        task_input = {"text": text, "message": record.message}
        try:
            result = self.handler(task_input, record.cancel_event)
        except Exception as exc:  # handler failure is a failed task, not a crash
            record.error = str(exc) or exc.__class__.__name__
            record.set_state("failed")
            return
        if record.cancel_event.is_set():
            # Cancel raced completion: the work was asked to stop, so the
            # recorded outcome is cancelled, not completed.
            record.set_state("canceled")
            return
        if not isinstance(result, dict):
            result = {"output": result}
        record.result = {k: v for k, v in result.items() if k != "artifacts"}
        artifacts = result.get("artifacts")
        if isinstance(artifacts, list):
            record.artifacts = [a for a in artifacts if isinstance(a, dict)]
        record.set_state("completed")

    def _rpc_get(self, params: dict[str, Any]) -> dict[str, Any]:
        record = self._tasks.get(str(params.get("id", "")))
        if record is None:
            raise A2AError(f"unknown remote task {params.get('id')!r}")
        return record.to_dict()

    def _rpc_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = str(params.get("id", ""))
        record = self._tasks.get(task_id)
        if record is None:
            return {
                "id": task_id,
                "status": {"state": "unknown"},
                "cancellation": {
                    "status": CancellationStatus.UNCERTAIN,
                    "detail": "remote task is unknown to this server",
                },
            }
        with record.lock:
            state = record.state
            if state in ("canceled", "cancelled"):
                return {
                    "id": task_id,
                    "status": {"state": state},
                    "cancellation": {
                        "status": CancellationStatus.CONFIRMED,
                        "detail": "remote task is already cancelled",
                    },
                }
            if state in _TERMINAL_REMOTE_STATES:
                # Terminal in a non-cancelled state: the work already
                # finished, so whether it "stopped" cannot be claimed.
                return {
                    "id": task_id,
                    "status": {"state": state},
                    "cancellation": {
                        "status": CancellationStatus.UNCERTAIN,
                        "detail": f"remote task already terminal ({state}); "
                        "cancellation cannot be established",
                    },
                }
            if record.cancel_requested:
                return {
                    "id": task_id,
                    "status": {"state": state},
                    "cancellation": {
                        "status": CancellationStatus.PENDING,
                        "detail": "cancellation already requested; remote task still running",
                    },
                }
            record.cancel_requested = True
            record.cancel_event.set()
            record._record_event(state)
            # A queued task that has not started working yet can be
            # confirmed immediately; a working one stays pending until the
            # handler observes the cancel event and the record settles.
            if state == "submitted":
                record.set_state_locked("canceled")
                return {
                    "id": task_id,
                    "status": {"state": "canceled"},
                    "cancellation": {
                        "status": CancellationStatus.CONFIRMED,
                        "detail": "remote task cancelled before execution started",
                    },
                }
        return {
            "id": task_id,
            "status": {"state": state},
            "cancellation": {
                "status": CancellationStatus.PENDING,
                "detail": "cancellation requested; remote task still running",
            },
        }

    def _rpc_subscribe(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = str(params.get("id", ""))
        record = self._tasks.get(task_id)
        if record is None:
            raise A2AError(f"unknown remote task {task_id!r}")
        try:
            after = int(params.get("afterCursor", 0))
        except (TypeError, ValueError):
            after = 0
        with record.lock:
            events = [e for e in record.events if e["cursor"] > after]
            cursor = record.cursor
        return {"id": task_id, "events": events, "cursor": cursor}

    # -- HTTP plumbing ---------------------------------------------------

    def _make_handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = _canonical_json(payload)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path in ("/.well-known/agent-card.json", "/agent-card"):
                    self._send_json(200, server.card.to_dict())
                    return
                self._send_json(404, {"error": f"not found: {parsed.path}"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length > 0 else b""
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/register":
                    status, payload = server._handle_register(body, self.headers)
                    self._send_json(status, payload)
                    return
                if parsed.path in ("/", "/a2a"):
                    status, payload = server._handle_rpc(body, self.headers)
                    self._send_json(status, payload)
                    return
                self._send_json(404, {"error": f"not found: {parsed.path}"})

        return Handler


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class RemoteAgentClient:
    """Client for one remote agent, identified by its Agent Card.

    Constructing the client only stores the card and tenant; it does
    NOT connect. Pass ``secret`` (the out-of-band shared secret) and a
    ``base_url`` (defaults to the card's ``url``) to enable real
    delegation; without them :meth:`delegate` refuses with
    ``A2A_UNSUPPORTED``, as the Phase 1 stub did.

    Local task ids are kept separate from remote task/context ids in
    :attr:`mappings`; :meth:`delegate` records one mapping per
    delegation and never reuses a local id remotely.
    """

    enforcement_boundary: str = ENFORCEMENT_BOUNDARY

    def __init__(
        self,
        card: AgentCard,
        tenant: str,
        secret: str | bytes | None = None,
        base_url: str | None = None,
        timeout: float = 10.0,
        enforcement_boundary: str | None = None,
    ) -> None:
        self.card = card
        self.tenant = tenant
        self._secret = _as_secret(secret) if secret is not None else None
        self.base_url = (base_url or card.url or "").rstrip("/")
        self.timeout = timeout
        if enforcement_boundary is not None:
            self.enforcement_boundary = enforcement_boundary
        elif card.enforcement_boundary:
            self.enforcement_boundary = card.enforcement_boundary
        self.registration_id: str | None = None
        self.lease_expiry: float | None = None
        self._principal = "host"
        self.pinned_version: str | None = None
        self.mappings: dict[str, RemoteTaskMapping] = {}
        self._by_remote: dict[str, str] = {}
        self._delegations: dict[str, RemoteDelegation] = {}
        self._seen_events: dict[str, set[str]] = {}
        self._cursors: dict[str, int] = {}
        self._request_id = 0
        self._lock = threading.Lock()

    # -- configuration --------------------------------------------------

    @property
    def is_configured(self) -> bool:
        """True when a secret and a base URL are both present."""
        return self._secret is not None and bool(self.base_url)

    def _require_configured(self) -> bytes:
        if self._secret is None or not self.base_url:
            raise UnsupportedCapabilityError(
                diagnostic_code=A2A_UNSUPPORTED,
                capability="remote_delegation",
                message="remote delegation is not enabled — no A2A version pinned "
                "and no shared secret / remote URL configured",
            )
        return self._secret

    # -- HTTP plumbing ---------------------------------------------------

    def _http(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        signed: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        secret = self._require_configured()
        assert self.base_url  # guarded by _require_configured
        url = self.base_url + path
        data = body if body is not None else b""
        headers = {
            "Content-Type": "application/json",
            "X-A2A-Version": PINNED_A2A_VERSION,
        }
        if signed:
            headers["X-A2A-Signature"] = _sign(secret, method, path, data)
        if self.registration_id:
            headers["X-A2A-Registration"] = self.registration_id
        request = urllib.request.Request(
            url, data=data if method == "POST" else None, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise A2AError(f"invalid JSON response from {url}: {exc}") from exc
        if not isinstance(payload, dict):
            raise A2AError(f"unexpected response from {url}: {payload!r}")
        if status == 401:
            raise A2AAuthenticationError("remote rejected the request signature (HTTP 401)")
        return status, payload

    # -- discovery / registration ----------------------------------------

    def fetch_agent_card(self) -> AgentCard:
        """Fetch and pin the remote Agent Card (unsigned discovery doc)."""
        secret = self._require_configured()
        assert self.base_url
        del secret
        url = self.base_url + "/.well-known/agent-card.json"
        request = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise A2AError(f"agent card fetch failed (HTTP {exc.code})") from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise A2AError(f"agent card is not valid JSON: {exc}") from exc
        card = AgentCard.from_dict(payload)
        if card.protocol_version not in SUPPORTED_A2A_VERSIONS:
            raise A2AVersionMismatchError(card.protocol_version, SUPPORTED_A2A_VERSIONS)
        self.card = card
        self.pinned_version = card.protocol_version
        self.enforcement_boundary = card.enforcement_boundary
        return card

    def register(self, principal: str = "host") -> dict[str, Any]:
        """Register with the remote deployment (HMAC-signed).

        The shared secret must already be provisioned out of band;
        registration never creates trust from an unsigned first contact.
        """
        self._require_configured()
        self._principal = principal
        body = _canonical_json({"principal": principal, "tenant": self.tenant})
        status, payload = self._http("POST", "/register", body)
        if status != 200:
            raise A2AError(f"registration failed (HTTP {status}): {payload}")
        self.registration_id = str(payload.get("registrationId", ""))
        expiry = payload.get("leaseExpiry")
        self.lease_expiry = float(expiry) if expiry is not None else None
        version = str(payload.get("protocolVersion", ""))
        if version and version not in SUPPORTED_A2A_VERSIONS:
            raise A2AVersionMismatchError(version, SUPPORTED_A2A_VERSIONS)
        self.pinned_version = version or PINNED_A2A_VERSION
        return payload

    def reconnect(self) -> bool:
        """Resume after a dropped connection / server restart.

        Re-fetches the Agent Card (re-pinning the version), re-registers,
        and keeps every stored subscription cursor, so a resumed
        subscription neither loses nor duplicates events. Returns True
        when the remote is reachable and the version still pins.
        """
        self.fetch_agent_card()
        self.register()
        return True

    # -- JSON-RPC --------------------------------------------------------

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        expired = self.lease_expiry is not None and utcnow().timestamp() >= self.lease_expiry
        if self.registration_id is None or expired:
            self.register(self._principal)
        try:
            return self._rpc_once(method, params)
        except _LeaseRefusedError:
            # Refused before dispatch (restart or clock skew), so safe to resend.
            self.register(self._principal)
            return self._rpc_once(method, params)

    def _rpc_once(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._request_id += 1
            request_id = self._request_id
        body = _canonical_json(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        _status, payload = self._http("POST", "/", body)
        error = payload.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            message = str(error.get("message", ""))
            if code == -32001:
                raise A2AAuthenticationError(message)
            if code == _LEASE_ERROR:
                raise _LeaseRefusedError(message)
            if code == -32002 and "version" in message.lower():
                raise A2AVersionMismatchError("<remote>", SUPPORTED_A2A_VERSIONS)
            raise A2AError(f"JSON-RPC error {code}: {message}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise A2AError(f"unexpected JSON-RPC result: {payload!r}")
        return result

    # -- delegation -------------------------------------------------------

    def delegate(
        self,
        task_payload: dict[str, Any],
        local_task_id: str | None = None,
        idempotency_key: str | None = None,
        message_id: str | None = None,
    ) -> RemoteDelegation:
        """Delegate one task to the remote agent and return its record.

        ``task_payload`` is the task input (e.g. ``{"question": ...}``).
        The stable ``messageId`` (derived from ``idempotency_key`` when
        given) is the deduplication key: resending the same logical
        delegation returns the same remote task without re-executing it
        — a send is never assumed idempotent, it is deduplicated by id.
        """
        secret = self._require_configured()
        del secret
        if self.registration_id is None:
            self.register()
        if self.pinned_version is None:
            self.fetch_agent_card()
        local_id = local_task_id or new_id("task")
        key = idempotency_key or message_id
        stable_message_id = key or new_id("msg")
        with self._lock:
            cached = self._delegations.get(key) if key is not None else None
            if cached is not None and cached.state in (
                TaskState.SUCCEEDED,
                TaskState.FAILED,
                TaskState.CANCELLED,
                TaskState.TIMED_OUT,
            ):
                return cached
            if local_id in self.mappings:
                mapping = self.mappings[local_id]
                existing = self._delegations.get(mapping.remote_task_id)
                if existing is not None and existing.state in (
                    TaskState.SUCCEEDED,
                    TaskState.FAILED,
                    TaskState.CANCELLED,
                    TaskState.TIMED_OUT,
                ):
                    return existing
        if cached is not None:
            # A non-terminal cached delegation may belong to a server
            # that has since restarted and lost the task: reconcile by
            # asking the remote side. If it no longer knows the task,
            # drop the stale record and re-send below under the same
            # stable message id (the new server deduplicates by it).
            try:
                remote = self.get_remote_task(cached.remote_task_id)
                state = map_remote_state(str(remote.get("status", {}).get("state", "")))
                if state in (
                    TaskState.SUCCEEDED,
                    TaskState.FAILED,
                    TaskState.CANCELLED,
                    TaskState.TIMED_OUT,
                ):
                    return self.wait_for(cached.remote_task_id, timeout=0.1)
                return cached
            except Exception:  # any transport/remote failure
                # means the remote side can no longer account for the
                # task: drop the stale record and re-send below under
                # the same stable message id and the same local id.
                local_id = cached.local_task_id
                with self._lock:
                    if key is not None:
                        self._delegations.pop(key, None)
                    self._delegations.pop(cached.remote_task_id, None)
                    self.mappings.pop(local_id, None)
                    self._by_remote.pop(cached.remote_task_id, None)
        text = ""
        if isinstance(task_payload, dict):
            text = str(task_payload.get("question", task_payload.get("text", "")))
        message = {
            "messageId": stable_message_id,
            "role": "user",
            "parts": [{"kind": "text", "text": text}],
            "taskPayload": dict(task_payload),
        }
        result = self._rpc("message/send", {"message": message})
        remote_task_id = str(result.get("id", ""))
        remote_context_id = str(result.get("contextId", ""))
        mapping = RemoteTaskMapping(
            local_task_id=local_id,
            remote_task_id=remote_task_id,
            remote_context_id=remote_context_id,
            registration_id=self.registration_id or "",
        )
        delegation = RemoteDelegation(
            local_task_id=local_id,
            remote_task_id=remote_task_id,
            remote_context_id=remote_context_id,
            state=map_remote_state(str(result.get("status", {}).get("state", ""))),
            result=dict(result.get("result", {})),
            artifacts=list(result.get("artifacts", [])),
            enforcement_boundary=self.enforcement_boundary,
            registration_id=self.registration_id or "",
        )
        with self._lock:
            self.mappings[local_id] = mapping
            self._by_remote[remote_task_id] = local_id
            if key is not None:
                self._delegations[key] = delegation
            self._delegations[remote_task_id] = delegation
        return delegation

    def get_remote_task(self, remote_task_id: str) -> dict[str, Any]:
        """Fetch the remote task record for ``remote_task_id``."""
        self._require_configured()
        return self._rpc("tasks/get", {"id": remote_task_id})

    def wait_for(
        self, remote_task_id: str, timeout: float = 30.0, poll_interval: float = 0.05
    ) -> RemoteDelegation:
        """Poll ``tasks/get`` until the remote task is terminal."""
        self._require_configured()
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while True:
            last = self.get_remote_task(remote_task_id)
            state = str(last.get("status", {}).get("state", ""))
            if state in _TERMINAL_REMOTE_STATES:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_interval)
        local_id = self._by_remote.get(remote_task_id, "")
        delegation = RemoteDelegation(
            local_task_id=local_id,
            remote_task_id=remote_task_id,
            remote_context_id=str(last.get("contextId", "")),
            state=map_remote_state(str(last.get("status", {}).get("state", ""))),
            result=dict(last.get("result", {})),
            artifacts=list(last.get("artifacts", [])),
            enforcement_boundary=self.enforcement_boundary,
            registration_id=self.registration_id or "",
        )
        with self._lock:
            self._delegations[remote_task_id] = delegation
        return delegation

    def subscribe(
        self, remote_task_id: str, poll_interval: float = 0.05, timeout: float = 30.0
    ) -> list[dict[str, Any]]:
        """Collect state-update events for a remote task, deduplicated.

        Resumes from the stored cursor for this task, so reconnecting
        and re-subscribing neither loses events nor replays them.
        Returns the new (not previously seen) events, in cursor order.
        """
        self._require_configured()
        after = self._cursors.get(remote_task_id, 0)
        seen = self._seen_events.setdefault(remote_task_id, set())
        deadline = time.monotonic() + timeout
        collected: list[dict[str, Any]] = []
        while True:
            result = self._rpc("tasks/subscribe", {"id": remote_task_id, "afterCursor": after})
            for event in result.get("events", []):
                event_id = str(event.get("eventId", ""))
                if event_id and event_id in seen:
                    continue
                if event_id:
                    seen.add(event_id)
                collected.append(event)
            after = int(result.get("cursor", after))
            self._cursors[remote_task_id] = after
            state = self.get_remote_task(remote_task_id)
            if str(state.get("status", {}).get("state", "")) in _TERMINAL_REMOTE_STATES:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_interval)
        return collected

    def cancel(self, remote_task_id: str) -> CancellationResult:
        """Request remote cancellation; the result is reconciled, not assumed.

        Returns a :class:`CancellationResult` whose ``status`` is
        ``confirmed``, ``pending``, or ``uncertain`` — never ``confirmed``
        unless the remote task is actually in the cancelled state.
        """
        self._require_configured()
        result = self._rpc("tasks/cancel", {"id": remote_task_id})
        cancellation = result.get("cancellation", {})
        status = str(cancellation.get("status", CancellationStatus.UNCERTAIN))
        if status not in (
            CancellationStatus.CONFIRMED,
            CancellationStatus.PENDING,
            CancellationStatus.UNCERTAIN,
        ):
            status = CancellationStatus.UNCERTAIN
        state = map_remote_state(str(result.get("status", {}).get("state", "")))
        return CancellationResult(
            remote_task_id=remote_task_id,
            status=status,
            detail=str(cancellation.get("detail", "")),
            state=state,
        )

    # -- state mapping (unchanged from the Phase 1 stub) -----------------

    @staticmethod
    def map_local_state(state: TaskState) -> str:
        """Map a local :class:`TaskState` to its A2A task-state string."""
        return _LOCAL_TO_REMOTE.get(state, "unknown")

    @staticmethod
    def map_remote_state(remote: str) -> TaskState:
        """Map an A2A task-state string back to a local :class:`TaskState`.

        Unknown remote states map to ``IN_DOUBT``: an unrecognised
        remote outcome must never be read as success or failure.
        """
        return _REMOTE_TO_LOCAL.get(remote.strip().lower(), TaskState.IN_DOUBT)


def map_local_state(state: TaskState) -> str:
    """Map a local :class:`TaskState` to its A2A task-state string."""
    return RemoteAgentClient.map_local_state(state)


def map_remote_state(remote: str) -> TaskState:
    """Map an A2A task-state string back to a local :class:`TaskState`."""
    return RemoteAgentClient.map_remote_state(remote)
