"""pricing_rates.py — Model pricing rates and savings calculations.

Delegates to ``tokenpak.models`` for all model pricing lookups.
"""

from __future__ import annotations

__all__ = (
    "DEFAULT_RATE",
    "MODEL_RATES",
    "calculate_fleet_savings",
    "calculate_request_cost",
    "calculate_request_cost_baseline",
    "calculate_savings_breakdown",
    "calculate_savings_from_proxy_stats",
    "estimate_savings",
    "get_price",
    "get_rates",
)

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from typing import Optional

from tokenpak.core import _usage_facts
from tokenpak.core._ledger_rows import answered_only
from tokenpak.core._ledger_time import requests_since
from tokenpak.models import _cache_pricing
from tokenpak.models import get_rates as _registry_get_rates

# Default rates (kept for backward compatibility — same as registry default)
DEFAULT_RATE = {"input": 3.0, "cached": 0.30, "output": 15.0}


# Backward-compatible dict — populated from the model registry at import time.
def _build_model_rates() -> dict[str, dict[str, float]]:
    from tokenpak.models import get_registry

    result: dict[str, dict[str, float]] = {}
    for info in get_registry().all_models():
        result[info.model_id] = {
            "input": info.input_per_mtok,
            "cached": info.cache_read_per_mtok
            if info.cache_read_per_mtok is not None
            else info.input_per_mtok * 0.1,
            "output": info.output_per_mtok,
        }
    return result


MODEL_RATES: dict[str, dict[str, float]] = _build_model_rates()


Numeric = int | float
StatValue = Numeric | str
SavingsRow = Mapping[str, StatValue]


def _numeric(value: StatValue) -> Numeric:
    """Return a numeric telemetry value without widening every stat to Any."""
    if isinstance(value, (int, float)):
        return value
    return float(value)


def get_rates(model: Optional[str] = None) -> dict[str, float]:
    """Get pricing rates for a model. Delegates to the dynamic model registry."""
    return _registry_get_rates(model)


def estimate_savings(
    stats: Mapping[str, StatValue], model: Optional[str] = None
) -> dict[str, Numeric]:
    """Calculate compression + cache savings from proxy stats.

    Args:
        stats: Dict with keys like:
            - tokens_raw: total input tokens (pre-compression)
            - tokens_saved: tokens removed by compression
            - cache_read_tokens: tokens served from cache
            - cache_write_tokens: tokens written to cache
            - model (optional): model name override

        model: Optional model name override. If not provided, uses stats["model"].

    Returns:
        Dict with:
            - compression_tokens_saved: tokens removed by compression
            - compression_cost_saved: estimated $ saved by compression
            - cache_hit_rate: percentage of requests from cache (if available)
            - cache_tokens_saved: tokens served from cache instead of fresh
            - cache_cost_saved: estimated $ saved by cache hits
            - total_tokens_saved: compression + cache combined
            - total_cost_saved: combined $ savings
            - cost_without_tokenpak: estimated cost if no compression/cache
            - cost_with_tokenpak: estimated cost with compression/cache
            - reduction_percent: % cost reduction
    """
    # Determine model to use
    configured_model = stats.get("model")
    model_name = model or (str(configured_model) if configured_model else None)
    rates = get_rates(model_name)

    # Extract stats with defaults
    tokens_raw = _numeric(stats.get("tokens_raw", stats.get("input_tokens", 0)))
    tokens_saved_compression = _numeric(stats.get("tokens_saved", 0))
    cache_read_tokens = _numeric(stats.get("cache_read_tokens", 0))

    # Compression savings
    compression_cost_saved = (tokens_saved_compression / 1_000_000) * rates["input"]

    # Cache savings: cache_read_tokens are served at cached rate instead of input rate
    # The "savings" is the difference between input rate and cached rate
    cache_cost_saved = (cache_read_tokens / 1_000_000) * (rates["input"] - rates["cached"])

    # Calculate "without TokenPak" cost (all tokens at input rate)
    cost_without = (tokens_raw / 1_000_000) * rates["input"]

    # Calculate "with TokenPak" cost
    # After compression, remaining tokens + cache hits at cached rate
    tokens_after_compression = tokens_raw - tokens_saved_compression
    tokens_from_cache = cache_read_tokens
    tokens_fresh = tokens_after_compression - tokens_from_cache

    cost_with = (tokens_fresh / 1_000_000) * rates["input"] + (
        tokens_from_cache / 1_000_000
    ) * rates["cached"]

    # Total savings
    total_cost_saved = cost_without - cost_with
    reduction_pct = (total_cost_saved / cost_without * 100.0) if cost_without > 0 else 0.0

    # Cache hit rate
    cache_hit_rate = (
        (cache_read_tokens / tokens_after_compression * 100.0)
        if tokens_after_compression > 0
        else 0.0
    )

    return {
        "compression_tokens_saved": tokens_saved_compression,
        "compression_cost_saved": round(compression_cost_saved, 4),
        "cache_hit_rate": round(cache_hit_rate, 1),
        "cache_tokens_saved": cache_read_tokens,
        "cache_cost_saved": round(cache_cost_saved, 4),
        "total_tokens_saved": tokens_saved_compression + cache_read_tokens,
        "total_cost_saved": round(total_cost_saved, 4),
        "cost_without_tokenpak": round(cost_without, 4),
        "cost_with_tokenpak": round(cost_with, 4),
        "reduction_percent": round(reduction_pct, 1),
    }


