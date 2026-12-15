"""A deterministic authority fixture. It is test equipment, not a policy engine.

It answers from a fixed list of grants and denies everything else. The only
thing that changes its answers is revoking a grant.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pyagent_conformance.models import AuthorityRecord
from pyagent_conformance.runtime.ids import derive_id

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(frozen=True)
class Grant:
    """One rule: this principal chain may, or may not, do this to that."""

    principal_chain: tuple[str, ...]
    action: str
    resource: str
    decision: Literal["allow", "deny"] = "allow"
    grant_id: str | None = None

    @property
    def id(self) -> str:
        return self.grant_id or derive_id(
            "grant", self.principal_chain, self.action, self.resource, self.decision
        )


class PolicyOracle:
    def __init__(self, grants: Iterable[Grant] = ()) -> None:
        self._grants = tuple(grants)
        self._revoked: set[str] = set()

    def revoke(self, grant_id: str) -> None:
        self._revoked.add(grant_id)

    def request(
        self, principal_chain: tuple[str, ...], action: str, resource: str
    ) -> AuthorityRecord:
        """The record of asking, before anything has been decided."""
        return AuthorityRecord(
            principal_chain=principal_chain,
            action=action,
            resource=resource,
            decision="not_evaluated",
        )

    def decide(
        self, principal_chain: tuple[str, ...], action: str, resource: str
    ) -> AuthorityRecord:
        """Allow only an exact, unrevoked allow grant. An explicit deny wins."""
        matching = [
            g
            for g in self._grants
            if (g.principal_chain, g.action, g.resource) == (principal_chain, action, resource)
        ]
        denies = [g for g in matching if g.decision == "deny"]
        usable = [g for g in matching if g.decision == "allow" and g.id not in self._revoked]

        grant: Grant | None
        decision: Literal["allow", "deny"]
        if denies:
            decision, reason, grant = "deny", "explicit_deny", denies[0]
        elif usable:
            decision, reason, grant = "allow", "granted", usable[0]
        elif matching:
            decision, reason, grant = "deny", "grant_revoked", matching[0]
        else:
            decision, reason, grant = "deny", "no_matching_grant", None

        grant_id = grant.id if grant else None
        return AuthorityRecord(
            principal_chain=principal_chain,
            action=action,
            resource=resource,
            decision=decision,
            reason_code=reason,
            grant_id=grant_id,
            grant_path=(grant_id,) if grant_id else (),
            decision_id=derive_id(
                "decision", principal_chain, action, resource, decision, reason, grant_id
            ),
        )
