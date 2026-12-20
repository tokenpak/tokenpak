# SPDX-License-Identifier: Apache-2.0
"""Who caused the cache reads of a request, and what the request costs."""

from __future__ import annotations

from typing import NamedTuple

from tokenpak.models._cache_pricing import model_rates
from tokenpak.models._registry import get_registry

#: With these keys a request says what the provider must cache. In a text of a message,
#: JSON puts a backslash before each quote, so such a text does not count. A text that is
#: only this word does. It can hide a saving of TokenPak.
_MARKERS = (b'"cache_control"', b'"cachedContent"', b'"cached_content"')


def cache_markers(body: bytes | None) -> int:
    """How many cache markers a request has. This does not parse the body."""
    return sum(body.count(marker) for marker in _MARKERS) if body else 0


def cache_origin(
    *, from_client: int, sent: int, changed: bool, automatic: bool, estimated: bool
) -> str:
    """One of ``tokenpak.core._usage_facts.ORIGINS``.

    *from_client* and *sent* are the markers in the request of the client and in the one
    to the provider. *changed*: TokenPak moved or replaced some. With markers of both,
    nobody can say which one the provider used. So this is ``unknown``, and TokenPak
    takes no credit for it. *automatic*: the provider caches without a marker.
    *estimated*: the provider did not say that it read a cache.
    """
    own = changed or sent > from_client
    if estimated or own and from_client:
        return "unknown"
    if own:
        return "proxy"
    if from_client:
        return "client"
    return "provider_auto" if automatic else "unknown"


def whole_prompt(counted: int, cached: int, *, by_provider: bool) -> int:
    """The tokens of the whole prompt. *cached*: read from and written to a cache.

    The count of a provider has these tokens in it, so a smaller one is wrong. Our own
    estimate, for an answer without a count that we can read, has only the text of the
    messages. Readers of the ledger have the same rule (``tokenpak.core._usage_facts``).
    """
    return max(counted, cached) if by_provider or counted >= cached else counted + cached


class RequestPrice(NamedTuple):
    """USD for one request, at the price for the size of its prompt."""

    cost: float
    #: What the tokens removed by compression would have cost as input.
    removed: float
    #: What the cached tokens would have cost more as normal input.
    cache_reads: float


def price_request(
    model: str,
    *,
    prompt_tokens: int,
    output_tokens: int,
    read: int,
    written: int,
    written_5m: int,
    written_1h: int,
    removed: int,
) -> RequestPrice:
    """*prompt_tokens* is the whole prompt, with the tokens read from and written to a cache."""
    rates = model_rates(get_registry().resolve(model), prompt_tokens)
    cost = rates.cost(
        max(0, prompt_tokens - read - written),
        read,
        written,
        output_tokens,
        written_5m=written_5m,
        written_1h=written_1h,
    )
    million = 1_000_000
    return RequestPrice(
        cost / million,
        removed * rates.input / million,
        max(0.0, read * (rates.input - rates.read) / million),
    )
