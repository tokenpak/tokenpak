# SPDX-License-Identifier: Apache-2.0
"""What a row of ``requests`` in ``monitor.db`` says about the tokens of a request.

``input_tokens`` is often an estimate from the text of the messages, without the
system prompt and the tools. The ``provider_*`` columns have the counts of the
provider. Every report must prefer these, and must know that providers count cached
tokens in different ways. So the rule is here, for telemetry, the proxy and the CLI.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

#: Whether the input count of a provider has the cached tokens in it. A usage parser in
#: ``tokenpak.services.providers`` declares this when it registers, here too.
INPUT_INCLUDES_CACHE: dict[str, bool] = {
    "anthropic": False,
    "google": True,
    "openai": True,
    "openai-codex": True,
}

USAGE_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "provider_input_tokens",
    "provider_output_tokens",
    "provider_cache_read_tokens",
    "provider_cache_creation_tokens",
    "provider_usage_source",
    "provider_usage_provider",
)

#: How long the provider keeps the tokens written to its cache. Parts of
#: ``cache_creation_tokens``, for a provider that tells.
LIFETIME_COLUMNS = (
    "cache_creation_ephemeral_5m_tokens",
    "cache_creation_ephemeral_1h_tokens",
)


def count(value: object) -> int | None:
    """Accept non-negative SQLite integer counts, including zero."""
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    return None


def measurement(value: object) -> float | None:
    """A finite, non-negative SQLite measurement, or no observation."""
    if isinstance(value, (float, int)) and not isinstance(value, bool) and value >= 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    input_source: str
    output_source: str
    uncached_input: int | None

    @property
    def complete_input(self) -> int | None:
        if (
            self.uncached_input is None
            or self.cache_read_tokens is None
            or self.cache_creation_tokens is None
        ):
            return None
        return self.uncached_input + self.cache_read_tokens + self.cache_creation_tokens


def recorded_usage(row: Mapping[str, object]) -> Usage:
    """Follow the provider registry's cache semantics for observed usage only."""
    observed = row.get("provider_usage_source") == "provider_usage_object"
    provider = row.get("provider_usage_provider")
    inclusive = (
        INPUT_INCLUDES_CACHE.get(provider) if observed and isinstance(provider, str) else None
    )

    def tokens(name: str) -> int | None:
        value = row.get("provider_" + name) if observed else None
        return count(value if value is not None else row.get(name))

    read = tokens("cache_read_tokens")
    write = tokens("cache_creation_tokens")
    output = tokens("output_tokens")
    out_source = (
        "provider" if observed and row.get("provider_output_tokens") is not None else "monitor"
    )

    source = "monitor"
    total = count(row.get("input_tokens"))
    if inclusive is not None and row.get("provider_input_tokens") is not None:
        source = "provider"
        total = count(row.get("provider_input_tokens"))
        if total is not None:
            if inclusive:
                if (read or 0) + (write or 0) > total:
                    total = None  # internally inconsistent provider observation
            elif read is not None and write is not None:
                total += read + write
            else:
                total = None
    # Monitor writers stored the full input in input_tokens, so subtract the
    # cache counts once. A provider total includes the cache counts. The
    # recorded input can be a message-text estimate, smaller than the
    # provider's cache counts for the system prompt and tools; a row whose
    # cache counts exceed its total keeps the separate-count fallback, in
    # which its input counts as uncached.
    uncached = None
    if total is not None and read is not None and write is not None:
        uncached = total - read - write if read + write <= total else total
    elif not row.get("provider_usage_source") and not provider:
        uncached = total
    return Usage(total, output, read, write, source, out_source, uncached)