def calculate_request_cost(
    model: str,
    input_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    output_tokens: int = 0,
    *,
    cache_creation_5m_tokens: int = 0,
    cache_creation_1h_tokens: int = 0,
) -> float:
    """Calculate actual cost for one request routed through TokenPak.

    ``input_tokens`` has no cached tokens. ``cache_creation_tokens`` has all tokens
    written to the cache. The last two say for how many of them the lifetime is
    known, because a write for one hour costs more. The others get the standard price.
    """
    prompt_tokens = input_tokens + cache_read_tokens + cache_creation_tokens
    cost = (
        _cache_pricing.RateTable()
        .rates(model, prompt_tokens)
        .cost(
            input_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            output_tokens,
            written_5m=cache_creation_5m_tokens,
            written_1h=cache_creation_1h_tokens,
        )
    )
    return round(cost / 1_000_000, 6)


def calculate_request_cost_baseline(
    model: str,
    total_input_tokens: int,
    output_tokens: int = 0,
    prompt_tokens: int | None = None,
) -> float:
    """Calculate what a request would cost WITHOUT TokenPak (no cache, no compression).

    ``prompt_tokens`` is the size of one prompt, for models that cost more per
    token above a size. Leave it out for the sum of many requests.
    """
    rates = _registry_get_rates(model, input_tokens=prompt_tokens)
    input_rate = rates.get("input", 3.0)
    output_rate = rates.get("output", 15.0)

    cost = (total_input_tokens / 1_000_000) * input_rate
    cost += (output_tokens / 1_000_000) * output_rate
    return round(cost, 6)


def get_price(model: str, direction: str = "input") -> float:
    """Get per-million-token price for a model and direction (input/output/cached)."""
    rates = get_rates(model)
    if direction == "output":
        return rates.get("output", 15.0)
    elif direction == "cached":
        return rates.get("cached", 0.30)
    return rates.get("input", 3.0)


@dataclass
class _ModelCost:
    """The cost of the answered requests of one model, or of another group."""

    requests: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    reads: int = 0
    cost: float = 0.0
    saved: float = 0.0
    # The part that TokenPak caused: reads of its own cache markers, and compression.
    own_reads: int = 0
    own_saved: float = 0.0
    client_reads: int = 0
    client_saved: float = 0.0
    provider_reads: int = 0
    provider_saved: float = 0.0
    removed_tokens: int = 0
    removed_cost: float = 0.0
    models: set[str] = field(default_factory=set)


