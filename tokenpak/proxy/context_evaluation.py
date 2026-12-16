"""Replay forecast decisions offline using only the supplied numeric histories."""

from __future__ import annotations

import statistics
from collections import Counter
from typing import Any

from tokenpak.proxy.context_advice import _check_session_aliases, _count, _task
from tokenpak.proxy.forecast_selection import Selector, prefix
from tokenpak.proxy.work_outlook import _signals, outlook


def _percent(value: float) -> float:
    return round(100 * value, 3)


def _timing(flags: list[bool], actual: list[bool]) -> dict[str, Any]:
    correct = sum(flag and hit for flag, hit in zip(flags, actual))
    false_flags = sum(flags) - correct
    misses = sum(actual) - correct
    return {
        "flags": sum(flags),
        "false_flags": false_flags,
        "missed": misses,
        "precision_pct": _percent(correct / sum(flags)) if any(flags) else None,
        "recall_pct": _percent(correct / sum(actual)) if any(actual) else None,
        "accuracy_pct": _percent(1 - (false_flags + misses) / len(flags)),
    }


def _accuracy(rows: list[dict[str, int]], method: str) -> dict[str, Any]:
    errors = [abs(row[method] - row["actual"]) for row in rows]
    return {
        "median_remaining_error_pct": _percent(
            statistics.median(e / r["actual"] for e, r in zip(errors, rows))
        ),
        "median_total_error_pct": _percent(
            statistics.median(e / r["total"] for e, r in zip(errors, rows))
        ),
        "within_25_pct_of_total": _percent(
            sum(e * 4 <= r["total"] for e, r in zip(errors, rows)) / len(rows)
        ),
        "mean_absolute_error_tokens": round(statistics.mean(errors), 1),
    }


def evaluate(
    history: list[dict[str, Any]],
    *,
    at_call: int,
    minimum_calls: int,
    since_ms: int | None = None,
    adaptive: bool = False,
) -> dict[str, Any]:
    """Use each eligible task once. Frozen evaluation never learns from the test window."""
    if not isinstance(history, list) or not history:
        raise ValueError("empty history")
    for value in (at_call, minimum_calls):
        if _count(value, positive=True) > 10000:
            raise ValueError("outside projection range")
    if since_ms is not None:
        _count(since_ms)
    training = []
    targets = []
    seen = set()
    for row in history:
        costs = _task(row, completed=True)
        identity = (row["session"], row["start"])
        if (
            identity in seen
            or row["status"] != "completed"
            or not isinstance(row["activity"], list)
            or len(row["activity"]) != len(costs)
            or any(row[k] != history[0][k] for k in ("model", "effort"))
        ):
            raise ValueError("duplicate, incomplete, or mixed cohort")
        seen.add(identity)
        for index in range(1, len(costs) + 1):
            _signals(row, index)
        if since_ms is None or row["end"] < since_ms:
            training.append(row)
        if since_ms is None or row["start"] >= since_ms:
            targets.append(row)

    _check_session_aliases(seen)
    rows = []
    sessions = set()
    selector = Selector(training) if adaptive else None
    methods: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    scopes: Counter[str] = Counter()
    ended = finishing = sparse = 0
    for target in targets:
        if len(target["calls"]) <= at_call:
            ended += 1
            continue
        # Only the observed prefix crosses into the forecaster. Do not use
        # final markers, amended scope, outcomes or task duration as inputs.
        current = prefix(target, at_call)
        forecast = outlook(current, training)
        if forecast["status"] == "finishing":
            finishing += 1
            continue
        if forecast["status"] == "insufficient_history":
            sparse += 1
            continue
        sessions.add(target["session"])
        choice = {}
        if selector is not None:
            selected = selector.select(current, forecast)
            methods[selected["method"]] += 1
            reasons[selected["reason"]] += 1
            scopes[selected["scope"]] += 1
            choice["adaptive"] = selected["remaining_tokens"]
        rows.append(
            dict(
                actual=sum(target["calls"][at_call:]),
                total=sum(target["calls"]),
                calls=len(target["calls"]) - at_call,
                historical=forecast["historical_median_remaining"],
                activity=forecast["remaining_tokens"]["p50"],
                blended=forecast["blended_remaining"],
                p25=forecast["remaining_calls"]["p25"],
                p50=forecast["remaining_calls"]["p50"],
                p90=forecast["remaining_calls"]["p90"],
                token_p90=forecast["remaining_tokens"]["p90"],
                **choice,
            )
        )

    result = dict(
        mode="evaluate",
        status="scored" if rows else "insufficient_history",
        since_ms=since_ms,
        at_call=at_call,
        minimum_calls=minimum_calls,
        history_tasks=len(history),
        training_pool=len(training),
        target_tasks=len(targets),
        crossing_cutoff=len(history) - len(training) - len(targets) if since_ms is not None else 0,
        already_ended=ended,
        finishing=finishing,
        sparse=sparse,
        scored=len(rows),
        scored_sessions=len(sessions),
    )
    if not rows:
        return result
    hits = [r["calls"] >= minimum_calls for r in rows]
    result["forecasts"] = {
        name: _accuracy(rows, name) for name in ("historical", "activity", "blended")
    }
    if adaptive:
        result["forecasts"]["adaptive"] = _accuracy(rows, "adaptive")
        result["selection"] = dict(
            methods=dict(methods), reasons=dict(reasons), scopes=dict(scopes)
        )
    result["timing"] = {
        "always_flag": _timing([True] * len(rows), hits),
        "always_stay": _timing([False] * len(rows), hits),
        **{
            name: _timing([r[name] >= minimum_calls for r in rows], hits) for name in ("p25", "p50")
        },
    }
    result["p90_coverage_pct"] = {
        "calls": _percent(sum(r["calls"] <= r["p90"] for r in rows) / len(rows)),
        "tokens": _percent(sum(r["actual"] <= r["token_p90"] for r in rows) / len(rows)),
    }
    return result
