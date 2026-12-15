# SPDX-License-Identifier: Apache-2.0
"""Budgeted evidence selection for LlamaIndex and direct completion calls."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from tokenpak.core._limits import check_count
from tokenpak.sdk._context import estimate, fit_document

from .converters import LlamaBlock, blocks_to_llamaindex_nodes, llamaindex_nodes_to_blocks


def _header(block: LlamaBlock, index: int) -> str:
    source = (
        block.provenance.get("file_name")
        or block.provenance.get("url")
        or block.provenance.get("source")
        or f"source_{index}"
    )
    score = f" (score: {block.quality:.2f})" if block.quality != 1.0 else ""
    return f"### [{index}] {source}{score}"


def _prompt(query: str, context: str) -> str:
    # A nonempty context already has the question in its heading.
    return (context or f"Question: {query}") + "\n\nAnswer:"


class TokenPakSynthesizer:
    """Fit evidence to a character estimate including rendered source labels.

    With an LLM, the budget also covers the question and answer prefix. Without
    one, synthesize() returns the evidence, its sources and an explicit receipt.
    """

    def __init__(
        self,
        budget: int = 4000,
        llm: Any = None,
        keep_headers: bool = True,
        keep_code: bool = True,
        system_prompt_reserve: int | None = None,
    ) -> None:
        check_count(budget, "budget")
        if system_prompt_reserve is None:
            system_prompt_reserve = min(500, budget // 4)
        check_count(system_prompt_reserve, "system_prompt_reserve")
        if system_prompt_reserve > budget:
            raise ValueError("system_prompt_reserve cannot exceed budget")
        self.budget = budget
        self.llm = llm
        self.keep_headers = keep_headers
        self.keep_code = keep_code
        self.system_prompt_reserve = system_prompt_reserve
        self._effective_budget = budget - system_prompt_reserve
        self._last_stats: dict[str, Any] = {}

    def synthesize(
        self, query: Any, nodes: list[Any], additional_source_nodes: list[Any] | None = None
    ) -> Any:
        query = str(getattr(query, "query_str", query))
        result = self._prepare(query, nodes, additional_source_nodes)
        if self.llm is not None:
            return self._call_llm(query, result["response"])
        return result

    async def asynthesize(
        self, query: Any, nodes: list[Any], additional_source_nodes: list[Any] | None = None
    ) -> Any:
        query = str(getattr(query, "query_str", query))
        result = self._prepare(query, nodes, additional_source_nodes)
        if self.llm is not None:
            return await self._acall_llm(query, result["response"])
        return result

    @property
    def last_stats(self) -> dict[str, Any]:
        return self._last_stats.copy()

    def _prepare(self, query: str, nodes: list[Any], extra: list[Any] | None) -> dict[str, Any]:
        self._last_stats.clear()
        blocks = llamaindex_nodes_to_blocks([*(nodes or []), *(extra or [])])
        selected, context = self._select(query, blocks, completion=self.llm is not None)
        return {
            "response": context,
            "query": query,
            "source_nodes": blocks_to_llamaindex_nodes(selected),
            "compression_stats": self.last_stats,
        }

    def _select(
        self,
        query: str,
        blocks: list[LlamaBlock],
        *,
        completion: bool = False,
        preserve_order: bool = False,
    ) -> tuple[list[LlamaBlock], str]:
        self._last_stats.clear()
        if completion and estimate(_prompt(query, "")) > self._effective_budget:
            raise ValueError("Question exceeds the available prompt budget")
        selected = self._compress_blocks(
            blocks,
            query=query,
            answer=completion,
            preserve_order=preserve_order,
        )
        context = self._blocks_to_context(selected, query)
        original = sum(b.tokens for b in blocks)
        output = sum(b.tokens for b in selected)
        prompt_tokens = estimate(_prompt(query, context) if completion else context)
        if prompt_tokens > self._effective_budget:
            raise ValueError("Rendered context exceeds the available prompt budget")
        self._last_stats = {
            "input_nodes": len(blocks),
            "output_blocks": len(selected),
            "dropped_nodes": len(blocks) - len(selected),
            "input_tokens": original,
            "output_tokens": output,
            "context_tokens": estimate(context),
            "prompt_tokens": prompt_tokens,
            "compression_ratio": output / original if original else 1.0,
        }
        return selected, context

    def _compress_blocks(
        self,
        blocks: list[LlamaBlock],
        *,
        query: str | None = None,
        answer: bool = False,
        preserve_order: bool = False,
    ) -> list[LlamaBlock]:
        """Reserve a useful excerpt per source before assigning spare space by rank."""
        ordered = (
            blocks if preserve_order else sorted(blocks, key=lambda b: b.quality, reverse=True)
        )
        space = self._effective_budget * 4
        if query is not None:
            space -= len(f"## Retrieved Context for: {query}\n\n")
        if answer:
            space -= len("\n\nAnswer:")
        candidates = []
        for block in ordered:
            if space < 4:
                break
            if not block.content:
                continue
            overhead = 0
            if query is not None:
                overhead = len(_header(block, len(candidates) + 1)) + 1
                if candidates:
                    overhead += 2
            # Never promise more than the actual remaining window. A long
            # source label can disqualify its node without displacing the rest.
            available = (space - overhead) // 4
            if available < 1:
                continue
            reserved = min(estimate(block.content), 16, available)
            candidates.append((block, reserved, overhead))
            space -= reserved * 4 + overhead

        result = []
        for block, reserved, overhead in candidates:
            allowance = reserved + space // 4
            text = self._trim_content(block.content, allowance, self.keep_headers, self.keep_code)
            if not text:
                space += reserved * 4 + overhead
                continue
            cost = estimate(text)
            space += (reserved - cost) * 4
            result.append(
                replace(
                    block,
                    content=text,
                    tokens=cost,
                    compressed=block.compressed or text != block.content,
                )
            )
        return result

    @staticmethod
    def _trim_content(
        text: str,
        token_budget: int,
        keep_headers: bool = True,
        keep_code: bool = True,
    ) -> str:
        check_count(token_budget, "token_budget")
        marker = "\n[…compressed by TokenPak…]" if token_budget >= 12 else "..."
        return fit_document(
            text, token_budget, keep_headers=keep_headers, keep_code=keep_code, marker=marker
        )

    @staticmethod
    def _blocks_to_context(blocks: list[LlamaBlock], query: str) -> str:
        if not blocks:
            return ""
        sections = [f"## Retrieved Context for: {query}"]
        sections.extend(f"{_header(b, i)}\n{b.content}" for i, b in enumerate(blocks, 1))
        return "\n\n".join(sections)

    def _call_llm(self, query: str, context: str) -> Any:
        complete = getattr(self.llm, "complete", self.llm)
        return complete(_prompt(query, context))

    async def _acall_llm(self, query: str, context: str) -> Any:
        if callable(getattr(self.llm, "acomplete", None)):
            return await self.llm.acomplete(_prompt(query, context))
        return await asyncio.to_thread(self._call_llm, query, context)


__all__ = [
    "LlamaBlock",
    "TokenPakSynthesizer",
    "blocks_to_llamaindex_nodes",
    "llamaindex_nodes_to_blocks",
]
