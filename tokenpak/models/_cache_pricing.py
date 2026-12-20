# SPDX-License-Identifier: Apache-2.0
"""What one request costs, with the price of each cache lifetime.

A prompt has parts that do not overlap: tokens read from the cache, tokens written
to it, and the rest. A cache write for one hour costs more than one for five minutes,
and some models cost more per token above a prompt size. So a price belongs to one
request. Add the costs of requests, not their tokens.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import replace
from typing import NamedTuple

from ._pricing import PricingContext, RateBand, _long_prompt_band, select_rate_band
from ._registry import ModelInfo, get_registry

FIVE_MINUTES = 300
ONE_HOUR = 3_600

# Anthropic asks twice the input price for a one-hour write, for each of its models.
# It counts for models without a price band of their own.
_ONE_HOUR_MULTIPLE = {"anthropic": 2.0}


class RequestRates(NamedTuple):
    """Prices per token for the prompt of one request, in the unit of the caller."""

    input: float
    output: float
    read: float
    write: float  # For a lifetime that nobody recorded.
    write_5m: float
    write_1h: float

    def write_cost(self, written: int, written_5m: int = 0, written_1h: int = 0) -> float:
        """The cost of all *written* tokens. The others say how many have a known lifetime."""
        short, long = known_lifetimes(written, written_5m, written_1h)
        return (written - short - long) * self.write + short * self.write_5m + long * self.write_1h

    def cost(
        self,
        uncached: int,
        read: int = 0,
        written: int = 0,
        output: int = 0,
        *,
        written_5m: int = 0,
        written_1h: int = 0,
    ) -> float:
        """The cost of a request. *uncached* has neither read nor written tokens."""
        return (
            uncached * self.input
            + read * self.read
            + self.write_cost(written, written_5m, written_1h)
            + output * self.output
        )


def known_lifetimes(written: int, written_5m: int, written_1h: int) -> tuple[int, int]:
    """Both counts, or zeros when they cannot be parts of *written*."""
    if written_5m < 0 or written_1h < 0 or written_5m + written_1h > written:
        return 0, 0
    return written_5m, written_1h


def _write_price(bands: Sequence[RateBand], context: PricingContext, lifetime: int) -> float | None:
    """The price of the bands for this lifetime, or None without exactly one price."""
    context = replace(context, cache_ttl_seconds=lifetime)
    bands = [band for band in bands if band.cache_ttl_seconds == lifetime]
    try:
        band = select_rate_band(bands, context)
    except ValueError:  # Two bands apply, so none of them is the price.
        return None
    return None if band is None else band.cache_write_per_mtok


def request_rates(
    bands: Sequence[RateBand],
    context: PricingContext,
    *,
    provider: str,
    input_rate: float,
    output_rate: float,
    read_rate: float | None,
    write_rate: float | None,
    unknown_read: float = 1.0,
    unknown_write: float = 1.0,
    unit: float = 1.0,
) -> RequestRates:
    """The prices for one request. Its *context* has the size of the whole prompt.

    The given rates count where no band of the catalog does. A band has prices per
    million tokens, which are divided by *unit*. Without a price for cached tokens,
    the last two multiples of the input price count.
    """
    band = _long_prompt_band(bands, context)
    if band is not None:
        input_rate, output_rate = band.input_per_mtok / unit, band.output_per_mtok / unit
        read, write = band.cache_read_per_mtok, band.cache_write_per_mtok
        read_rate = None if read is None else read / unit
        write_rate = None if write is None else write / unit
    if write_rate is None:
        write_rate = input_rate * unknown_write
    short = _write_price(bands, context, FIVE_MINUTES)
    long = _write_price(bands, context, ONE_HOUR)
    if long is not None:
        long_rate = long / unit
    elif provider in _ONE_HOUR_MULTIPLE:
        long_rate = input_rate * _ONE_HOUR_MULTIPLE[provider]
    else:
        long_rate = write_rate
    return RequestRates(
        input=input_rate,
        output=output_rate,
        read=input_rate * unknown_read if read_rate is None else read_rate,
        write=write_rate,
        write_5m=write_rate if short is None else short / unit,
        write_1h=long_rate,
    )


def model_rates(info: ModelInfo, prompt_tokens: int) -> RequestRates:
    """The prices of *info* in USD per million tokens."""
    return request_rates(
        info.rate_bands,
        PricingContext(max(0, int(prompt_tokens))),
        provider=info.provider,
        input_rate=info.input_per_mtok,
        output_rate=info.output_per_mtok,
        read_rate=info.cache_read_per_mtok,
        write_rate=info.cache_write_per_mtok,
        unknown_read=0.1,  # These two as in `tokenpak.models.estimate_cost`.
        unknown_write=1.25,
    )


class RateTable:
    """The prices for many requests. It looks up each price step of a model once."""

    def __init__(self) -> None:
        self._models: dict[str, tuple[ModelInfo, list[int]]] = {}
        self._rates: dict[tuple[str, int], RequestRates] = {}

    def rates(self, model: str, prompt_tokens: int) -> RequestRates:
        """USD per million tokens for a prompt of this size, cached tokens included."""
        if model not in self._models:
            info = get_registry().resolve(model)
            limits = {
                limit
                for band in info.rate_bands
                for limit in (band.min_input_tokens, band.max_input_tokens)
                if limit is not None
            }
            self._models[model] = (info, sorted(limits))
        info, steps = self._models[model]
        key = (model, bisect_right(steps, prompt_tokens))
        if key not in self._rates:
            self._rates[key] = model_rates(info, prompt_tokens)
        return self._rates[key]
