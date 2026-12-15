"""Finding probes: plugins by entry point, and the generic probe as the fallback."""

from __future__ import annotations

from typing import Any

import fakes
import pytest

from pyagent_conformance.probes import (
    PROBE_GROUP,
    GenericProbe,
    discover_probe_classes,
    installed_adapter_names,
    probe_for,
)


class CustomProbe(GenericProbe):
    """A runtime that ships its own way of being observed."""


class _EntryPoint:
    def __init__(self, name: str, target: Any = None, error: Exception | None = None) -> None:
        self.name, self._target, self._error = name, target, error

    def load(self) -> Any:
        if self._error:
            raise self._error
        return self._target


@pytest.fixture
def entry_points(monkeypatch: pytest.MonkeyPatch) -> Any:
    registered: list[_EntryPoint] = []

    def fake(*, group: str) -> list[_EntryPoint]:
        assert group == PROBE_GROUP
        return registered

    monkeypatch.setattr("pyagent_conformance.probes.registry.entry_points", fake)
    return registered


def test_no_plugins_means_no_classes(entry_points: Any) -> None:
    assert discover_probe_classes() == {}


def test_a_registered_probe_is_found_by_adapter_name(entry_points: Any) -> None:
    entry_points.append(_EntryPoint("eventful", CustomProbe))
    assert discover_probe_classes() == {"eventful": CustomProbe}


def test_a_broken_plugin_does_not_hide_the_others(entry_points: Any) -> None:
    entry_points += [
        _EntryPoint("broken", error=ImportError("missing optional dependency")),
        _EntryPoint("wrong", object),
        _EntryPoint("not_a_class", "text"),
        _EntryPoint("good", CustomProbe),
    ]
    assert discover_probe_classes() == {"good": CustomProbe}


def test_a_registered_probe_is_preferred(entry_points: Any) -> None:
    entry_points.append(_EntryPoint("eventful", CustomProbe))
    probe = probe_for("eventful", factories={"eventful": fakes.Eventful})
    assert type(probe) is CustomProbe
    assert probe.adapter_name == "eventful"
    assert isinstance(probe.adapter(), fakes.Eventful)


def test_the_generic_probe_is_the_fallback(entry_points: Any) -> None:
    probe = probe_for("quiet", factories={"quiet": fakes.Quiet})
    assert type(probe) is GenericProbe


def test_reference_adapters_are_installed() -> None:
    assert {"single_agent", "sequential_chain", "simple_loop", "state_machine"} <= set(
        installed_adapter_names()
    )
