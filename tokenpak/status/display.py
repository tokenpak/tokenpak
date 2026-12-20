# SPDX-License-Identifier: Apache-2.0
"""Width-bounded ASCII adapter for the shared economics contract."""

from __future__ import annotations

__all__ = (
    "ForecastStatus",
    "RunwayStatus",
    "StatusSnapshot",
    "ValueState",
    "WIDTHS",
    "render",
)

import math

from tokenpak.core.contracts.session_economics import (
    CacheState,
    ForecastStatus,
    RunwayStatus,
    SessionState,
    ValueState,
)
from tokenpak.core.contracts.session_economics_renderer import (
    _cost,
    _interval,
    _numeric,
    totals_are_incomplete,
)
from tokenpak.status.snapshot import StatusSnapshot

WIDTHS = (32, 48, 64, 80, 100, 120, 160, 240)


def _format_cache_status(state: SessionState) -> str | None:
    """Format pure-ASCII Cache Hot/Warm/Expired countdown from session state."""
    if state.cache_state is CacheState.EXPIRED:
        return "Cache Expired"
    if state.cache_state is not CacheState.WARM:
        return None
    ttl = state.cache_ttl_seconds
    idle = state.idle_seconds
    if (
        ttl.state is not ValueState.OBSERVED
        or idle.state is not ValueState.OBSERVED
        or ttl.value is None
        or idle.value is None
        or ttl.value <= 0
    ):
        return "Cache Warm"
    remaining = max(0.0, float(ttl.value) - max(0.0, float(idle.value)))
    if remaining <= 0.0:
        return "Cache Expired"
    ttl_f = float(ttl.value)
    warm_cutoff = ttl_f * 0.40 if ttl_f <= 600.0 else min(900.0, ttl_f * 0.25)
    tier = "Warm" if remaining <= warm_cutoff else "Hot"
    whole = max(1, int(math.ceil(remaining)))
    if whole >= 3600:
        countdown = f"{whole // 3600}h{(whole % 3600) // 60:02d}m"
    elif whole >= 60:
        countdown = f"{whole // 60}m{whole % 60:02d}s"
    else:
        countdown = f"{whole}s"
    return f"Cache {tier} {countdown}"


def render(snapshot: StatusSnapshot, columns: int = 80, pending: str = "") -> str:
    """Keep whole fields, estimate labels and guard state; never clip a number.

    ``pending`` is the version of an update that is installed or staged but not
    running. It adds a final ``update <version> pending`` field, only when it
    fits; with no pending update the output is unchanged.
    """
    identity = snapshot.session_id[:8]
    prefix = f"TP {identity}" if identity else "TokenPak"
    data = snapshot.economics
    if data is None:
        parts = [prefix, snapshot.reason]
    else:
        forecast = data.forecast
        parts = [prefix, f"guard {data.runway.guard_state.value}"]
        if forecast.status is ForecastStatus.AVAILABLE:
            band = forecast.remaining_cost_usd_likely_50
            ceiling = forecast.remaining_cost_usd_ceiling_90
            unit = "USD"
            if band.state is ValueState.ESTIMATED:
                likely = f"{band.low:.2f}-{band.high:.2f}"
                upper = (
                    f"~{ceiling.value:.2f} est"
                    if ceiling.value is not None
                    else ceiling.state.value
                )
            else:
                band = forecast.remaining_tokens_likely_50
                ceiling = forecast.remaining_tokens_ceiling_90
                unit = "tokens"
                likely = _interval(band, label_estimate=False)
                upper = _numeric(ceiling)
            parts.append(f"remain est {likely} {unit} (50%)")
            parts.append(f"90% ceiling {upper} {unit}")
        else:
            word = "no data" if data.session.turns_observed == 0 else forecast.status.value
            parts.append(f"forecast {word}")
        recorded = data.recorded_usage
        if recorded is not None:
            parts.append(f"usage {recorded.requests_observed}/{recorded.requests_total}")
            if totals_are_incomplete(data):
                parts.append(f"recorded out {_numeric(recorded.facts.output_tokens)} tokens")
        parts.append(f"spent {_cost(data.facts.cost_usd)}")
        cache_label = _format_cache_status(data.state)
        if cache_label:
            parts.append(cache_label)
        runway = data.runway
        if runway.status is RunwayStatus.AVAILABLE:
            parts.append(f"guard limit ~{runway.turns} turns est")
        else:
            parts.append(f"runway {runway.status.value}")
    if pending:
        parts.append(f"update {pending} pending")
    # All external strings are excluded except a validated session identifier.
    # Transliterate shared formatting punctuation, making bytes == terminal columns.
    parts = [p.replace("–", "-").replace("≤", "<=") for p in parts]
    parts = ["".join(c for c in p if 32 <= ord(c) < 127 and c != "|") for p in parts]
    out = parts[0]
    for part in parts[1:]:
        candidate = out + " | " + part
        if len(candidate) <= columns:
            out = candidate
    if data is not None and "forecast" not in out and "remain" not in out:
        short = f"{prefix} | {data.forecast.status.value} | guard {data.runway.guard_state.value}"
        out = short if len(short) <= columns else f"TP | guard {data.runway.guard_state.value}"
    return out if len(out) <= columns else ("TokenPak" if columns >= 8 else "")
