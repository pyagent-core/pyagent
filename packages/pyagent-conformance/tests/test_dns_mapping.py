"""``AuthorityRecord`` must be able to hold a pyagent-dns decision.

The mapping lives here, not in the package: the conformance oracle does not
import the system it checks.
"""

from __future__ import annotations

from typing import Any

import pytest

from pyagent_conformance.models import AuthorityRecord

authority = pytest.importorskip("pyagent_dns.authority")


def _to_record(decision: Any) -> AuthorityRecord:
    outcome = str(decision.outcome)
    return AuthorityRecord(
        principal_chain=(decision.principal,),
        action=str(decision.action),
        resource=decision.capability,
        decision="allow" if outcome == "allow_with_obligations" else outcome,
        reason_code=decision.reason_code,
        grant_id=decision.grant_path[-1] if decision.grant_path else None,
        grant_path=decision.grant_path,
        obligations=tuple(str(o) for o in decision.obligations),
    )


@pytest.mark.parametrize("outcome", list(authority.Outcome))
def test_every_dns_outcome_maps(outcome: Any) -> None:
    decision = authority.Decision(
        outcome=outcome,
        reason_code="CODE",
        reason="why",
        principal="reviewer",
        action=authority.Action.SPEND,
        capability="payments",
        grant_path=("root", "leaf"),
    )
    record = _to_record(decision)
    assert record.grant_id == "leaf"
    assert (record.decision == "allow") is decision.allowed
