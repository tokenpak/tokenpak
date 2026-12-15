"""TokenPakMemory for Semantic Kernel-oriented retrieval and prompt export."""

from __future__ import annotations

import heapq
import re
from collections import OrderedDict, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


@dataclass
class _MemoryEntry:
    collection: str
    id: str
    text: str
    metadata: Dict[str, Any]
    created_at: datetime
    terms: set[str]


class TokenPakMemory:
    """Bounded local memory with exact word and identifier overlap, without embeddings."""

    def __init__(
        self, budget: int = 4000, compaction_mode: str = "balanced", max_entries: int = 100
    ):
        for name, value in (("budget", budget), ("max_entries", max_entries)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
                raise ValueError(f"{name} must be a non-negative integer")
        self.budget = budget
        if compaction_mode not in ("balanced", "whole"):
            raise ValueError("compaction_mode must be 'balanced' or 'whole'")
        self.compaction_mode = compaction_mode
        self.max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str], _MemoryEntry] = OrderedDict()
        self._by_collection: dict[str, dict[str, _MemoryEntry]] = defaultdict(dict)

    async def save_information(
        self,
        collection: str,
        text: str,
        id: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Store or replace one information item in a collection."""
        entry = _MemoryEntry(
            collection=collection,
            id=id,
            text=text,
            metadata=deepcopy(metadata or {}),
            terms=self._terms(text),
            created_at=datetime.now(timezone.utc),
        )

        existing = self._by_collection.get(collection, {}).get(id)
        if existing is not None:
            self._remove_entry(existing)
        self._entries[collection, id] = entry
        self._by_collection[collection][id] = entry
        self._enforce_capacity()

    async def get_information(
        self,
        collection: str,
        query: str,
        limit: int = 5,
        min_relevance_score: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """Retrieve relevant entries for a collection ordered by score."""
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        if (
            isinstance(min_relevance_score, bool)
            or not isinstance(min_relevance_score, (int, float))
            or not 0 <= min_relevance_score <= 1
        ):
            raise ValueError("min_relevance_score must be between 0 and 1")
        if limit <= 0:
            return []
        terms = self._terms(query)
        scores = (
            (self._score(terms, entry), entry)
            for entry in self._by_collection.get(collection, {}).values()
        )
        best = heapq.nlargest(
            limit,
            (pair for pair in scores if pair[0] >= min_relevance_score),
            key=lambda pair: pair[0],
        )
        return [
            {
                "id": entry.id,
                "text": entry.text,
                "metadata": deepcopy(entry.metadata),
                "collection": entry.collection,
                "relevance_score": score,
                "created_at": entry.created_at,
            }
            for score, entry in best
        ]

    def to_prompt(self, collection: Optional[str] = None) -> str:
        """Export memory as budget-capped plain text for prompting."""
        source = (
            self._entries.values()
            if collection is None
            else self._by_collection.get(collection, {}).values()
        )

        lines: List[str] = []
        budget_chars = self.budget * 4
        running = 0

        for entry in source:
            line = f"[{entry.collection}/{entry.id}] {entry.text}"
            remaining = budget_chars - running - int(bool(lines))
            if remaining <= 0:
                break
            if len(line) > remaining:
                if self.compaction_mode == "whole":
                    continue
                if remaining > 3:
                    lines.append(line[: remaining - 3] + "...")
                break
            running += len(line) + int(bool(lines))
            lines.append(line)

        return "\n".join(lines)

    def clear(self, collection: Optional[str] = None) -> None:
        """Clear all entries or one collection."""
        if collection is None:
            self._entries.clear()
            self._by_collection.clear()
            return

        for entry in list(self._by_collection.get(collection, {}).values()):
            self._remove_entry(entry)

    @property
    def entry_count(self) -> int:
        """Return current entry count across all collections."""
        return len(self._entries)

    def collections(self) -> List[str]:
        """Return sorted names of non-empty collections."""
        return sorted([name for name, values in self._by_collection.items() if values])

    def _remove_entry(self, entry: _MemoryEntry) -> None:
        del self._entries[entry.collection, entry.id]
        entries = self._by_collection[entry.collection]
        del entries[entry.id]
        if not entries:
            del self._by_collection[entry.collection]

    def _enforce_capacity(self) -> None:
        while len(self._entries) > self.max_entries:
            self._remove_entry(next(iter(self._entries.values())))

    @staticmethod
    def _score(terms: set[str], entry: _MemoryEntry) -> float:
        if not terms:
            return 1.0 if entry.text else 0.0
        return len(terms.intersection(entry.terms)) / len(terms)

    @staticmethod
    def _terms(value: str) -> set[str]:
        return set(re.findall(r"\w+", value.casefold()))
