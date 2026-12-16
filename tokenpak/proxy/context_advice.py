"""Offline comparisons for explicitly supplied counters. No provider, history or route access."""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from fractions import Fraction
from functools import lru_cache
from typing import Any

from tokenpak.services.optimization.verified_context import digest, parse_json, recover, view
from tokenpak.tip.handoff_evidence import verify_handoff

# Offline context entry point shared by CLI and embedding callers. No
# dependency on a running proxy or a configured provider.
__all__ = ["compare_paths", "forecast", "parse_json", "recover", "verify_handoff", "view"]


def _count(value: Any, *, positive: bool = False) -> int:
    if type(value) is not int or not int(positive) <= value <= 10**15:
        raise ValueError("invalid counter")
    return value


def _rate(value: Any) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("expected fraction in [0,1]")
    return float(value)


def compare_paths(
    *,
    system: int,
    history: int,
    seed: int,
    turns: int,
    resume_hit: float,
    seed_hit: float,
    later_hit: float,
    read_weight: float,
    preparation: int,
    recovery: int,
    verified: bool = False,
) -> dict[str, Any]:
    """Compare differing input prefixes in fresh-input equivalents.

    Include all common system text in both first-hit fractions. Additional
    output (e.g. summary generation) needs converting at the caller's rate.
    Common future appends cancel under equal subsequent hit assumptions.
    """
    for n in (system, history, preparation, recovery):
        _count(n)
    _count(seed, positive=True)
    if _count(turns, positive=True) > 10000 or type(verified) is not bool:
        raise ValueError("invalid horizon or verification")
    weight = _rate(read_weight)

    def cost(tokens: int, hit: float) -> float:
        return tokens * (1 - _rate(hit) * (1 - weight))

    warm, cold = system + history, system + seed + recovery
    start = cost(warm, resume_hit) - cost(cold, seed_hit) - preparation
    step = cost(warm - cold, later_hit)
    delta = start + (turns - 1) * step
    # Stress the first cache read in both directions. This is a sensitivity
    # interval, not a confidence level. Keep the same later hit fraction.
    floor = cost(warm, 1) - cold - preparation + (turns - 1) * step
    ceiling = warm - cost(cold, 1) - preparation + (turns - 1) * step
    # Also stress the common later hit fraction. The more expensive
    # prefix benefits more from caching, so the lower endpoint can flip.
    gap = warm - cold
    # At read weight 1 the difference is just the prefix size difference
    # over the horizon minus preparation. Vary only the price of reads.
    read_gap = warm * resume_hit - cold * seed_hit + (turns - 1) * gap * later_hit
    crossover = 1 - (turns * gap - preparation) / read_gap if read_gap else None
    if crossover is not None and 0 <= crossover <= 1:
        read_condition = "above" if read_gap > 0 else "below"
    else:
        crossover = None
        read_condition = "always" if delta > 0 else "never"
    # Compare in integer units so an exact tie at the crossover never
    # produces a tiny positive floating point saving and a false flag.
    numerator, denominator = Fraction(str(weight)).as_integer_ratio()
    initial = warm * numerator - (cold + preparation) * denominator
    increment = min(gap * denominator, gap * numerator)
    worst = (initial + (turns - 1) * increment) / denominator
    first_robust = None
    if increment > 0:
        crossing = 1 if initial > 0 else 2 + (-initial // increment)
        if crossing <= 10000:
            first_robust = crossing
    best = warm - cost(cold, 1) - preparation + (turns - 1) * max(gap, gap * weight)
    if not verified:
        reason = "unverified_evidence"
    elif worst > 0:
        reason = "favorable_across_cache_range"
    elif best <= 0:
        reason = "no_projected_benefit"
    else:
        reason = "cache_sensitive"
    breakeven = next((k for k in range(1, turns + 1) if start + (k - 1) * step > 0), None)
    return {
        "mode": "advise",
        "unit": "fresh_input_equivalent",
        "recommendation": "consider_handoff" if verified and worst > 0 else "continue",
        "reason": reason,
        "cache_range": [round(worst, 4), round(best, 4)],
        "break_even_read_weight": crossover,
        "projected_benefit_at_weight": read_condition,
        "first_hit_sensitive": floor <= 0 < ceiling,
        "first_hit_range": [round(floor, 4), round(ceiling, 4)],
        "verified": verified,
        "turns": turns,
        "first_favorable_turn": breakeven,
        "first_favorable_across_cache_range": first_robust,
        "resume": round(cost(warm, resume_hit) + (turns - 1) * cost(warm, later_hit), 4),
        "handoff": round(
            preparation + cost(cold, seed_hit) + (turns - 1) * cost(cold, later_hit), 4
        ),
        "projected_savings": round(delta, 4),
    }


def _task(row: dict[str, Any], *, completed: bool) -> list[int]:
    for key in ("model", "effort", "role", "session"):
        if not isinstance(row[key], str) or not row[key].strip():
            raise ValueError("missing cohort")
    start = _count(row["start"])
    if completed and _count(row["end"]) < start:
        raise ValueError("invalid time range")
    calls = row["calls"]
    if not isinstance(calls, list) or not calls:
        raise ValueError("missing calls")
    return [_count(x, positive=True) for x in calls]


def _check_session_aliases(identities: set[tuple[str, int]]) -> None:
    """Reject evidence that represents one peer under two different IDs."""
    sessions = {session for session, _ in identities}
    if any(len(s) == 64 for s in sessions) and any(digest(s) in sessions for s in sessions):
        raise ValueError("mixed raw and exported session IDs")


def _same_session(session: str):
    """Compare raw IDs and the SHA-256 IDs emitted by context history."""
    exported = digest(session)

    @lru_cache(maxsize=128)
    def matches(other: str) -> bool:
        return other in (session, exported) or (len(session) == 64 and digest(other) == session)

    return matches


def forecast(current: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
    """Predict total raw tokens conditional on another call being needed.

    Use completed tasks still active after k calls. The current session and
    tasks overlapping the start time can never supply evidence. Sort by
    prefix features alone. Outcomes must never decide a similarity tie.
    """
    from tokenpak.proxy import session_forecast_calibration as calibration

    calls = _task(current, completed=False)
    if "end" in current or not isinstance(history, list):
        raise ValueError("expected an ongoing task and a history array")
    k = len(calls)
    spent = sum(calls)
    recent = sum(calls[-3:])
    matches = []
    remaining_history = []
    seen = set()
    cohort = []
    own = _same_session(current["session"])
    for row in history:
        prior = _task(row, completed=True)
        if (
            row["end"] >= current["start"]
            or own(row["session"])
            or any(row[f] != current[f] for f in ("model", "effort"))
        ):
            continue
        identity = (row["session"], row["start"])
        if identity in seen:
            raise ValueError("duplicate task")
        seen.add(identity)
        cohort.append(
            calibration.HistorySession(
                row["model"],
                row["effort"],
                datetime.fromtimestamp(row["end"] / 1000, tz=timezone.utc),
                tuple(prior),
            )
        )
        if len(prior) <= k:
            continue
        used = sum(prior[:k])
        distance = (
            abs(math.log(used / spent))
            + 0.4 * abs(math.log(prior[k - 1] / calls[-1]))
            + 0.8 * (row["role"] != current["role"])
        )
        remaining = sum(prior[k:])
        remaining_history.append(remaining)
        scale = spent / used
        pace = recent / sum(prior[max(0, k - 3) : k])
        matches.append(
            (distance, spent + remaining * scale, spent + remaining * math.sqrt(scale * pace))
        )
    _check_session_aliases(seen)
    sample = sorted(matches, key=lambda item: item[0])[:25]
    result: dict[str, Any] = {
        "mode": "advise",
        "unit": "raw_tokens",
        "spent": spent,
        "eligible": len(matches),
        "neighbors": len(sample),
        "completed": len(seen),
    }
    if k > calibration.KMAX:
        return {**result, "status": "outside_replay_window"}
    if len(sample) < 12 or len(seen) < 20:
        return {**result, "status": "insufficient_history"}
    # A baseline for judging the scale-adjusted estimates. Keep the
    # remainder visible so a large amount already spent cannot mask error.
    typical = math.ceil(statistics.median(remaining_history))
    result["historical_median"] = {"remaining": typical, "total": spent + typical}
    for name, index in (("prefix", 1), ("recent_pace", 2)):
        totals = sorted(item[index] for item in sample)
        result[name] = {
            f"p{p}": math.ceil(totals[math.ceil(p * (len(totals) + 1) / 100) - 1])
            for p in (25, 50, 75, 90)
        }
    # Preserve a separate high-side planning number. The recent-pace
    # estimate tends to be tighter but can miss unusually expensive work.
    cohort.sort(key=lambda item: item.ended_at)
    step = calibration._StepBands(cohort, calibration._pool_near_table([]))
    band = step.band(k, 0.90, one_sided=True)
    if band is not None:
        standard = math.ceil(spent * math.exp(band.hi_y))
        result["engine_p90"] = standard
        result["reserve"] = max(standard, result["recent_pace"]["p90"])
        result["reserve_to_median"] = round(result["reserve"] / (typical + spent), 3)
    return {**result, "status": "experimental"}
