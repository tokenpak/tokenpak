"""Thread-safe in-session pack totals and the ten largest block occurrences."""

from __future__ import annotations

import heapq
from collections import defaultdict
from datetime import datetime, timezone
from itertools import chain
from operator import itemgetter
from threading import Lock
from typing import Any

from tokenpak.core._limits import check_count

from .visualization import blocks_to_metadata


class TokenPakAnalytics:
    """Count delivered tokens, preserving the compiler's measurement of separators."""

    def __init__(self) -> None:
        self._lock = Lock()
        self.reset()

    def record_pack(
        self,
        blocks: list[Any],
        budget: int | None = None,
        raw_tokens: int | None = None,
        *,
        delivered_tokens: int | None = None,
    ) -> None:
        """Validate the entire input before advancing any aggregate."""
        meta = blocks_to_metadata(blocks, budget, delivered_tokens=delivered_tokens)
        self._record(meta, raw_tokens)

    def _record(self, meta: dict[str, Any], raw_tokens: int | None) -> None:
        if raw_tokens is not None:
            check_count(raw_tokens, "raw_tokens")
        total = meta["total_tokens"]
        largest = heapq.nlargest(10, meta["blocks"], key=itemgetter("tokens"))
        rows = ({"id": b["id"], "tokens": b["tokens"], "type": b["type"]} for b in largest)
        with self._lock:
            self._pack_count += 1
            self._total_compiled_tokens += total
            self._total_raw_tokens += total if raw_tokens is None else raw_tokens
            for kind, stats in meta["type_distribution"].items():
                self._type_counts[kind] += stats["count"]
                self._type_tokens[kind] += stats["tokens"]
            self._top_blocks = heapq.nlargest(
                10, chain(self._top_blocks, rows), key=itemgetter("tokens")
            )

    def get_report(self) -> dict[str, Any]:
        """Return a detached snapshot. Type percentages use content only."""
        with self._lock:
            before, after = self._total_raw_tokens, self._total_compiled_tokens
            saved = before - after
            content = sum(self._type_tokens.values())
            return {
                "pack_count": self._pack_count,
                "total_tokens_before": before,
                "total_tokens_after": after,
                "tokens_saved": saved,
                "savings_percent": round(saved / before * 100, 1) if before else 0.0,
                "compression_ratio": round(after / before, 3) if before else 1.0,
                "type_distribution": {
                    kind: {
                        "tokens": tokens,
                        "count": self._type_counts[kind],
                        "percent": round(tokens / content * 100, 1) if content else 0,
                    }
                    for kind, tokens in self._type_tokens.items()
                },
                "top_blocks": [row.copy() for row in self._top_blocks],
                "started_at": self._started_at,
            }

    def reset(self) -> None:
        with self._lock:
            self._type_tokens: dict[str, int] = defaultdict(int)
            self._type_counts: dict[str, int] = defaultdict(int)
            self._total_raw_tokens = 0
            self._total_compiled_tokens = 0
            self._pack_count = 0
            self._top_blocks: list[dict[str, Any]] = []
            self._started_at = datetime.now(timezone.utc).isoformat()
