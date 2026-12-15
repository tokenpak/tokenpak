# SPDX-License-Identifier: Apache-2.0
"""Budget allocation using quadratic importance weighting."""

from dataclasses import dataclass, replace
from math import fsum
from typing import Dict, List, Optional

from tokenpak.core._limits import check_count, check_fraction, check_text


@dataclass
class BudgetBlock:
    """Block metadata for budget allocation."""

    ref: str
    relevance_score: float = 0.5  # 0-1
    recency_score: float = 0.5  # 0-1
    quality_score: float = 1.0  # 0-1
    type_weight: float = 0.5  # 0-1
    slice_id: Optional[str] = None  # For utility-score lookup
    utility_weight: float = 1.0  # Multiplier from citation tracker (score/5.0)

    @property
    def importance(self) -> float:
        """Composite importance score (0-10), modulated by utility weight."""
        check_fraction(self.relevance_score, "relevance_score")
        check_fraction(self.recency_score, "recency_score")
        check_fraction(self.quality_score, "quality_score")
        check_fraction(self.type_weight, "type_weight")
        if (
            isinstance(self.utility_weight, bool)
            or not isinstance(self.utility_weight, (int, float))
            or not 0 <= self.utility_weight < 2**53
        ):
            raise ValueError("utility_weight must be a finite non-negative multiplier.")
        base = (
            0.4 * self.relevance_score
            + 0.2 * self.recency_score
            + 0.2 * self.quality_score
            + 0.2 * self.type_weight
        )
        raw = max(0.0, min(10.0, base * 10))
        # Apply utility multiplier; neutral weight=1.0 leaves score unchanged
        return max(0.0, min(10.0, raw * self.utility_weight))


def quadratic_allocate(
    blocks: List[BudgetBlock],
    total_budget: int,
    floor_ratio: float = 0.03,
    utility_path: Optional[str] = None,
) -> Dict[str, int]:
    """
    Allocate token budget with quadratic weighting + citation utility.

    - Importance is squared to emphasize high-value blocks.
    - Each distinct ref gets a floor (default 3%) when space permits.
    - If utility_path is provided (or blocks carry utility_weight), utility
      scores from citation_tracker modulate each block's importance:
        utility_weight = utility_score / 5.0
        score=5 → neutral (×1.0), score=10 → boost (×2.0), score=0 → suppress (×0.0)
    """
    if not blocks or (type(total_budget) is int and total_budget <= 0):
        return {}

    check_count(total_budget, "total_budget")
    check_fraction(floor_ratio, "floor_ratio")

    # Load a consistent snapshot once per allocation. Never carry another
    # session's citation scores into a caller-owned block.
    utilities = None
    if utility_path is not None and any(b.slice_id for b in blocks):
        from tokenpak.telemetry.citation_tracker import _load_utility

        utilities = _load_utility(utility_path)

    weights: dict[str, float] = {}
    for block in blocks:
        check_text(block.ref, "ref")
        if block.ref in weights:
            raise ValueError(f"Duplicate budget ref {block.ref!r}. Use distinct refs.")
        if block.slice_id is not None:
            check_text(block.slice_id, "slice_id")
        if utilities is not None and block.slice_id:
            entry = utilities.get(block.slice_id) if isinstance(utilities, dict) else None
            score = entry.get("score") if isinstance(entry, dict) else None
            if (
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not 0 <= score <= 10
            ):
                score = 5.0
            block = replace(block, utility_weight=score / 5.0)
        weights[block.ref] = block.importance**2

    count = len(weights)
    floor_tokens = min(int(total_budget * floor_ratio), total_budget // count)
    remaining = total_budget - floor_tokens * count
    total_weight = fsum(weights.values())
    if not total_weight:
        # Equal shares in O(number of blocks), even for a very large budget.
        share, extra = divmod(total_budget, count)
        return {ref: share + int(i < extra) for i, ref in enumerate(weights)}

    allocations: dict[str, int] = {}
    unassigned = remaining
    for ref, weight in weights.items():
        share = min(unassigned, int(weight / total_weight * remaining))
        allocations[ref] = floor_tokens + share
        unassigned -= share

    # Tie-break rounding by importance, then by insertion order.
    if unassigned:
        each, extra = divmod(unassigned, count)
        for i, ref in enumerate(sorted(weights, key=weights.__getitem__, reverse=True)):
            allocations[ref] += each + int(i < extra)
    return allocations


__all__ = ["BudgetBlock", "quadratic_allocate"]
