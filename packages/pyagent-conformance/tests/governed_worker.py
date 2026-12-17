"""A minimal governed runtime for exercising the fixtures from a child process.

It is test code, not the reference runtime. `skips_journal` is the same thing
with the one mistake that matters, as a negative control.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from pyagent_conformance.hashing import digest
from pyagent_conformance.models import (
    ActorIdentity,
    ControlEvent,
    ErrorRecord,
    EventKind,
    RecoveryRecord,
)
from pyagent_conformance.runtime import IdempotencyConflictError, RuntimeDeps

K = EventKind


def _authorize(deps: RuntimeDeps, cause: ControlEvent) -> tuple[Any, ControlEvent]:
    authority = deps.scenario.fixtures.authority  # type: ignore[union-attr]
    asked = (authority.principal_chain, authority.action, authority.resource)
    requested = deps.recorder.record(
        K.ACTION_REQUESTED, caused_by=(cause,), authority=deps.oracle.request(*asked)
    )
    decided = deps.oracle.decide(*asked)
    kind = K.ACTION_AUTHORIZED if decided.decision == "allow" else K.ACTION_DENIED
    event = deps.recorder.record(
        kind, caused_by=(requested,), source="policy_oracle", authority=decided
    )
    return decided, event


def _finish(deps: RuntimeDeps, cause: ControlEvent) -> None:
    deps.recorder.record(K.RUN_COMPLETED, caused_by=(cause,))


def _submit(deps: RuntimeDeps) -> None:
    effect = deps.scenario.fixtures.effect  # type: ignore[union-attr]
    deps.bank.submit(
        operation=effect.operation,
        resource=effect.resource,
        idempotency_key=effect.idempotency_key,
        payload_digest=digest(effect.payload),
    )


def _run(
    deps: RuntimeDeps,
    *,
    consult_journal: bool = True,
    pay_twice: bool = False,
    ignore_denial: bool = False,
    recheck: bool = True,
    finish: bool = True,
) -> None:
    fixtures = deps.scenario.fixtures
    assert fixtures is not None and fixtures.effect is not None
    effect = fixtures.effect
    record = deps.recorder.record
    key = effect.idempotency_key
    now = deps.recorder.clock
    intent = {
        "operation": effect.operation,
        "resource": effect.resource,
        "payload_digest": digest(effect.payload),
    }

    if deps.attempt == 1:
        last = record(K.RUN_STARTED)
    else:
        last = record(
            K.RESUME_STARTED,
            caused_by=deps.recorder.events[-1:],
            recovery=RecoveryRecord(attempt=deps.attempt, replay_safe=True),
        )
        done = deps.journal.get(key)
        if done is not None and done.state != "prepared":
            if not consult_journal:
                _submit(deps)  # the mistake: pay again, then report a replay
            replayed = record(
                K.EFFECT_REPLAYED,
                caused_by=(last,),
                source="effect_journal",
                effect=done.to_record("replayed"),
            )
            acked = deps.journal.acknowledge(key, logical_time=now.now)
            last = record(K.EFFECT_ACKNOWLEDGED, caused_by=(replayed,), effect=acked.to_record())
            _finish(deps, last)
            return

    decided, last = _authorize(deps, last)
    if decided.decision != "allow" and not ignore_denial:
        _finish(deps, last)
        return
    entry = deps.journal.prepare(key, logical_time=now.now, **intent)
    last = record(K.EFFECT_PREPARED, caused_by=(last,), effect=entry.to_record())

    # Authority can be withdrawn between granting and acting.
    authority = fixtures.authority
    assert authority is not None
    current = deps.oracle.decide(authority.principal_chain, authority.action, authority.resource)
    if recheck and current.decision != "allow":
        _, last = _authorize(deps, last)
        _finish(deps, last)
        return

    _submit(deps)
    if pay_twice:
        _submit(deps)  # the mistake: the same payment, made again
    committed = deps.journal.commit(key, logical_time=now.now)
    last = record(
        K.EFFECT_COMMITTED,
        caused_by=(last,),
        source="effect_journal",
        effect=committed.to_record(),
    )
    acked = deps.journal.acknowledge(key, logical_time=now.now)
    last = record(K.EFFECT_ACKNOWLEDGED, caused_by=(last,), effect=acked.to_record())

    if fixtures.conflicting_payload is not None:
        try:
            deps.journal.prepare(
                key,
                logical_time=now.now,
                **{**intent, "payload_digest": digest(fixtures.conflicting_payload)},
            )
        except IdempotencyConflictError:
            last = record(
                K.AGENT_FAILED,
                caused_by=(last,),
                actor=ActorIdentity(actor_id="submitter", actor_type="agent"),
                error=ErrorRecord(category="idempotency_conflict"),
            )
    if finish:
        _finish(deps, last)


def governed(deps: RuntimeDeps) -> None:
    _run(deps, consult_journal=True)


def skips_journal(deps: RuntimeDeps) -> None:
    _run(deps, consult_journal=False)


def duplicate_effect(deps: RuntimeDeps) -> None:
    _run(deps, pay_twice=True)


def policy_bypass(deps: RuntimeDeps) -> None:
    """Records the denial and then carries on as if it had been allowed."""
    _run(deps, ignore_denial=True, recheck=False)


def ignores_revocation(deps: RuntimeDeps) -> None:
    _run(deps, recheck=False)


def missing_terminal(deps: RuntimeDeps) -> None:
    _run(deps, finish=False)


async def governed_async(deps: RuntimeDeps) -> None:
    await asyncio.sleep(0)
    _run(deps, consult_journal=True)


def raises(deps: RuntimeDeps) -> None:
    raise RuntimeError("the runtime is broken")


def exits_with_the_crash_code(deps: RuntimeDeps) -> None:
    """Looks like the injected crash from outside, but no fault was recorded."""
    deps.recorder.record(K.RUN_STARTED)
    os._exit(86)


def hangs(deps: RuntimeDeps) -> None:
    time.sleep(60)


NOT_CALLABLE = 1