def _ledger_costs(
    conn: sqlite3.Connection, windows: Sequence[int | None], group: str = "model"
) -> list[dict[str, _ModelCost]]:
    """The costs of each model in a ledger, for each number of hours in *windows*.

    *group* is SQL for another group than the model. None means all requests. Each request gets its own price, because that depends on
    the size of the prompt and on the lifetime of the cache. The counts of the provider
    come first, as in `tokenpak cache-audit`.
    """
    table = _cache_pricing.RateTable()
    found: list[dict[str, _ModelCost]] = [{} for _ in windows]
    limits = [requests_since(hours * 3600) if hours else ("1", []) for hours in windows]
    conditions = [f"({condition})" for condition, _params in limits]
    params = [value for _condition, values in limits for value in values]
    have = {str(row[1]).lower() for row in conn.execute("PRAGMA table_info(requests)")}
    names = (*_usage_facts.USAGE_COLUMNS, *_usage_facts.LIFETIME_COLUMNS)
    counts = ", ".join(name if name in have else "NULL" for name in names)
    ts_col = "timestamp" if "timestamp" in have else "NULL"
    rows = conn.execute(
        f"""
        SELECT {group}, model, {ts_col}, {counts},
               {_usage_facts.origin_sql(have)}, {_usage_facts.removed_sql(have)},
               {", ".join(conditions)}
        FROM requests
        WHERE {answered_only(conn)} AND ({" OR ".join(conditions)})
        """,
        params * 2,
    )
    for label, model, event_ts, *values in rows:
        row = dict(zip(names, values))
        origin, removed, *wanted = values[len(names) :]
        usage = _usage_facts.recorded_usage(row)
        read, written = usage.cache_read_tokens or 0, usage.cache_creation_tokens or 0
        prompt = (usage.uncached_input or 0) + read + written
        as_of_ts = str(event_ts) if isinstance(event_ts, str) and event_ts.strip() else None
        rates = table.rates(str(model or ""), prompt, as_of=as_of_ts)
        written_5m, written_1h = (
            _usage_facts.count(row[name]) or 0 for name in _usage_facts.LIFETIME_COLUMNS
        )
        cost = rates.cost(
            prompt - read - written,
            read,
            written,
            usage.output_tokens or 0,
            written_5m=written_5m,
            written_1h=written_1h,
        )
        saved = read * (rates.input - rates.read) / 1_000_000
        for models, counted in zip(found, wanted):
            if counted:
                total = models.setdefault(label, _ModelCost())
                total.models.add(str(model or "unknown"))
                total.requests += 1
                total.prompt_tokens += prompt
                total.output_tokens += usage.output_tokens or 0
                total.reads += read
                total.cost += cost / 1_000_000
                total.saved += saved
                if origin == "proxy":
                    total.own_reads += read
                    total.own_saved += saved
                elif origin == "client":
                    total.client_reads += read
                    total.client_saved += saved
                elif origin == "provider_auto":
                    total.provider_reads += read
                    total.provider_saved += saved
                total.removed_tokens += removed
                total.removed_cost += removed * rates.input / 1_000_000
    return found


def _model_costs(db_path: str, windows: Sequence[int | None]) -> list[dict[str, _ModelCost]]:
    """:func:`_ledger_costs` of a file. One that cannot be read has no requests."""
    from tokenpak.telemetry._sqlite_uri import connect_readonly

    try:
        with closing(connect_readonly(db_path)) as conn:
            return _ledger_costs(conn, windows)
    except (sqlite3.Error, TypeError, ValueError):
        return [{} for _ in windows]


def calculate_fleet_savings(db_path: str, period: Optional[str] = None) -> dict[str, object]:
    """Calculate real dollar savings from the monitor DB using per-model rates.

    Args:
        db_path: Path to monitor.db SQLite file.
        period: Time window — "1h", "24h", "7d", "30d", or None (all-time).

    Returns:
        Dict with total_requests, cost_without_tokenpak, cost_with_tokenpak,
        total_saved, reduction_percent, per_model list, and velocity sub-dict.
    """
    period_hours = {"1h": 1, "24h": 24, "7d": 7 * 24, "30d": 30 * 24}
    per_model: list[dict[str, StatValue]] = []
    total_cost_without = 0.0
    total_cost_with = 0.0
    total_requests = 0

    selected, hour, day, everything = _model_costs(
        db_path, (period_hours.get(period or ""), 1, 24, None)
    )
    for model, row in sorted(selected.items(), key=lambda item: -item[1].requests):
        cost_with, saved = row.cost, row.saved
        cost_without = cost_with + saved
        cache_hit_pct = row.reads / row.prompt_tokens * 100.0 if row.prompt_tokens > 0 else 0.0
        reduction_pct = saved / cost_without * 100.0 if cost_without > 0 else 0.0

        per_model.append(
            {
                "model": model,
                "requests": row.requests,
                "cost": round(cost_with, 4),
                "cost_without": round(cost_without, 4),
                "saved": round(saved, 4),
                "cache_hit_percent": round(cache_hit_pct, 1),
                "reduction_percent": round(reduction_pct, 1),
            }
        )

        total_cost_without += cost_without
        total_cost_with += cost_with
        total_requests += row.requests

    total_saved = total_cost_without - total_cost_with
    reduction_pct = total_saved / total_cost_without * 100.0 if total_cost_without > 0 else 0.0

    # Velocity: the last hour, the last 24 hours and all time, whatever the period is
    velocity: dict[str, StatValue] = {
        name: round(sum(row.saved for row in models.values()), 4)
        for name, models in (
            ("last_hour_saved", hour),
            ("last_24h_saved", day),
            ("all_time_saved", everything),
        )
    }

    return {
        "period": period or "all-time",
        "total_requests": total_requests,
        "cost_without_tokenpak": round(total_cost_without, 4),
        "cost_with_tokenpak": round(total_cost_with, 4),
        "total_saved": round(total_saved, 4),
        "reduction_percent": round(reduction_pct, 1),
        "per_model": per_model,
        "velocity": velocity,
    }


