"""Finding the probe for a runtime.

A runtime may ship its own probe by registering a ``RuntimeProbe`` subclass in
the ``pyagent_conformance.probes`` entry-point group, under the adapter's name.
Without one, ``GenericProbe`` observes it through the blueprint boundary.
"""

from __future__ import annotations

import logging
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

from pyagent_blueprint.adapter import AdapterRegistry

from pyagent_conformance.probes.generic import GenericProbe

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyagent_conformance.probes.base import RuntimeProbe
    from pyagent_conformance.probes.generic import AdapterFactory

PROBE_GROUP = "pyagent_conformance.probes"

logger = logging.getLogger(__name__)


def discover_probe_classes() -> dict[str, type[GenericProbe]]:
    """Every installed probe class, by adapter name.

    A probe that cannot be imported, or is not a ``GenericProbe`` subclass, is
    skipped: one broken plugin must not hide the others.
    """
    found: dict[str, type[GenericProbe]] = {}
    for entry in entry_points(group=PROBE_GROUP):
        try:
            loaded = entry.load()
        except ImportError as exc:
            logger.debug("probe %r could not be loaded: %s", entry.name, exc)
            continue
        if isinstance(loaded, type) and issubclass(loaded, GenericProbe):
            found[entry.name] = loaded
        else:
            logger.warning("probe %r is not a GenericProbe subclass; ignored", entry.name)
    return found


def discover_governed_runtimes() -> dict[str, str]:
    """Every installed governed-effect runtime, as ``module:function`` targets by name.

    A runtime that cannot be imported, such as one whose framework is not
    installed, is left out. The target is run in a child process, never here.
    """
    from pyagent_conformance.governed import GOVERNED_GROUP

    found: dict[str, str] = {}
    for entry in entry_points(group=GOVERNED_GROUP):
        try:
            if not callable(entry.load()):
                raise TypeError("not callable")
        except (ImportError, TypeError) as exc:
            logger.debug("governed runtime %r could not be loaded: %s", entry.name, exc)
            continue
        found[entry.name] = entry.value
    return found


def installed_adapter_names() -> list[str]:
    """Names of every adapter that can be loaded here."""
    return sorted(AdapterRegistry.discover())


def probe_for(
    adapter_name: str, *, factories: Mapping[str, AdapterFactory] | None = None
) -> RuntimeProbe:
    """The probe for ``adapter_name``: its own if it registered one, else the generic one."""
    factory = (factories or {}).get(adapter_name)
    cls = discover_probe_classes().get(adapter_name, GenericProbe)
    return cls(adapter_name, factory)
