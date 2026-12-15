# SPDX-License-Identifier: Apache-2.0
"""Combine ranked evidence from several indexes within one rendered budget."""

from __future__ import annotations

import asyncio
import math
from itertools import islice, zip_longest
from typing import Any

from tokenpak.core._limits import check_count, check_fraction

from .converters import LlamaBlock, llamaindex_node_to_block, llamaindex_nodes_to_blocks
from .query_engine import _dispatch, _retrieval, _token_report
from .synthesizer import TokenPakSynthesizer

_Outcome = tuple[str, list[LlamaBlock], str | None]


class MultiIndexFusion:
    """Use retrieval where available, with explicit reporting for partial failures."""

    def __init__(
        self,
        indexes: dict[str, Any],
        budget: int = 6000,
        strategy: str = "rank",
        weights: dict[str, float] | None = None,
        top_k_per_index: int = 5,
        keep_headers: bool = True,
        keep_code: bool = True,
    ) -> None:
        if not indexes:
            raise ValueError("At least one index must be provided.")
        if strategy not in ("rank", "round_robin", "weighted"):
            raise ValueError("strategy must be rank, round_robin or weighted")
        check_count(top_k_per_index, "top_k_per_index")
        self.indexes = dict(indexes)
        self.budget = budget
        self.strategy = strategy
        if weights is None:
            weights = {name: 1.0 / len(indexes) for name in indexes}
        for value in weights.values():
            check_fraction(value, "weights")
        if weights.keys() != indexes.keys() or not math.isclose(sum(weights.values()), 1.0):
            raise ValueError("weights must cover each index and sum to one")
        self.weights = dict(weights)
        self.top_k_per_index = top_k_per_index
        self._synthesizer = TokenPakSynthesizer(
            budget=budget,
            keep_headers=keep_headers,
            keep_code=keep_code,
        )

    def query(self, query_str: str, **kwargs: Any) -> dict[str, Any]:
        results = []
        for name, engine in self.indexes.items():
            if not self.top_k_per_index or not self.budget:
                results.append((name, [], None))
                continue
            try:
                fetch, question = _retrieval(engine, query_str)
                raw = fetch(question, **kwargs) if fetch else engine.query(query_str, **kwargs)
                results.append((name, self._extract_nodes(raw, name), None))
            except Exception as exc:
                results.append((name, [], type(exc).__name__))
        return self._fuse_and_compress(query_str, results)

    async def aquery(self, query_str: str, **kwargs: Any) -> dict[str, Any]:
        async def _query_one(name: str, engine: Any) -> _Outcome:
            if not self.top_k_per_index or not self.budget:
                return name, [], None
            try:
                fetch, question = _retrieval(engine, query_str, asynchronous=True)
                if fetch:
                    raw = await _dispatch(engine, "retrieve", question, **kwargs)
                else:
                    raw = await _dispatch(engine, "query", query_str, **kwargs)
                return name, self._extract_nodes(raw, name), None
            except Exception as exc:
                return name, [], type(exc).__name__

        results = await asyncio.gather(*(_query_one(k, v) for k, v in self.indexes.items()))
        return self._fuse_and_compress(query_str, list(results))

    def _metadata(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "index_count": len(self.indexes),
            "index_names": list(self.indexes),
            "top_k_per_index": self.top_k_per_index,
        }

    def query_as_tokenpak(self, query_str: str, **kwargs: Any) -> dict[str, Any]:
        return {**self.query(query_str, **kwargs), "metadata": self._metadata()}

    async def aquery_as_tokenpak(self, query_str: str, **kwargs: Any) -> dict[str, Any]:
        return {**await self.aquery(query_str, **kwargs), "metadata": self._metadata()}

    def _extract_nodes(self, raw: Any, name: str) -> list[LlamaBlock]:
        if raw is None:
            return []
        if isinstance(raw, dict) and "source_nodes" in raw:
            nodes = raw["source_nodes"]
        elif hasattr(raw, "source_nodes"):
            nodes = raw.source_nodes
        elif isinstance(raw, (list, tuple)) or hasattr(raw, "__next__"):
            nodes = raw
        elif isinstance(raw, dict) and ("text" in raw or "content" in raw):
            nodes = [raw]
        else:
            nodes = [{"id": f"{name}_response", "text": str(raw), "metadata": {"source": name}}]
        result = []
        for node in islice(nodes or [], self.top_k_per_index):
            block = llamaindex_node_to_block(node)
            block.metadata["_fusion_source"] = name
            if self.strategy == "weighted":
                block.quality *= self.weights[name]
            result.append(block)
        return result

    def _fuse_and_compress(self, query: str, results: list[_Outcome]) -> dict[str, Any]:
        errors = {name: error for name, _, error in results if error is not None}
        if len(errors) == len(results):
            raise RuntimeError(f"All indexes failed: {errors}")
        sources = {name: len(blocks) for name, blocks, _ in results}
        groups = [blocks for _, blocks, _ in results]
        if self.strategy == "round_robin":
            ordered = [b for row in zip_longest(*groups) for b in row if b is not None]
        else:
            ordered = sorted(
                (b for group in groups for b in group),
                key=lambda b: b.quality,
                reverse=True,
            )
        used: set[str] = set()
        for position, block in enumerate(ordered):
            if block.id in used:
                block.metadata["_original_id"] = block.id
                block.id = f"{block.metadata['_fusion_source']}:{block.id}:{position}"
                while block.id in used:
                    block.id += "_"
            used.add(block.id)
        selected, context = self._synthesizer._select(query, ordered, preserve_order=True)
        return {
            "query": query,
            "context": context,
            "errors": errors,
            "sources": sources,
            "blocks": [b.to_tokenpak_dict() for b in selected],
            "tokens": _token_report(self._synthesizer.last_stats, self.budget),
        }


__all__ = ["LlamaBlock", "MultiIndexFusion", "TokenPakSynthesizer", "llamaindex_nodes_to_blocks"]
