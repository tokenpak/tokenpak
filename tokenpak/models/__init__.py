# SPDX-License-Identifier: Apache-2.0
"""Dynamic model registry — single source of truth for model metadata.

All model knowledge (pricing, tiers, provider routing, translations) lives
here.  Every consumer imports from this module instead of maintaining inline
dicts.  Unknown models are handled gracefully via family-based inference.

Usage::

    from tokenpak.models import get_rates, get_tier, translate_model

    get_rates("claude-opus-4-7")
    # → {"input": 5.0, "output": 25.0, "cached": 0.50}

    get_tier("claude-opus-4-7")
    # → 4

    translate_model("claude-opus-4-7", "bedrock")
    # → "anthropic.claude-opus-4-7-v1:0"
"""

from __future__ import annotations

from datetime import datetime, timezone

from ._pricing import PricingContext, RateBand
from ._pricing import parse_pricing_timestamp as _parse_pricing_timestamp
from ._quote import (
    PricingQuote,
    PricingQuoteUnavailable,
    _call_with_as_of,
    _rate_band_for_quote,
    quote_workload,
)
from ._registry import ModelInfo, ModelRegistry, get_registry

__all__ = [
    "ModelInfo",
    "ModelRegistry",
    "PricingContext",
    "RateBand",
    "PricingQuote",
    "PricingQuoteUnavailable",
    "quote_workload",
    "get_registry",
    "get_rates",
    "get_tier",
    "get_model_costs",
    "get_pricing",
    "translate_model",
    "detect_provider",
    "get_cheaper_alternative",
    "get_shadow_target",
    "get_default_routes",
    "get_all_tiers",
    "known_models",
    "start_discovery",
    "stop_discovery",
]


def _validate_as_of(as_of: str | datetime | None) -> None:
    """Validate explicit API input before any scalar or cache-rate fallback.

    Monitor rows have a separate, lenient timestamp reader. A caller-supplied
    time must survive conversion to UTC even when this model has no dated bands.
    """
    if as_of is None:
        return
    try:
        # fromisoformat accepts even a lone surrogate as the date/time separator.
        if isinstance(as_of, str):
            as_of.encode("utf-8")
        instant = as_of if isinstance(as_of, datetime) else _parse_pricing_timestamp(as_of)
        if instant.tzinfo is not None:
            if instant.utcoffset() is None:
                raise ValueError("pricing timestamp has no UTC offset")
            instant.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"invalid as_of: {exc}") from exc


def get_rates(
    model: str | None = None,
    *,
    context: PricingContext | None = None,
    input_tokens: int | None = None,
    as_of: str | datetime | None = None,
) -> dict[str, float]:
    """Return ``{"input": X, "output": Y, "cached": Z}`` for a model.

    ``input_tokens`` is the size of one prompt, cached tokens included. Some
    models cost more per token above a size. Leave it out for a sum of requests.
    Scalar calls return sonnet-class defaults for unknown models. Context-aware
    calls reject ambiguous band definitions. An explicit ``as_of`` must be a
    datetime (naive means UTC) or a timestamp with a timezone. Strings that
    the pricing parser rejects, including date-only values, raise ValueError
    even for scalar calls.
    """
    _validate_as_of(as_of)
    if not model:
        return {"input": 3.0, "output": 15.0, "cached": 0.30}
    info = _call_with_as_of(get_registry().resolve(model).for_prompt, input_tokens, as_of)
    band = _rate_band_for_quote(info, context, as_of)
    input_rate = band.input_per_mtok if band is not None else info.input_per_mtok
    output_rate = band.output_per_mtok if band is not None else info.output_per_mtok
    cache_read_rate = band.cache_read_per_mtok if band is not None else info.cache_read_per_mtok
    default_cache_rate = input_rate if band is not None else input_rate * 0.1
    return {
        "input": input_rate,
        "output": output_rate,
        "cached": cache_read_rate if cache_read_rate is not None else default_cache_rate,
    }


def get_tier(model: str) -> int:
    """Return cost tier (1=budget, 2=mid, 3=premium, 4=frontier).

    Infers from family if unknown.
    """
    return get_registry().resolve(model).tier


def get_model_costs(
    model: str,
    *,
    context: PricingContext | None = None,
    input_tokens: int | None = None,
    as_of: str | datetime | None = None,
) -> dict[str, float]:
    """Return ``{"input": X, "output": Y}`` with the same timestamp rules as get_rates."""
    _validate_as_of(as_of)
    info = _call_with_as_of(get_registry().resolve(model).for_prompt, input_tokens, as_of)
    band = _rate_band_for_quote(info, context, as_of)
    if band is not None:
        return {"input": band.input_per_mtok, "output": band.output_per_mtok}
    return {"input": info.input_per_mtok, "output": info.output_per_mtok}


