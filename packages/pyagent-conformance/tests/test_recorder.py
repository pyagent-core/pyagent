from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from pyagent_conformance.models import EventKind, FaultRecord
from pyagent_conformance.runtime import (
    EvidenceLogError,
    EvidenceRecorder,
    LogicalClock,
    derive_id,
    effect_id_for,
    read_log,
    run_id_for,
)

if TYPE_CHECKING:
    from pathlib import Path

K = EventKind


def recorder(path: Path | None = None, **kwargs: Any) -> EvidenceRecorder:
    return EvidenceRecorder(path, scenario_id="demo", adapter_name="test", **kwargs)


def test_events_are_numbered_and_linked() -> None:
    log = recorder()
    first = log.record(K.RUN_STARTED)
    second = log.record(K.RUN_COMPLETED, caused_by=(first,))
    assert [(e.event_id, e.sequence, e.logical_time) for e in log.events] == [
        ("ev-000000", 0, 0),
        ("ev-000001", 1, 1),
    ]
    assert second.caused_by == (first.event_id,)
    assert second.run == log.run and log.run.run_id == run_id_for("demo", "test")


def test_an_event_is_on_disk_before_anyone_reacts(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = recorder(path)
    seen: list[list[str]] = []
    log.subscribe(lambda _: seen.append([e.event_id for e in read_log(path)]))
    log.record(K.RUN_STARTED)
    log.record(K.RUN_COMPLETED)
    assert seen == [["ev-000000"], ["ev-000000", "ev-000001"]]


def test_a_listener_that_raises_leaves_the_event_stored(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = recorder(path)

    def explode(_: Any) -> None:
        raise RuntimeError("boom")

    log.subscribe(explode)
    with pytest.raises(RuntimeError, match="boom"):
        log.record(K.RUN_STARTED)
    assert len(read_log(path)) == 1


def test_bad_events_are_not_stored(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = recorder(path)
    with pytest.raises(ValueError, match="never recorded"):
        log.record(K.RUN_STARTED, caused_by=("ev-999999",))
    with pytest.raises(ValidationError):
        log.record(K.RUN_FAILED)  # needs an error
    assert log.events == () and read_log(path) == [] and log.clock.now == 0


def test_a_restart_continues_the_log(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    first = recorder(path)
    first.record(K.RUN_STARTED)
    first.clock.advance(5)
    first.record(K.RUN_COMPLETED)

    second = recorder(path, attempt=2)
    resumed = second.record(K.RUN_COMPLETED, caused_by=("ev-000001",))
    assert (resumed.sequence, resumed.logical_time, resumed.run.attempt) == (2, 7, 2)
    assert len(read_log(path)) == 3


def test_faults_cause_everything_recorded_after_them(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = recorder(path)
    start = log.record(K.RUN_STARTED)
    fault = log.record(
        K.FAULT_INJECTED, caused_by=(start,), fault=FaultRecord(fault_id="f", action="raise")
    )
    after = log.record(K.RUN_COMPLETED, caused_by=(start,))
    assert after.caused_by == (start.event_id, fault.event_id)
    # The link survives a restart, and is not listed twice.
    again = recorder(path, attempt=2).record(K.RUN_COMPLETED, caused_by=(fault,))
    assert again.caused_by == (fault.event_id,)


def test_a_torn_last_line_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    recorder(path).record(K.RUN_STARTED)
    with path.open("ab") as handle:
        handle.write(b'{"event_id": "ev-0000')
    assert len(read_log(path)) == 1
    log = recorder(path)
    log.record(K.RUN_COMPLETED)
    assert [e.event_id for e in read_log(path)] == ["ev-000000", "ev-000001"]


@pytest.mark.parametrize("line", [b"not json\n", b'{"kind": "run.started"}\n'])
def test_damage_is_not_silently_skipped(line: bytes, tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    recorder(path).record(K.RUN_STARTED)
    with path.open("ab") as handle:
        handle.write(line)
    with pytest.raises(EvidenceLogError, match="line 2"):
        read_log(path)


def test_another_runs_log_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    recorder(path).record(K.RUN_STARTED)
    with pytest.raises(EvidenceLogError, match="another run"):
        EvidenceRecorder(path, scenario_id="other", adapter_name="test")


def test_missing_and_empty_logs(tmp_path: Path) -> None:
    assert read_log(tmp_path / "absent") == []
    (tmp_path / "empty").touch()
    assert recorder(tmp_path / "empty").events == ()


def test_concurrent_recording_stays_consistent(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = recorder(path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: log.record(K.RUN_STARTED), range(64)))
    stored = read_log(path)
    assert [e.sequence for e in stored] == list(range(64))
    assert len({e.event_id for e in stored}) == 64


def test_lines_are_plain_json(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    recorder(path).record(K.RUN_STARTED, source="external_system", derived=True, reference="r")
    stored = json.loads(path.read_text())
    assert stored["evidence"] == {"source": "external_system", "reference": "r", "derived": True}


def test_logical_clock() -> None:
    clock = LogicalClock()
    assert [clock.tick(), clock.tick(), clock.now] == [0, 1, 2]
    clock.advance(3)
    assert clock.tick() == 5
    with pytest.raises(ValueError):
        clock.advance(-1)
    with pytest.raises(ValueError):
        LogicalClock(-1)


def test_derived_ids_are_stable_and_distinct() -> None:
    assert derive_id("x", "a", 1) == derive_id("x", "a", 1) != derive_id("x", "a", 2)
    assert effect_id_for("k").startswith("effect-") and effect_id_for("k") != effect_id_for("j")


class TestRunIndex:
    def test_the_first_run_keeps_its_id_and_later_runs_get_their_own(self) -> None:
        from pyagent_conformance.runtime import run_id_for

        assert run_id_for("s", "a") == run_id_for("s", "a", 1)
        ids = {run_id_for("s", "a", n) for n in range(1, 5)}
        assert len(ids) == 4

    def test_begin_run_starts_a_new_run_in_the_same_log(self) -> None:
        recorder = EvidenceRecorder(scenario_id="s", adapter_name="a")
        first = recorder.record(EventKind.RUN_STARTED)
        second_run = recorder.begin_run(2)
        second = recorder.record(EventKind.RUN_STARTED)
        assert first.run.run_id != second.run.run_id == second_run.run_id
        assert (first.event_id, second.event_id) == ("ev-000000", "ev-000001")
        assert second.run.attempt == 1
