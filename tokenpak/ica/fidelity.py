# SPDX-License-Identifier: Apache-2.0
"""Multi-arm fidelity and cost-Pareto evaluation harness (stdlib-only).

Evaluates one or more candidate representations (e.g. TokenPak compression, hybrid packs,
or lazy ctx manifests) against a single shared reference (`P_ref`) and repeat (`P_rep`)
baseline using paired project-cluster bootstrap resampling:
- G-a (fidelity): LB(F_cand - F_rep) > -delta_points (default -10.0 pp)
- G-m (content informativeness): LB(F_cand - F_mode) > 0.0 pp
- G-o (graded multi-category overlap, Goal G2): LB(O_cand - O_rep) > -delta_points
  and graded_share >= min_graded_share (default 0.25)
- G-b (integrated full-count cost gate): C_cand / C_ref <= max_cost_ratio
- Privacy leak scanner verifying no sensitive payload window leaked into output artifacts.
"""

from __future__ import annotations

import collections
import hashlib
import math
import random
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .ctp import CTPError


@dataclass(frozen=True)
class ArmDecision:
    """Single item decision emitted by one evaluation arm."""

    item_id: str
    cluster: str
    handoff_type: str
    top: Optional[str]
    probs: Optional[Mapping[str, float]] = None
    tokens: int = 0


@dataclass(frozen=True)
class GateResult:
    """Result for one statistical or cost gate."""

    name: str
    passed: bool
    point: float
    lower_bound: Optional[float]
    upper_bound: Optional[float]
    threshold: float
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "point": round(self.point, 4),
            "lower_bound": round(self.lower_bound, 4) if self.lower_bound is not None else None,
            "upper_bound": round(self.upper_bound, 4) if self.upper_bound is not None else None,
            "threshold": self.threshold,
            "detail": self.detail,
        }


def distribution_overlap(
    p: Optional[Mapping[str, float]], q: Optional[Mapping[str, float]]
) -> Fraction:
    """Total-variation complement overlap O = sum_c min(p[c], q[c]) in [0, 1]."""
    if not p or not q:
        return Fraction(0)
    keys = set(p.keys()) | set(q.keys())
    total = Fraction(0)
    for k in keys:
        pv = Fraction(repr(float(p.get(k, 0.0))))
        qv = Fraction(repr(float(q.get(k, 0.0))))
        total += pv if pv <= qv else qv
    return total


def is_graded(probs: Optional[Mapping[str, float]]) -> bool:
    """Return True if at least two categories carry positive probability mass."""
    if not probs:
        return False
    return sum(1 for v in probs.values() if float(v) > 0.0) >= 2


def _cluster_bootstrap_interval(
    cluster_values: Mapping[str, Sequence[Tuple[Fraction, Fraction]]],
    *,
    draws: int = 2000,
    seed: int = 57001,
    alpha: float = 0.05,
) -> Tuple[float, float]:
    """Paired cluster bootstrap returning `(lower, upper)` on the ratio 100 * sum(num)/sum(den)."""
    clusters = sorted(cluster_values.keys())
    if not clusters:
        raise CTPError("empty_clusters", "no clusters provided for bootstrap")
    sums: List[Tuple[Fraction, Fraction]] = []
    for cl in clusters:
        c_num = sum((n for n, _ in cluster_values[cl]), Fraction(0))
        c_den = sum((d for _, d in cluster_values[cl]), Fraction(0))
        sums.append((c_num, c_den))
    k = len(sums)
    rng = random.Random(seed)
    samples: List[float] = []
    for _ in range(draws):
        num = Fraction(0)
        den = Fraction(0)
        for _ in range(k):
            sn, sd = sums[rng.randrange(k)]
            num += sn
            den += sd
        samples.append(float(Fraction(100) * num / den) if den > 0 else 0.0)
    samples.sort()
    lo_idx = max(0, min(draws - 1, int(math.floor((alpha / 2.0) * draws))))
    hi_idx = max(0, min(draws - 1, draws - 1 - lo_idx))
    return samples[lo_idx], samples[hi_idx]


