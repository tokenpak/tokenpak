"""models.py — Per-model analytics and efficiency metrics.

Aggregates compression events by model, tracking:
- Request counts and token volumes
- Cache hit rates
- Compression efficiency
- Cost breakdown
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from tokenpak.telemetry._proxy_stats import (
    CompressionStats,  # noqa: F401 - released module name
    _default_demo_path,
    default_log_path,
)

# Standard model pricing (USD per million tokens)
# Canonical source: tokenpak/telemetry/data/pricing_catalog.json
# This inline table is for analytics display; sync with catalog when
# updating prices.  Last synced: 2026-04-15.
MODEL_PRICING = {
    "gpt-4": {"input": 30.0, "output": 60.0},
    "gpt-4-turbo": {"input": 10.0, "output": 30.0},
    "gpt-4o": {"input": 2.50, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4-vision": {"input": 10.0, "output": 30.0},
    "claude-3-opus": {"input": 15.0, "output": 75.0},
    "claude-3-sonnet": {"input": 3.0, "output": 15.0},
    "claude-3-haiku": {"input": 0.25, "output": 1.25},
    "claude-3-5-opus": {"input": 18.0, "output": 90.0},
    "claude-3-5-sonnet": {"input": 3.0, "output": 15.0},
    "claude-3-5-haiku": {"input": 0.80, "output": 4.0},
    "claude-opus-4-5": {"input": 15.0, "output": 75.0},
    "claude-opus-4-6": {"input": 15.0, "output": 75.0},
    "claude-sonnet-4-5": {"input": 3.0, "output": 15.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "claude-haiku-4-5": {"input": 0.80, "output": 4.0},
    "claude-4": {"input": 5.0, "output": 25.0},
    "gemini-pro": {"input": 0.50, "output": 1.50},
    "gemini-1.5-pro": {"input": 1.25, "output": 5.0},
    "gemini-2-flash": {"input": 0.075, "output": 0.30},
    "llama-2-70b": {"input": 0.75, "output": 1.00},
}


def get_model_pricing(model_name: str) -> Dict[str, float]:
    """Get pricing for a model, with fuzzy matching fallback."""
    # Exact match
    if model_name in MODEL_PRICING:
        return MODEL_PRICING[model_name]

    # Fuzzy match (e.g., "claude-3-5-sonnet-20250319" → "claude-3-5-sonnet")
    lower_name = model_name.lower()
    for key in MODEL_PRICING:
        if key in lower_name:
            return MODEL_PRICING[key]

    # Fallback to generic pricing
    if "gpt" in lower_name:
        if "4o" in lower_name and "mini" not in lower_name:
            return {"input": 5.0, "output": 15.0}
        elif "4" in lower_name:
            return {"input": 10.0, "output": 30.0}
    elif "claude" in lower_name:
        if "opus" in lower_name:
            return {"input": 15.0, "output": 75.0}
        elif "haiku" in lower_name:
            return {"input": 0.25, "output": 1.25}
        else:
            return {"input": 3.0, "output": 15.0}
    elif "gemini" in lower_name:
        return {"input": 0.50, "output": 1.50}
    elif "llama" in lower_name:
        return {"input": 0.75, "output": 1.00}

    # Default: assume mid-tier pricing
    return {"input": 1.0, "output": 5.0}


@dataclass
class ModelStats:
    """Aggregated metrics for a single model."""

    model_name: str
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hits: int = 0
    cache_read_tokens: int = 0
    errors: int = 0
    total_latency_ms: int = 0

    def to_dict(self) -> dict:
        """Convert model stats to dictionary for serialization or reporting.

        Returns:
            dict: Keys include model name, request counts, token metrics, cache hit rate,
                  compression efficiency, and cost analysis.
        """
        return {
            "model": self.model_name,
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_hits": self.cache_hits,
            "cache_read_tokens": self.cache_read_tokens,
            "errors": self.errors,
            "avg_latency_ms": self._avg_latency(),
            "cache_hit_rate": self._cache_hit_rate(),
            "compression_efficiency": self._compression_efficiency(),
            "cost_metrics": self._cost_metrics(),
        }

    def _avg_latency(self) -> int:
        return self.total_latency_ms // self.requests if self.requests > 0 else 0

    def _cache_hit_rate(self) -> float:
        return round((self.cache_hits / self.requests * 100), 1) if self.requests > 0 else 0.0

    def _compression_efficiency(self) -> float:
        """Tokens saved as % of original input."""
        total_input = self.input_tokens + self.cache_read_tokens
        if total_input == 0:
            return 0.0
        saved = self.cache_read_tokens
        return round((saved / total_input * 100), 1)

    def _cost_metrics(self) -> Dict[str, float]:
        """Calculate cost sent + saved."""
        pricing = get_model_pricing(self.model_name)

        # Cost without cache
        cost_input = (self.input_tokens / 1_000_000) * pricing["input"]
        cost_output = (self.output_tokens / 1_000_000) * pricing["output"]
        cost_total = cost_input + cost_output

        # Savings from cache
        cost_cached = (self.cache_read_tokens / 1_000_000) * pricing["input"]
        cost_net = cost_total - cost_cached

        return {
            "sent": round(cost_total, 2),
            "saved": round(cost_cached, 2),
            "net": round(cost_net, 2),
        }


def _read_model_events(path: Path, limit: int, *, demo: bool = True) -> deque[ModelStats]:
    """Read the latest supported request records, without demo records if *demo* is false."""
    events: deque[ModelStats] = deque(maxlen=max(0, limit))
    if limit <= 0:
        return events

    try:
        with path.open("rb") as log:
            for line in log:
                try:
                    event = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue

                if not isinstance(event, dict) or "event" in event:
                    continue
                if not demo and event.get("is_demo") is True:
                    continue
                if not any(
                    key in event
                    for key in (
                        "model",
                        "status",
                        "input_tokens",
                        "input_tokens_sent",
                        "output_tokens",
                        "tokens_in",
                        "tokens_out",
                    )
                ):
                    continue
                model = event.get("model", "unknown")
                status = event.get("status", "ok")
                if not isinstance(model, str) or not model.strip() or not isinstance(status, str):
                    continue
                if status != "ok":
                    events.append(ModelStats(model, errors=1))
                    continue

                input_tokens = event.get("input_tokens", event.get("tokens_in", 0))
                # The raw count is larger than the sent count when text was compressed.
                sent_tokens = event.get("input_tokens_sent", input_tokens)
                output_tokens = event.get("output_tokens", event.get("tokens_out", 0))
                cache_read = event.get("cache_read_tokens", event.get("cache_read", 0))
                # Demo rows record cached tokens rather than a separate hit count.
                demo_hit = (
                    event.get("is_demo") is True and type(cache_read) is int and cache_read > 0
                )
                cache_hits = event.get("cache_hits", int(demo_hit))
                latency = event.get("latency_ms", 0)
                counters = (
                    input_tokens,
                    sent_tokens,
                    output_tokens,
                    cache_read,
                    cache_hits,
                    latency,
                )
                if any(type(value) is not int or not 0 <= value < 2**63 for value in counters):
                    continue
                events.append(
                    ModelStats(
                        model,
                        requests=1,
                        input_tokens=sent_tokens,
                        output_tokens=output_tokens,
                        cache_hits=cache_hits,
                        cache_read_tokens=cache_read,
                        total_latency_ms=latency,
                    )
                )
    except OSError:
        events.clear()
    return events


class ModelAnalyzer:
    """Aggregate compression events by model."""

    def __init__(self, log_path: Optional[str | Path] = None):
        # Kept, because the default can change when the log is rotated or removed.
        self._default_path = default_log_path()
        self.log_path = log_path or self._default_path
        self.stats_by_model: Dict[str, ModelStats] = {}

    def load_from_file(self, limit: int = 1000) -> Dict[str, ModelStats]:
        """Load and aggregate the latest requests from the active stats JSONL file.

        For the default log, seeded demo records come from their own file and fill
        only the room that real requests leave. Demo records that an older version
        wrote into the log itself are left out.
        """
        self.stats_by_model = {}
        path = Path(self.log_path)
        if path == self._default_path:
            events = _read_model_events(_default_demo_path(), limit)
            events.extend(_read_model_events(path, limit, demo=False))
        else:
            events = _read_model_events(path, limit)
        for event in events:
            stats = self.stats_by_model.setdefault(event.model_name, ModelStats(event.model_name))
            stats.requests += event.requests
            stats.input_tokens += event.input_tokens
            stats.output_tokens += event.output_tokens
            stats.cache_hits += event.cache_hits
            stats.cache_read_tokens += event.cache_read_tokens
            stats.total_latency_ms += event.total_latency_ms
            stats.errors += event.errors

        return dict(self.stats_by_model)

    def get_summary(self) -> Dict:
        """Get aggregate summary across all models."""
        all_stats = list(self.stats_by_model.values())

        if not all_stats:
            return {
                "total_requests": 0,
                "total_models": 0,
                "total_tokens_sent": 0,
                "total_cache_hits": 0,
                "overall_cache_hit_rate": 0.0,
                "overall_compression_efficiency": 0.0,
                "total_cost_sent": 0.0,
                "total_cost_saved": 0.0,
                "total_cost_net": 0.0,
            }

        total_requests = sum(s.requests for s in all_stats)
        total_input = sum(s.input_tokens for s in all_stats)
        total_cache_reads = sum(s.cache_read_tokens for s in all_stats)
        total_cache_hits = sum(s.cache_hits for s in all_stats)

        # Aggregate costs
        total_cost_sent = 0.0
        total_cost_saved = 0.0

        for stats in all_stats:
            costs = stats._cost_metrics()
            total_cost_sent += costs["sent"]
            total_cost_saved += costs["saved"]

        # Overall metrics
        cache_hit_rate = (
            round((total_cache_hits / total_requests * 100), 1) if total_requests > 0 else 0.0
        )

        total_tokens = total_input + total_cache_reads
        compression_eff = (
            round((total_cache_reads / total_tokens * 100), 1) if total_tokens > 0 else 0.0
        )

        return {
            "total_requests": total_requests,
            "total_models": len(all_stats),
            "total_tokens_sent": total_input + sum(s.output_tokens for s in all_stats),
            "total_cache_hits": total_cache_hits,
            "overall_cache_hit_rate": cache_hit_rate,
            "overall_compression_efficiency": compression_eff,
            "total_cost_sent": round(total_cost_sent, 2),
            "total_cost_saved": round(total_cost_saved, 2),
            "total_cost_net": round(total_cost_sent - total_cost_saved, 2),
        }
