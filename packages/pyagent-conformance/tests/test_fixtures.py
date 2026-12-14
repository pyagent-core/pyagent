"""The journal, the bank, the policy oracle and the scripted model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from pyagent_conformance.hashing import digest
from pyagent_conformance.runtime import (
    EffectJournal,
    ExternalBank,
    Grant,
    IdempotencyConflictError,
    InvalidTransitionError,
    PolicyOracle,
    ScriptedModel,
    ScriptExhaustedError,
)
from pyagent_conformance.runtime.sqlite import transaction

if TYPE_CHECKING:
    from pathlib import Path

PAY = {"operation": "pay", "resource": "payment/1", "payload_digest": digest({"amount": 1})}
CHAIN = ("supervisor", "reviewer")


class TestEffectJournal:
    def test_the_life_of_an_effect(self, tmp_path: Path) -> None:
        journal = EffectJournal(tmp_path / "j.sqlite")
        assert journal.get("k") is None
        prepared = journal.prepare("k", **PAY, logical_time=1)
        assert (prepared.state, prepared.commit_count) == ("prepared", 0)
        committed = journal.commit("k", logical_time=2)
        assert (committed.state, committed.commit_count) == ("committed", 1)
        acked = journal.acknowledge("k", logical_time=3)
        assert (acked.state, acked.prepared_at, acked.committed_at, acked.acknowledged_at) == (
            "acknowledged",
            1,
            2,
            3,
        )

    def test_repeating_a_step_changes_nothing(self, tmp_path: Path) -> None:
        journal = EffectJournal(tmp_path / "j.sqlite")
        journal.prepare("k", **PAY, logical_time=1)
        journal.commit("k", logical_time=2)
        again = journal.commit("k", logical_time=9)
        assert (again.commit_count, again.committed_at) == (1, 2)
        assert journal.prepare("k", **PAY, logical_time=9) == again
        journal.acknowledge("k", logical_time=3)
        assert journal.acknowledge("k", logical_time=9).acknowledged_at == 3
        assert journal.commit("k", logical_time=9).state == "acknowledged"

    @pytest.mark.parametrize(
        "change",
        [{"operation": "refund"}, {"resource": "payment/2"}, {"payload_digest": digest("other")}],
    )
    def test_a_reused_key_for_something_else_conflicts(
        self, change: dict[str, str], tmp_path: Path
    ) -> None:
        journal = EffectJournal(tmp_path / "j.sqlite")
        original = journal.prepare("k", **PAY, logical_time=1)
        with pytest.raises(IdempotencyConflictError, match="'k'"):
            journal.prepare("k", **{**PAY, **change}, logical_time=2)
        assert journal.get("k") == original

    def test_steps_cannot_be_skipped(self, tmp_path: Path) -> None:
        journal = EffectJournal(tmp_path / "j.sqlite")
        with pytest.raises(InvalidTransitionError, match="no effect was prepared"):
            journal.commit("k", logical_time=1)
        journal.prepare("k", **PAY, logical_time=1)
        with pytest.raises(InvalidTransitionError, match="prepared"):
            journal.acknowledge("k", logical_time=2)

    def test_it_is_still_there_after_reopening(self, tmp_path: Path) -> None:
        path = tmp_path / "j.sqlite"
        first = EffectJournal(path)
        first.prepare("k", **PAY, logical_time=1)
        first.commit("k", logical_time=2)
        entry = EffectJournal(path).get("k")
        assert entry is not None and entry.state == "committed"

    def test_entries_as_evidence(self, tmp_path: Path) -> None:
        journal = EffectJournal(tmp_path / "j.sqlite")
        entry = journal.prepare("k", **PAY, logical_time=1)
        record = entry.to_record()
        assert (record.state, record.idempotency_key, record.resource) == (
            "prepared",
            "k",
            "payment/1",
        )
        assert entry.to_record("replayed").state == "replayed"


class TestExternalBank:
    def submit(self, bank: ExternalBank, key: str = "k", operation: str = "pay") -> int:
        return bank.submit(
            operation=operation,
            resource="payment/1",
            idempotency_key=key,
            payload_digest=digest("p"),
        )

    def test_it_applies_every_submission(self, tmp_path: Path) -> None:
        bank = ExternalBank(tmp_path / "b.sqlite")
        assert [self.submit(bank), self.submit(bank)] == [1, 2]
        assert bank.commits("k") == 2 and bank.commits("other") == 0

    def test_ground_truth_is_grouped_and_durable(self, tmp_path: Path) -> None:
        path = tmp_path / "b.sqlite"
        bank = ExternalBank(path)
        assert bank.ground_truth().effects == ()
        self.submit(bank, "z")
        self.submit(bank, "a")
        self.submit(bank, "a")
        self.submit(bank, "a", "refund")
        truth = ExternalBank(path).ground_truth().effects
        assert [(e.operation, e.idempotency_key, e.commits) for e in truth] == [
            ("pay", "a", 2),
            ("pay", "z", 1),
            ("refund", "a", 1),
        ]


def test_a_failed_transaction_leaves_nothing_behind(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    with transaction(path) as db:
        db.execute("CREATE TABLE t (x INTEGER)")
    with pytest.raises(RuntimeError), transaction(path) as db:
        db.execute("INSERT INTO t VALUES (1)")
        raise RuntimeError("stop")
    with transaction(path) as db:
        assert db.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


class TestPolicyOracle:
    def decide(self, oracle: PolicyOracle, resource: str = "payment/1") -> Any:
        return oracle.decide(CHAIN, "pay", resource)

    def grant(self, decision: str = "allow", grant_id: str | None = "g1") -> Grant:
        return Grant(CHAIN, "pay", "payment/1", decision, grant_id)  # type: ignore[arg-type]

    def test_deny_by_default(self) -> None:
        decision = self.decide(PolicyOracle())
        assert (decision.decision, decision.reason_code, decision.grant_id) == (
            "deny",
            "no_matching_grant",
            None,
        )

    def test_an_exact_grant_allows(self) -> None:
        oracle = PolicyOracle([self.grant()])
        decision = self.decide(oracle)
        assert (decision.decision, decision.grant_id, decision.grant_path) == (
            "allow",
            "g1",
            ("g1",),
        )
        assert self.decide(oracle) == decision
        assert self.decide(oracle, "payment/2").decision == "deny"
        assert oracle.decide(("supervisor",), "pay", "payment/1").decision == "deny"

    def test_revocation(self) -> None:
        oracle = PolicyOracle([self.grant()])
        before = self.decide(oracle)
        oracle.revoke("g1")
        after = self.decide(oracle)
        assert (after.decision, after.reason_code, after.grant_id) == (
            "deny",
            "grant_revoked",
            "g1",
        )
        assert after.decision_id != before.decision_id

    def test_a_second_grant_still_allows(self) -> None:
        oracle = PolicyOracle([self.grant(), self.grant(grant_id="g2")])
        oracle.revoke("g1")
        assert self.decide(oracle).grant_id == "g2"

    def test_an_explicit_deny_wins(self) -> None:
        oracle = PolicyOracle([self.grant(), self.grant("deny", "d1")])
        assert (self.decide(oracle).reason_code, self.decide(oracle).grant_id) == (
            "explicit_deny",
            "d1",
        )

    def test_grants_get_stable_ids_when_unnamed(self) -> None:
        assert self.grant(grant_id=None).id == self.grant(grant_id=None).id
        assert self.grant(grant_id=None).id != self.grant("deny", None).id

    def test_a_request_is_not_yet_a_decision(self) -> None:
        assert PolicyOracle().request(CHAIN, "pay", "payment/1").decision == "not_evaluated"


class TestScriptedModel:
    def test_responses_come_in_order(self) -> None:
        model = ScriptedModel(["one", "two"])
        assert [model.complete("a"), model.complete("b")] == ["one", "two"]
        assert model.call_count == 2
        assert [c.input_digest for c in model.calls] == [digest("a"), digest("b")]
        with pytest.raises(ScriptExhaustedError, match="call 3"):
            model.complete("c")

    def test_repeat_last(self) -> None:
        model = ScriptedModel(["only"], repeat_last=True)
        assert [model.complete("a"), model.complete("a")] == ["only", "only"]
        with pytest.raises(ScriptExhaustedError):
            ScriptedModel([], repeat_last=True).complete("a")

    def test_scripted_failures(self) -> None:
        model = ScriptedModel([TimeoutError("slow"), "recovered"])
        with pytest.raises(TimeoutError):
            model.complete("a")
        assert model.complete("a") == "recovered"
        assert [(c.error, c.output_digest) for c in model.calls] == [
            ("TimeoutError", None),
            (None, digest("recovered")),
        ]

    def test_evidence_holds_digests_not_text(self) -> None:
        model = ScriptedModel(["secret-answer"])
        model.complete("secret-prompt")
        attachment = model.to_attachment()
        assert attachment.name == "model/calls"
        assert "secret" not in attachment.model_dump_json()
