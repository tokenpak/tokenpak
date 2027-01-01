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
from typing import Container, Mapping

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


#: Who caused the cache reads of a request. ``proxy``: a cache marker that TokenPak
#: set. ``client``: a marker of the client. ``provider_auto``: the provider caches on
#: its own. Only ``proxy`` is a saving of TokenPak.
ORIGINS = ("proxy", "client", "provider_auto", "unknown")

#: With these origins the body was changed by TokenPak, so ``compressed_tokens`` is what
#: compression removed. In another row it is only the difference of two estimates.
COMPRESSION_ORIGINS = ("proxy", "provider_auto")


#: What :func:`removed_tokens` reads.
REMOVED_COLUMNS = ("compressed_tokens", "proxy_compressed_tokens", "cache_origin")


def origin_sql(columns: Container[str]) -> str:
    """SQL for one of :data:`ORIGINS`. *columns* are those of the table, in lower case."""
    if "cache_origin" not in columns:
        return "'unknown'"
    known = ", ".join(f"'{name}'" for name in ORIGINS)
    return f"CASE WHEN cache_origin IN ({known}) THEN cache_origin ELSE 'unknown' END"


def cache_read_sql(columns: Container[str]) -> str:
    """SQL for the ``cache_read_tokens`` of :func:`recorded_usage`, or NULL."""
    read = "cache_read_tokens"
    if "provider_usage_source" in columns and "provider_cache_read_tokens" in columns:
        read = (
            "CASE WHEN provider_usage_source = 'provider_usage_object'"
            " AND provider_cache_read_tokens IS NOT NULL"
            f" THEN provider_cache_read_tokens ELSE {read} END"
        )
    return f"CASE WHEN typeof({read}) = 'integer' AND {read} >= 0 THEN {read} END"


def removed_sql(columns: Container[str]) -> str:
    """SQL for the input tokens that compression by TokenPak removed, never NULL.

    ``proxy_compressed_tokens`` says it. Rows of older versions do not have this
    count, so for them the origin decides whether ``compressed_tokens`` is one. Before
    the origin was recorded, each row was one that TokenPak changed.
    """
    parts = []
    if "proxy_compressed_tokens" in columns:
        parts.append(
            "WHEN typeof(proxy_compressed_tokens) = 'integer' AND proxy_compressed_tokens >= 0"
            " THEN proxy_compressed_tokens"
        )
    if "compressed_tokens" in columns:
        changed = ""
        if "cache_origin" in columns:
            names = ", ".join(f"'{name}'" for name in COMPRESSION_ORIGINS)
            changed = f" AND cache_origin IN ({names})"
        parts.append(
            "WHEN typeof(compressed_tokens) = 'integer' AND compressed_tokens > 0"
            f"{changed} THEN compressed_tokens"
        )
    return f"(CASE {' '.join(parts)} ELSE 0 END)" if parts else "0"


def removed_tokens(row: Mapping[str, object]) -> int | None:
    """The same count as :func:`removed_sql`, or None if the row does not say it.

    *row* has the columns :data:`REMOVED_COLUMNS` that its table has.
    """
    removed = count(row.get("proxy_compressed_tokens"))
    if removed is None:
        removed = count(row.get("compressed_tokens"))
        if removed and "cache_origin" in row and row["cache_origin"] not in COMPRESSION_ORIGINS:
            return 0
    return removed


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