def evaluate_multi_arm(
    *,
    reference: Sequence[ArmDecision],
    repeat: Sequence[ArmDecision],
    candidates: Mapping[str, Sequence[ArmDecision]],
    draws: int = 2000,
    seed: int = 57001,
    delta_points: float = 10.0,
    min_graded_share: float = 0.25,
    max_cost_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """Score multiple candidate arms against one shared `reference` and `repeat` baseline."""
    ref_map = {d.item_id: d for d in reference if d.top is not None}
    if not ref_map:
        raise CTPError("empty_reference", "reference arm has no valid decisions")
    rep_map = {d.item_id: d for d in repeat}

    # Per-handoff-type majority mode on reference (F_mode baseline for G-m)
    by_type_counts: Dict[str, collections.Counter[str]] = collections.defaultdict(
        collections.Counter
    )
    for d in ref_map.values():
        assert d.top is not None
        by_type_counts[d.handoff_type][d.top] += 1
    type_mode = {ht: cnt.most_common(1)[0][0] for ht, cnt in by_type_counts.items()}

    n_items = len(ref_map)
    rep_hits = sum(1 for iid, r in ref_map.items() if iid in rep_map and rep_map[iid].top == r.top)
    mode_hits = sum(1 for r in ref_map.values() if type_mode[r.handoff_type] == r.top)
    rep_overlap_sum = sum(
        (
            distribution_overlap(rep_map[iid].probs, r.probs) if iid in rep_map else Fraction(0)
            for iid, r in ref_map.items()
        ),
        Fraction(0),
    )
    ref_tokens_total = sum(d.tokens for d in ref_map.values())

    arm_reports: Dict[str, Any] = {}
    for arm_name, arm_decisions in candidates.items():
        cand_map = {d.item_id: d for d in arm_decisions}
        cand_hits = 0
        cand_graded = 0
        cand_overlap_sum = Fraction(0)
        cand_tokens_total = 0

        da_clusters: Dict[str, List[Tuple[Fraction, Fraction]]] = collections.defaultdict(list)
        dm_clusters: Dict[str, List[Tuple[Fraction, Fraction]]] = collections.defaultdict(list)
        do_clusters: Dict[str, List[Tuple[Fraction, Fraction]]] = collections.defaultdict(list)

        for iid, r in ref_map.items():
            c = cand_map.get(iid)
            rep = rep_map.get(iid)
            c_hit = Fraction(1 if (c is not None and c.top == r.top) else 0)
            p_hit = Fraction(1 if (rep is not None and rep.top == r.top) else 0)
            m_hit = Fraction(1 if type_mode[r.handoff_type] == r.top else 0)
            c_ov = distribution_overlap(c.probs if c else None, r.probs)
            p_ov = distribution_overlap(rep.probs if rep else None, r.probs)

            cand_hits += int(c_hit)
            if c is not None and is_graded(c.probs):
                cand_graded += 1
            cand_overlap_sum += c_ov
            if c is not None:
                cand_tokens_total += c.tokens

            da_clusters[r.cluster].append((c_hit - p_hit, Fraction(1)))
            dm_clusters[r.cluster].append((c_hit - m_hit, Fraction(1)))
            do_clusters[r.cluster].append((c_ov - p_ov, Fraction(1)))

        f_cand = 100.0 * cand_hits / n_items
        f_rep = 100.0 * rep_hits / n_items
        f_mode = 100.0 * mode_hits / n_items
        o_cand = float(Fraction(100) * cand_overlap_sum / n_items)
        o_rep = float(Fraction(100) * rep_overlap_sum / n_items)
        graded_share = cand_graded / n_items

        da_lo, da_hi = _cluster_bootstrap_interval(da_clusters, draws=draws, seed=seed)
        dm_lo, dm_hi = _cluster_bootstrap_interval(dm_clusters, draws=draws, seed=seed)
        do_lo, do_hi = _cluster_bootstrap_interval(do_clusters, draws=draws, seed=seed)

        g_a = GateResult("G-a", da_lo > -delta_points, f_cand - f_rep, da_lo, da_hi, -delta_points)
        g_m = GateResult("G-m", dm_lo > 0.0, f_cand - f_mode, dm_lo, dm_hi, 0.0)
        g_o = GateResult(
            "G-o",
            (do_lo > -delta_points) and (graded_share >= min_graded_share),
            o_cand - o_rep,
            do_lo,
            do_hi,
            -delta_points,
            detail=f"graded_share={graded_share:.3f}",
        )

        gates: Dict[str, Any] = {"G-a": g_a.to_dict(), "G-m": g_m.to_dict(), "G-o": g_o.to_dict()}
        cost_ratio = (cand_tokens_total / ref_tokens_total) if ref_tokens_total > 0 else None
        g_b_passed = True
        if max_cost_ratio is not None and cost_ratio is not None:
            g_b_passed = cost_ratio <= max_cost_ratio
            gates["G-b"] = GateResult(
                "G-b",
                g_b_passed,
                cost_ratio,
                None,
                None,
                max_cost_ratio,
                detail=f"cand_tokens={cand_tokens_total}, ref_tokens={ref_tokens_total}",
            ).to_dict()

        arm_reports[arm_name] = {
            "F_cand": round(f_cand, 4),
            "O_cand": round(o_cand, 4),
            "graded_share": round(graded_share, 4),
            "tokens_total": cand_tokens_total,
            "cost_ratio": round(cost_ratio, 4) if cost_ratio is not None else None,
            "gates": gates,
            "verdicts": {
                "G1f": g_a.passed and g_m.passed,
                "G2": g_o.passed,
                "pareto_pass": g_a.passed and g_m.passed and g_b_passed,
            },
        }

    return {
        "items": n_items,
        "clusters": len({d.cluster for d in ref_map.values()}),
        "draws": draws,
        "seed": seed,
        "baseline": {
            "F_rep": round(100.0 * rep_hits / n_items, 4),
            "F_mode": round(100.0 * mode_hits / n_items, 4),
            "O_rep": round(float(Fraction(100) * rep_overlap_sum / n_items), 4),
            "ref_tokens_total": ref_tokens_total,
        },
        "arms": arm_reports,
    }


def scan_no_leak(
    target_paths: Iterable[Path],
    sensitive_blobs: Sequence[bytes],
    *,
    window_bytes: int = 32,
) -> Dict[str, Any]:
    """Scan *target_paths* to verify no middle *window_bytes* slice of any sensitive blob appears."""
    windows: List[Tuple[str, bytes]] = []
    for blob in sensitive_blobs:
        if len(blob) >= window_bytes:
            start = (len(blob) - window_bytes) // 2
            slice_b = blob[start : start + window_bytes]
            windows.append((hashlib.sha256(slice_b).hexdigest()[:12], slice_b))
    leaks: List[Dict[str, str]] = []
    scanned = 0
    for path in target_paths:
        p = Path(path)
        if not p.is_file():
            continue
        scanned += 1
        raw = p.read_bytes()
        for w_id, w_bytes in windows:
            if w_bytes in raw:
                leaks.append({"file": str(p), "window_id": w_id})
    return {
        "scanned_files": scanned,
        "windows_checked": len(windows),
        "leaks": leaks,
        "pass": len(leaks) == 0,
    }
