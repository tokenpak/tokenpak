# SPDX-License-Identifier: Apache-2.0
"""Budget-aware retrieval for document objects, mappings and text."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

from tokenpak.core._limits import check_count
from tokenpak.sdk._context import check_rate, estimate, fit_document

from .converters import Block, blocks_to_docs, doc_to_block

__all__ = ("TokenPakRetriever", "blocks_to_docs", "doc_to_block")


class TokenPakRetriever:
    """Select documents in stable score order within a content-only estimate."""

    def __init__(
        self,
        retriever: Any,
        budget: int = 4000,
        avg_tokens_per_char: float = 0.25,
        *,
        keep_headers: bool = True,
        keep_code: bool = True,
        min_score: float | None = None,
    ) -> None:
        check_count(budget, "budget")
        check_rate(avg_tokens_per_char)
        if min_score is not None and not math.isfinite(min_score):
            raise ValueError("min_score must be finite")
        self.retriever = retriever
        self.budget = budget
        self.avg_tokens_per_char = avg_tokens_per_char
        self.keep_headers = keep_headers
        self.keep_code = keep_code
        self.min_score = min_score
        self._compression_stats: dict[str, int] = {}

    def _estimate_tokens(self, text: str) -> int:
        return estimate(text, self.avg_tokens_per_char)

    def _apply_budget(self, blocks: Sequence[Block]) -> list[Block]:
        selected = []
        remaining = self.budget
        for block in sorted(blocks, key=lambda b: b.priority, reverse=True):
            if not remaining or (self.min_score is not None and block.priority < self.min_score):
                break
            content = fit_document(
                block.content,
                remaining,
                rate=self.avg_tokens_per_char,
                keep_headers=self.keep_headers,
                keep_code=self.keep_code,
            )
            if not content:
                continue
            meta = block.metadata
            if content != block.content:
                meta = {
                    **meta,
                    "_tokenpak_compressed": True,
                    "_tokenpak_original_length": len(block.content),
                    "_tokenpak_compressed_length": len(content),
                }
            tokens = self._estimate_tokens(content)
            selected.append(replace(block, content=content, token_count=tokens, metadata=meta))
            remaining -= tokens
        self._compression_stats = {
            "input_docs": len(blocks),
            "output_docs": len(selected),
            "input_tokens": sum(self._estimate_tokens(b.content) for b in blocks),
            "output_tokens": self.budget - remaining,
        }
        return selected

    def _compress_documents(self, docs: Iterable[Any]) -> list[Any]:
        return blocks_to_docs(self._apply_budget([doc_to_block(d) for d in docs]))

    def get_compression_stats(self) -> dict[str, int]:
        """Measured estimates for the last selection, including score filtering."""
        return self._compression_stats.copy()

    def get_relevant_documents(self, query: str, **kwargs: Any) -> list[Any]:
        self._compression_stats.clear()
        fetch = getattr(self.retriever, "invoke", None) or self.retriever.get_relevant_documents
        return self._compress_documents(fetch(query, **kwargs))

    async def aget_relevant_documents(self, query: str, **kwargs: Any) -> list[Any]:
        self._compression_stats.clear()
        fetch = getattr(self.retriever, "ainvoke", None) or getattr(
            self.retriever, "aget_relevant_documents", None
        )
        if fetch is None:
            return await asyncio.to_thread(self.get_relevant_documents, query, **kwargs)
        return self._compress_documents(await fetch(query, **kwargs))

    def invoke(self, input: str, config: Any = None, **kwargs: Any) -> list[Any]:
        if config is not None:
            kwargs["config"] = config
        return self.get_relevant_documents(input, **kwargs)

    async def ainvoke(self, input: str, config: Any = None, **kwargs: Any) -> list[Any]:
        if config is not None:
            kwargs["config"] = config
        return await self.aget_relevant_documents(input, **kwargs)
