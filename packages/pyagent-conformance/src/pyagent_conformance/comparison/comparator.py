"""Pairwise equivalence: did two runtimes preserve the same behavior?"""

from __future__ import annotations

from itertools import combinations
from typing import TYPE_CHECKING

from pyagent_conformance.comparison.normalizer import CATEGORY_EVIDENCE, facts
from pyagent_conformance.models import Divergence, PairwiseComparison

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyagent_conformance.models import EvidenceBundle

#: Evidence one side lacks while the other has it: the pair cannot be called equivalent.
UNAVAILABLE = "evidence_unavailable"


def compare_pair(
    left_name: str, left: EvidenceBundle, right_name: str, right: EvidenceBundle
) -> PairwiseComparison:
    """Compare two bundles fact by fact.

    A category neither side could observe is skipped. A category only one side
    could observe is a divergence: an adapter does not become equivalent by
    saying less.
    """
    left_facts, right_facts = facts(left), facts(right)
    divergences: list[Divergence] = []
    reported_gaps: set[str] = set()
    for category, needed in CATEGORY_EVIDENCE.items():
        if needed is not None:
            gaps = {left_name: needed in left.unavailable, right_name: needed in right.unavailable}
            if all(gaps.values()):
                continue
            if any(gaps.values()):
                if needed.value not in reported_gaps:
                    reported_gaps.add(needed.value)
                    missing = sorted(name for name, gap in gaps.items() if gap)
                    divergences.append(
                        Divergence(
                            category=UNAVAILABLE,
                            message=f"{', '.join(missing)} did not provide {needed.value} evidence",
                        )
                    )
                continue
        lf, rf = left_facts[category], right_facts[category]
        for key in sorted(set(lf) | set(rf)):
            if key not in rf or key not in lf:
                side = left_name if key in lf else right_name
                present = lf.get(key) or rf[key]
                divergences.append(
                    Divergence(
                        category=category,
                        message=f"{key!r} appears only for {side}: {present.value!r}",
                        left_event_ids=lf[key].events if key in lf else (),
                        right_event_ids=rf[key].events if key in rf else (),
                    )
                )
            elif lf[key].value != rf[key].value:
                divergences.append(
                    Divergence(
                        category=category,
                        message=(
                            f"{key!r} differs: {left_name} has {lf[key].value!r}, "
                            f"{right_name} has {rf[key].value!r}"
                        ),
                        left_event_ids=lf[key].events,
                        right_event_ids=rf[key].events,
                    )
                )
    return PairwiseComparison(
        left=left_name, right=right_name, equivalent=not divergences, divergences=tuple(divergences)
    )


def behavior_differs(pair: PairwiseComparison) -> bool:
    """Whether the two were seen to behave differently.

    A pair that differs only in what one side could not observe is not
    equivalent either, but nothing shows the behavior itself differed.
    """
    return any(d.category != UNAVAILABLE for d in pair.divergences)


def compare_all(bundles: Mapping[str, EvidenceBundle]) -> tuple[PairwiseComparison, ...]:
    """Every pair of adapters, in name order. Fewer than two adapters yields none."""
    return tuple(
        compare_pair(a, bundles[a], b, bundles[b]) for a, b in combinations(sorted(bundles), 2)
    )