def get_pricing(model: str) -> ModelInfo | None:
    """Return full ModelInfo, or None if completely unresolvable.

    In practice this always returns a ModelInfo (family inference + defaults),
    but returns None for empty string.
    """
    if not model:
        return None
    return get_registry().resolve(model)


#: USD per million tokens for a request without a model name.
_DEFAULT_INPUT_RATE = 3.0
_DEFAULT_OUTPUT_RATE = 15.0


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_write_multiple: float | None = None,
    *,
    as_of: str | datetime | None = None,
) -> float:
    """
    Estimate cost for a request in dollars.

    Args:
        model: Model name (e.g., "claude-sonnet-4-5")
        input_tokens: Number of input tokens of one request, cached ones included
        output_tokens: Number of output tokens
        cache_read_tokens: Tokens read from cache
        cache_creation_tokens: Tokens written to cache
        cache_write_multiple: Price of a cache write as a multiple of the input price.
            It depends on the lifetime of the cache. Without it, the catalog price counts.
        as_of: Optional datetime (naive means UTC) or ISO timestamp with a timezone.
            Strings that the pricing parser rejects, including date-only values,
            raise ValueError even for scalar rates.

    Returns:
        Estimated cost in dollars
    """
    _validate_as_of(as_of)
    # Resolve the same catalog entry for input, output, and cache prices.
    raw_pricing = get_pricing(model) if model else None
    pricing = (
        _call_with_as_of(raw_pricing.for_prompt, input_tokens, as_of)
        if raw_pricing is not None
        else None
    )
    input_rate = pricing.input_per_mtok if pricing is not None else _DEFAULT_INPUT_RATE
    output_rate = pricing.output_per_mtok if pricing is not None else _DEFAULT_OUTPUT_RATE
    # An explicit cache price takes precedence, including an explicit zero.
    # Keep legacy estimates when the registry has no corresponding absolute.
    cache_read_rate = (
        pricing.cache_read_per_mtok
        if pricing is not None and pricing.cache_read_per_mtok is not None
        else input_rate * 0.1
    )
    if cache_write_multiple is not None:
        cache_write_rate = input_rate * cache_write_multiple
    elif raw_pricing is not None and raw_pricing.rate_bands:
        from ._cache_pricing import model_rates as _model_rates

        cache_write_rate = _model_rates(raw_pricing, input_tokens, as_of=as_of).write
    else:
        cache_write_rate = (
            pricing.cache_write_per_mtok
            if pricing is not None and pricing.cache_write_per_mtok is not None
            else input_rate * 1.25
        )

    # Calculate regular input (excluding cache tokens)
    regular_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)

    # Apply costs
    input_cost = regular_input * input_rate
    cache_read_cost = cache_read_tokens * cache_read_rate
    cache_creation_cost = cache_creation_tokens * cache_write_rate
    output_cost = output_tokens * output_rate

    total = (input_cost + cache_read_cost + cache_creation_cost + output_cost) / 1_000_000
    return total


def translate_model(model_id: str, provider: str) -> str:
    """Translate Anthropic model ID to provider-specific ID (bedrock/vertex).

    Pass-through if no translation exists.
    """
    return get_registry().translate_model(model_id, provider)


def detect_provider(model: str) -> str:
    """Detect provider from model name using prefix matching."""
    return get_registry().detect_provider(model)


def get_cheaper_alternative(model: str) -> tuple[str, float] | None:
    """Return ``(cheaper_model_id, savings_fraction)`` or None."""
    return get_registry().get_cheaper_alternative(model)


def get_shadow_target(shadow_provider: str) -> tuple[str, str]:
    """Map shadow provider string to ``(upstream_url, model_name)``.

    Returns ``("", "")`` if unknown.
    """
    return get_registry().get_shadow_target(shadow_provider)


def get_default_routes() -> dict[str, str]:
    """Return ``{model_id: provider}`` for all known models."""
    return get_registry().get_default_routes()


def get_all_tiers() -> dict[str, int]:
    """Return ``{model_id: tier}`` for all known models (incl. provider-prefixed)."""
    return get_registry().get_all_tiers()


def known_models() -> list[str]:
    """Return all registered model IDs."""
    return [m.model_id for m in get_registry().all_models()]


def start_discovery() -> None:
    """Start background model discovery (polls provider APIs)."""
    from ._discovery import start_discovery as _start

    _start()


def stop_discovery() -> None:
    """Stop background model discovery."""
    from ._discovery import stop_discovery as _stop

    _stop()
