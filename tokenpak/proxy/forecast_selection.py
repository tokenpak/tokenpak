"""Optional method selection from earlier, completed session forecasts."""

from __future__ import annotations

from statistics import mean
from typing import Any

from tokenpak.proxy.context_advice import _check_session_aliases, _same_session
from tokenpak.proxy.work_outlook import outlook

_METHODS = ("activity", "historical", "blended")
_MIN_SESSIONS = 12
_WINDOW = 24


def prefix(task: dict[str, Any], k: int) -> dict[str, Any]:
    """Expose only observations at the checkpoint to the forecasting code."""
    current = {key: task[key] for key in ("session", "start", "model", "effort", "role")}
    current.update(
        calls=task["calls"][:k],
        activity=task["activity"][:k],
        phase=task["activity"][k - 1]["phase"],
        request_sha256=None,
        pending_tools=0,
    )
    return current


def estimates(forecast: dict[str, Any]) -> dict[str, int]:
    return {
        "activity": forecast["remaining_tokens"]["p50"],
        "historical": forecast["historical_median_remaining"],
        "blended": forecast["blended_remaining"],
    }


def _choose(observations: list[tuple[int, dict[str, int]]]) -> dict[str, Any]:
    """Compare symmetric relative misses, also checking absolute token error."""
    result: dict[str, Any] = dict(method="activity", sessions=len(observations))
    if len(observations) < _MIN_SESSIONS:
        return {**result, "reason": "insufficient_validation"}
    losses = {
        name: [abs(pred[name] - actual) / max(pred[name], actual) for actual, pred in observations]
        for name in _METHODS
    }
    absolute = {
        name: sum(abs(pred[name] - actual) for actual, pred in observations) for name in _METHODS
    }
    scores = {name: mean(losses[name]) for name in _METHODS}
    result["mean_relative_miss"] = {name: round(v, 6) for name, v in scores.items()}
    result["mean_token_miss"] = {
        name: round(v / len(observations), 1) for name, v in absolute.items()
    }
    middle = len(observations) // 2
    eligible = [
        name
        for name in _METHODS[1:]
        if scores[name] < 0.95 * scores["activity"]
        and absolute[name] <= absolute["activity"]
        and all(
            sum(losses[name][part]) < sum(losses["activity"][part])
            for part in (slice(None, middle), slice(middle, None))
        )
    ]
    if not eligible:
        return {**result, "reason": "no_consistent_gain"}
    return {**result, "method": min(eligible, key=scores.__getitem__), "reason": "past_gain"}


class Selector:
    """One immutable input cohort per instance. Cache only numeric replay results."""

    def __init__(self, history: list[dict[str, Any]]):
        self.history = history
        self._cache: dict[tuple[Any, ...], tuple[int, dict[str, int]] | None] = {}

    def select(self, current: dict[str, Any], forecast: dict[str, Any]) -> dict[str, Any]:
        k = len(current["calls"])
        own = _same_session(current["session"])
        prior = []
        excluded = set()
        for row in self.history:
            if (
                row["end"] >= current["start"]
                or row["model"] != current["model"]
                or row["effort"] != current["effort"]
            ):
                continue
            if own(row["session"]):
                excluded.add(row["session"])
            else:
                prior.append(row)
        identities = {(p["session"], p["start"]) for p in prior}
        if len(identities) != len(prior):
            raise ValueError("duplicate task")
        _check_session_aliases(identities)
        anchors = [
            p for p in prior if len(p["calls"]) > k and p["activity"][k - 1]["phase"] != "final"
        ]
        same = [p for p in anchors if p["role"] == current["role"]]
        specific = len({p["session"] for p in same}) >= _MIN_SESSIONS
        candidates = same if specific else anchors
        observations = []
        seen = set()
        for row in sorted(candidates, key=lambda p: (-p["start"], p["session"])):
            if row["session"] in seen:
                continue
            seen.add(row["session"])
            # A row used for calibration sees only sessions completed before
            # its own start. Neither its own nor the live session may train it.
            key = (k, row["session"], row["start"], frozenset(excluded))
            if key not in self._cache:
                result = outlook(prefix(row, k), prior)
                self._cache[key] = (
                    (sum(row["calls"][k:]), estimates(result))
                    if result["status"] == "experimental"
                    else None
                )
            sample = self._cache[key]
            if sample is not None:
                observations.append(sample)
            if len(seen) == _WINDOW:
                break
        choice = _choose(observations)
        chosen = estimates(forecast)[choice["method"]]
        return {
            **choice,
            "scope": "role" if specific else "model_effort",
            "remaining_tokens": chosen,
            "estimated_total": sum(current["calls"]) + chosen,
        }