def calculate_savings_breakdown(
    per_model_data: list[SavingsRow],
) -> dict[str, float]:
    """Break down savings by type: cache optimization vs token compression.

    Args:
        per_model_data: The per_model list from calculate_fleet_savings().

    Returns:
        Dict with cache_optimization, token_compression, and total savings in $.
    """
    # All savings in per_model are from cache hits (cache_read at cached vs input rate).
    # The per_model rows do not price compressed_tokens (the input tokens that
    # compression removed), so compression savings are not reported here.
    # We attribute all measurable savings to cache_optimization.
    cache_savings = sum(_numeric(entry.get("saved", 0.0)) for entry in per_model_data)
    compression_savings = 0.0

    return {
        "cache_optimization": round(cache_savings, 4),
        "token_compression": round(compression_savings, 4),
        "total": round(cache_savings + compression_savings, 4),
    }


def calculate_savings_from_proxy_stats(
    stats: Mapping[str, Numeric],
    by_model: Mapping[str, Mapping[str, Numeric]],
) -> dict[str, object]:
    """Compute savings summary from proxy session stats and per-model breakdown.

    Parameters
    ----------
    stats : dict
        Aggregate session stats (keys: requests, input_tokens, sent_input_tokens,
        saved_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
        cost, cache_hits, cache_misses, …).
    by_model : dict
        Per-model breakdown (model name → same keys as stats).

    Returns
    -------
    dict with keys:
        cost_without_tokenpak, cost_with_tokenpak, total_saved,
        cache_saved, compression_saved, routing_saved,
        total_saved_pct, cache_hit_rate, total_requests, per_model.
    """
    requests = stats.get("requests", 0)
    cache_hits = stats.get("cache_hits", 0)
    cache_misses = stats.get("cache_misses", requests)
    total_reqs = requests or 1
    cache_hit_rate = cache_hits / total_reqs

    input_tokens = stats.get("input_tokens", 0)
    sent_input_tokens = stats.get("sent_input_tokens", input_tokens)
    saved_tokens = stats.get("saved_tokens", input_tokens - sent_input_tokens)
    output_tokens = stats.get("output_tokens", 0)
    cost_with = stats.get("cost", 0.0)

    # Estimate cost without tokenpak from raw input tokens.
    # No model is known at this aggregate level: use default-class rates
    # (get_rates(None)) rather than naming a specific model id.
    _rates = get_rates(None)
    in_rate = _rates.get("input", 3.0)
    out_rate = _rates.get("output", 15.0)
    cost_without = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000

    # Estimate per-component savings
    compression_saved = (saved_tokens * in_rate) / 1_000_000 if saved_tokens else 0.0
    cache_saved = max(0.0, cost_without - cost_with - compression_saved)
    routing_saved = 0.0  # routing savings not tracked at this level

    total_saved = max(0.0, cost_without - cost_with)
    total_saved_pct = (total_saved / cost_without * 100) if cost_without > 0 else 0.0

    # Per-model breakdown
    per_model: dict[str, dict[str, float]] = {}
    for model, mstats in by_model.items():
        m_in = mstats.get("input_tokens", 0)
        m_out = mstats.get("output_tokens", 0)
        _m_rates = get_rates(model)
        m_in_rate = _m_rates.get("input", 3.0)
        m_out_rate = _m_rates.get("output", 15.0)
        m_cost_without = (m_in * m_in_rate + m_out * m_out_rate) / 1_000_000
        m_cost_with = mstats.get("cost", 0.0)
        per_model[model] = {
            "cost_without_tokenpak": m_cost_without,
            "cost_with_tokenpak": m_cost_with,
            "total_saved": max(0.0, m_cost_without - m_cost_with),
        }

    return {
        "cost_without_tokenpak": cost_without,
        "cost_with_tokenpak": cost_with,
        "total_saved": total_saved,
        "cache_saved": cache_saved,
        "compression_saved": compression_saved,
        "routing_saved": routing_saved,
        "total_saved_pct": total_saved_pct,
        "cache_hit_rate": cache_hit_rate,
        "total_requests": requests,
        "per_model": per_model,
    }
