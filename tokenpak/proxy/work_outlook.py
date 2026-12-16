"""Point-in-time estimates for ongoing work and conservative handoff advice."""

from __future__ import annotations

import math
import statistics
from typing import Any

from tokenpak.proxy.context_advice import (
    _check_session_aliases,
    _count,
    _same_session,
    _task,
    compare_paths,
)


def _signals(row: dict[str, Any], k: int) -> dict[str, Any]:
    if not isinstance(row["activity"], list) or len(row["activity"]) != len(row["calls"]):
        raise ValueError("missing activity snapshots")
    item = row["activity"][k - 1]
    for key in (
        "input",
        "output",
        "cached",
        "tools",
        "tool_chars",
        "errors",
        "updates",
        "request_chars",
    ):
        _count(item[key])
    if (
        item["input"] + item["output"] != row["calls"][k - 1]
        or item["cached"] > item["input"]
        or item["phase"] not in ("start", "work", "checks", "repair", "final")
    ):
        raise ValueError("inconsistent snapshot")
    return item


def _distance(x: dict[str, Any], y: dict[str, Any]) -> float:
    # Compare only fields observed at the same call number. A very long
    # transcript or large tool return must not dominate every other signal.
    weights = {
        "input": 1.0,
        "output": 0.25,
        "tools": 0.4,
        "tool_chars": 0.3,
        "request_chars": 0.6,
        "errors": 0.5,
        "updates": 0.35,
    }
    return sum(w * abs(math.log1p(x[k]) - math.log1p(y[k])) for k, w in weights.items()) + 0.6 * (
        x["phase"] != y["phase"]
    )


def _quartiles(values: list[int]) -> dict[str, int]:
    ordered = sorted(values)
    return {f"p{q}": ordered[math.ceil(len(ordered) * q / 100) - 1] for q in (25, 50, 75, 90)}


def outlook(current: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
    """Use completed, earlier tasks from other sessions as examples."""
    calls = _task(current, completed=False)
    if "end" in current or not isinstance(history, list):
        raise ValueError("expected active task and history")
    k = len(calls)
    visible = _signals(current, k)
    result = dict(
        mode="advise",
        unit="raw_tokens",
        spent=sum(calls),
        calls=k,
        session=current["session"],
        start=current["start"],
        request_sha256=current["request_sha256"],
        phase=current["phase"],
        observed_tools=visible["tools"],
        error_signals=visible["errors"],
        amended=current.get("changed", False),
        pending_tools=current["pending_tools"],
        progress=current.get("progress"),
    )
    if current["phase"] == "final":
        return {**result, "status": "finishing"}
    progress = current.get("progress")
    if progress and 0 < progress["completed_weight"] < progress["total_weight"]:
        # A sensitivity check only. Completion weights express expected work.
        ratio = (progress["total_weight"] - progress["completed_weight"]) / progress[
            "completed_weight"
        ]
        result["linear_scenario"] = {
            "remaining_tokens": math.ceil(sum(calls) * ratio),
            "remaining_calls": math.ceil(k * ratio),
        }
    examples = []
    seen = set()
    own = _same_session(current["session"])
    for prior in history:
        if (
            prior["end"] >= current["start"]
            or own(prior["session"])
            or any(prior[key] != current[key] for key in ("model", "effort"))
        ):
            continue
        costs = _task(prior, completed=True)
        identity = (prior["session"], prior["start"])
        if identity in seen or prior["status"] != "completed":
            raise ValueError("duplicate or incomplete evidence")
        seen.add(identity)
        if len(costs) <= k:
            continue
        x = _signals(prior, k)
        distance = _distance(visible, x) + 0.8 * (current["role"] != prior["role"])
        examples.append(
            (distance, len(costs) - k, sum(costs[k:]), prior["session"], prior["start"])
        )
    _check_session_aliases(seen)
    # Break distance ties using metadata available at the start of each
    # historical task. File order and eventual duration must not decide.
    examples.sort(key=lambda row: (row[0], row[4], row[3]))
    near = examples[:15]
    result.update(
        completed=len(seen),
        eligible=len(examples),
        neighbors=len(near),
        peer_sessions=len({x[3] for x in near}),
    )
    if len(seen) < 20 or len(near) < 12:
        return {**result, "status": "insufficient_history"}
    remaining = _quartiles([x[2] for x in near])
    observed_calls = sorted(x[1] for x in near)
    future = _quartiles(observed_calls)
    baseline = math.ceil(statistics.median(x[2] for x in examples))
    return {
        **result,
        "status": "experimental",
        "remaining_tokens": remaining,
        "remaining_calls": future,
        "estimated_total": sum(calls) + remaining["p50"],
        "historical_median_remaining": baseline,
        "blended_remaining": math.isqrt(remaining["p50"] * baseline),
        "peer_call_counts": observed_calls,
        "cache_read_share": sum(x["cached"] for x in current["activity"])
        / max(1, sum(x["input"] for x in current["activity"])),
    }


def session_advice(
    current: dict[str, Any],
    history: list[dict[str, Any]],
    assumptions: dict[str, Any],
    *,
    verified: bool,
) -> dict[str, Any]:
    """Project the same differing prefixes over short and long durations."""
    expected = outlook(current, history)
    result: dict[str, Any] = {"mode": "advise", "recommendation": "continue", "outlook": expected}
    if expected["status"] != "experimental":
        return {**result, "reason": expected["status"]}
    if "turns" in assumptions or "verified" in assumptions:
        raise ValueError("session supplies the horizon and verifier")
    # Read share is an observed scenario only. The worst-case test in
    # compare_paths independently varies the first and subsequent hits.
    args = dict(assumptions)
    args.setdefault("resume_hit", expected["cache_read_share"])
    args.setdefault("later_hit", expected["cache_read_share"])
    low = expected["remaining_calls"]["p25"]
    high = expected["remaining_calls"]["p90"]
    scenarios = {
        k: compare_paths(**args, turns=n, verified=verified)
        for k, n in expected["remaining_calls"].items()
    }
    if "linear_scenario" in expected:
        steps = expected["linear_scenario"]["remaining_calls"]
        if steps > 10000:
            return {**result, "reason": "outside_projection_range"}
        scenarios["plan"] = compare_paths(**args, turns=steps, verified=verified)
        low, high = min(low, steps), max(high, steps)
    result["scenarios"] = scenarios
    result["horizon_range"] = [low, high]
    crossing = scenarios["p50"]["first_favorable_across_cache_range"]
    result["timing"] = {
        "minimum_calls": crossing,
        "peers": expected["neighbors"],
        "sessions": expected["peer_sessions"],
        "peers_reaching_minimum": (
            sum(calls >= crossing for calls in expected["peer_call_counts"])
            if crossing is not None
            else None
        ),
    }
    if not verified:
        reason = "unverified_evidence"
    elif expected["amended"]:
        reason = "scope_changed"
    elif expected["pending_tools"]:
        reason = "pending_tools"
    elif expected["phase"] == "repair":
        reason = "repair_in_progress"
    elif expected["progress"] and expected["progress"].get("reopened"):
        reason = "milestone_reopened"
    elif expected["progress"] and not expected["progress"]["outstanding"]:
        reason = "checks_satisfied"
    elif expected["peer_sessions"] < 2:
        reason = "single_peer_session"
    elif not all(s["recommendation"] == "consider_handoff" for s in scenarios.values()):
        reason = "uncertain_savings"
    else:
        result["recommendation"] = "consider_handoff"
        reason = "favorable_across_scenarios"
    return {**result, "reason": reason}
