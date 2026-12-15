# SPDX-License-Identifier: Apache-2.0
"""LlamaIndex query wrapper and portable evidence export."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from .converters import LlamaBlock, llamaindex_nodes_to_blocks
from .synthesizer import TokenPakSynthesizer


def _retrieval(engine: Any, query: Any, *, asynchronous: bool = False) -> tuple[Any, Any]:
    """Honor native QueryBundle inputs without importing LlamaIndex for duck types."""
    method = getattr(engine, "aretrieve", None) if asynchronous else None
    method = method or getattr(engine, "retrieve", None)
    if any(base.__module__.startswith("llama_index.") for base in type(engine).__mro__):
        from llama_index.core.base.base_query_engine import BaseQueryEngine
        from llama_index.core.schema import QueryBundle

        if getattr(method, "__func__", None) is BaseQueryEngine.retrieve:
            method = None
        if isinstance(query, str):
            query = QueryBundle(query)
    return method, query


async def _dispatch(engine: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Dispatch once, keeping a synchronous backend off the caller's event loop."""
    method = getattr(engine, "a" + name, None)
    if method is not None:
        return await method(*args, **kwargs)
    return await asyncio.to_thread(getattr(engine, name), *args, **kwargs)


def _source_nodes(response: Any) -> list[Any]:
    if isinstance(response, (list, tuple)):
        return list(response)
    if isinstance(response, dict):
        return list(response.get("source_nodes") or [])
    return list(getattr(response, "source_nodes", None) or [])


def _native_node(block: LlamaBlock) -> Any:
    """Update only the selected node copy. Native synthesis still sees IDs and scores."""
    if isinstance(block._raw, dict):
        result = {**deepcopy(block._raw), **block.to_llamaindex_node()}
        if "content" in result:
            result["content"] = block.content
        return result
    result = deepcopy(block._raw)
    node = getattr(result, "node", result)
    if hasattr(node, "set_content"):
        node.set_content(block.content)
    else:
        node.text = block.content
    return result


def _token_report(stats: dict[str, Any], budget: int) -> dict[str, Any]:
    return {
        "input": stats["input_tokens"],
        "output": stats["output_tokens"],
        "context": stats["context_tokens"],
        "budget": budget,
        "ratio": stats["compression_ratio"],
    }


class TokenPakQueryEngine:
    """Compress retrieved evidence before synthesis when the backend exposes both stages.

    Query-only engines delegate unchanged. Their export can compact the returned
    evidence for reuse but cannot reduce an already completed model request.
    """

    def __init__(
        self,
        query_engine: Any,
        budget: int = 4000,
        llm: Any = None,
        keep_headers: bool = True,
        keep_code: bool = True,
    ) -> None:
        self.query_engine = query_engine
        self.budget = budget
        self.llm = llm
        self._synthesizer = TokenPakSynthesizer(
            budget=budget,
            llm=llm,
            keep_headers=keep_headers,
            keep_code=keep_code,
        )
        self._stats: dict[str, Any] = {}

    def _select(self, query: Any, nodes: list[Any], mode: str) -> tuple[list[LlamaBlock], str]:
        blocks = llamaindex_nodes_to_blocks(nodes)
        selected, context = self._synthesizer._select(
            str(getattr(query, "query_str", query)),
            blocks,
            completion=self.llm is not None and mode == "pre_synthesis",
        )
        self._stats = {**self._synthesizer.last_stats, "mode": mode}
        return selected, context

    def query(self, query_str: str, **kwargs: Any) -> Any:
        self._stats = {}
        engine = self.query_engine
        fetch, question = _retrieval(engine, query_str)
        if fetch is None or (
            self.llm is None and not callable(getattr(engine, "synthesize", None))
        ):
            self._stats = {"mode": "passthrough"}
            return engine.query(query_str, **kwargs)
        selected, context = self._select(
            query_str, list(fetch(question, **kwargs)), "pre_synthesis"
        )
        if self.llm is not None:
            return self._synthesizer._call_llm(query_str, context)
        return engine.synthesize(question, [_native_node(b) for b in selected])

    async def aquery(self, query_str: str, **kwargs: Any) -> Any:
        self._stats = {}
        engine = self.query_engine
        fetch, question = _retrieval(engine, query_str, asynchronous=True)
        if fetch is None or (
            self.llm is None
            and not any(
                callable(getattr(engine, name, None)) for name in ("asynthesize", "synthesize")
            )
        ):
            self._stats = {"mode": "passthrough"}
            return await _dispatch(engine, "query", query_str, **kwargs)
        nodes = await _dispatch(engine, "retrieve", question, **kwargs)
        selected, context = self._select(query_str, list(nodes), "pre_synthesis")
        if self.llm is not None:
            return await self._synthesizer._acall_llm(query_str, context)
        return await _dispatch(engine, "synthesize", question, [_native_node(b) for b in selected])

    def _export(
        self,
        query: str,
        nodes: list[Any],
        extra: list[Any] | None,
        raw: Any = None,
    ) -> dict[str, Any]:
        nodes.extend(extra or [])
        if not nodes and raw is not None:
            answer = raw.get("response", raw) if isinstance(raw, dict) else raw
            nodes = [
                {
                    "id": "response_0",
                    "text": str(answer),
                    "metadata": {"source": "query_engine_response"},
                }
            ]
        selected, context = self._select(
            query, nodes, "post_query" if raw is not None else "retrieval"
        )
        return {
            "query": query,
            "context": context,
            "blocks": [block.to_tokenpak_dict() for block in selected],
            "tokens": _token_report(self._stats, self.budget),
            "source_nodes": [block.to_llamaindex_node() for block in selected],
            "raw_response": raw,
        }

    def query_as_tokenpak(
        self,
        query_str: str,
        extra_nodes: list[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Export evidence. Skip answer generation whenever direct retrieval is possible."""
        self._stats = {}
        fetch, question = _retrieval(self.query_engine, query_str)
        if fetch is not None:
            return self._export(query_str, list(fetch(question, **kwargs)), extra_nodes)
        raw = self.query_engine.query(query_str, **kwargs)
        return self._export(query_str, _source_nodes(raw), extra_nodes, raw)

    async def aquery_as_tokenpak(
        self,
        query_str: str,
        extra_nodes: list[Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._stats = {}
        engine = self.query_engine
        fetch, question = _retrieval(engine, query_str, asynchronous=True)
        if fetch is not None:
            nodes = await _dispatch(engine, "retrieve", question, **kwargs)
            return self._export(query_str, list(nodes), extra_nodes)
        raw = await _dispatch(engine, "query", query_str, **kwargs)
        return self._export(query_str, _source_nodes(raw), extra_nodes, raw)

    @property
    def compression_stats(self) -> dict[str, Any]:
        return self._stats.copy()


__all__ = ["TokenPakQueryEngine", "TokenPakSynthesizer", "llamaindex_nodes_to_blocks"]
