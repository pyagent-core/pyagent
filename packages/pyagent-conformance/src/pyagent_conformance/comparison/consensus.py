"""Level 3: what all the adapters agree on, and where they part."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import TYPE_CHECKING

from pyagent_conformance.models import ConsensusSummary

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from pyagent_conformance.models import AssertionResult, EvidenceBundle, PairwiseComparison


def summarize_consensus(
    bundles: Mapping[str, EvidenceBundle],
    results: Iterable[AssertionResult],
    comparisons: Iterable[PairwiseComparison],
) -> ConsensusSummary:
    by_code: dict[str, list[AssertionResult]] = defaultdict(list)
    for item in results:
        by_code[item.code].append(item)

    failed: dict[str, tuple[str, ...]] = {}
    unsupported: dict[str, tuple[str, ...]] = {}
    for code, items in sorted(by_code.items()):
        if bad := sorted({r.adapter_name for r in items if r.unsupported}):
            unsupported[code] = tuple(bad)
        if bad := sorted(
            {r.adapter_name for r in items if r.status in ("fail", "error") and not r.unsupported}
        ):
            failed[code] = tuple(bad)

    divergences = Counter(d.category for c in comparisons for d in c.divergences)

    reporting: dict[str, set[str]] = defaultdict(set)
    for name, bundle in bundles.items():
        for diagnostic in bundle.compile_diagnostics:
            reporting[diagnostic.code].add(name)
    differences = {
        code: tuple(sorted(names))
        for code, names in sorted(reporting.items())
        if len(names) < len(bundles)
    }

    return ConsensusSummary(
        adapters=tuple(sorted(bundles)),
        passed_by_all=tuple(
            code
            for code, items in sorted(by_code.items())
            if all(r.status == "pass" for r in items)
        ),
        failed=failed,
        unsupported=unsupported,
        divergences=dict(sorted(divergences.items())),
        diagnostic_differences=differences,
        evidence_overhead={name: len(bundles[name].events) for name in sorted(bundles)},
    )
