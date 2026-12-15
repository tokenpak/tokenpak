"""
TokenPakIndex — Index wrapper with automatic node compression.

Wraps a LlamaIndex index and adds TokenPak compression to retrieval.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text

from .converters import blocks_to_llamaindex_nodes, llamaindex_nodes_to_blocks
from .query_engine import TokenPakQueryEngine
from .synthesizer import TokenPakSynthesizer


def _as_document(value: Any, document_type: type) -> Any:
    """Normalize a mapping for the native index without rewriting supplied Documents."""
    if not isinstance(value, Mapping):
        return value
    fields = deepcopy(dict(value))
    if "content" in fields:
        content = fields.pop("content")
        if "text" in fields and fields["text"] != content:
            raise ValueError("Document text and content disagree")
        fields["text"] = content
    if "text" in fields:
        check_text(fields["text"], "document text")
    elif "text_resource" not in fields:
        raise ValueError("Document mapping needs text, content or text_resource")
    for alias in ("id", "node_id", "doc_id"):
        if alias in fields:
            identifier = fields.pop(alias)
            if identifier is None:
                continue
            if "id_" in fields and str(fields["id_"]) != str(identifier):
                raise ValueError("Conflicting document identifiers")
            fields["id_"] = str(identifier)
    if fields.get("id_") is not None:
        fields["id_"] = str(fields["id_"])
    return document_type(**fields)


class TokenPakIndex:
    """
    LlamaIndex Index wrapper with TokenPak compression.

    Compresses retrieved nodes during query execution to reduce
    token costs while preserving answer quality.

    Usage:
        # Wrap an existing index
        tp_index = TokenPakIndex(existing_index, budget=4000)
        engine = tp_index.as_query_engine()
        response = engine.query("What is TokenPak?")

        # Or build from documents (requires llama-index-core)
        tp_index = TokenPakIndex.from_documents(docs, budget=2000)
    """

    def __init__(
        self,
        index: Any,
        budget: int = 2000,
        keep_headers: bool = True,
        keep_code: bool = True,
    ):
        """
        Args:
            index: LlamaIndex index instance.
            budget: Max tokens for compressed query context.
            keep_headers: Preserve markdown headers.
            keep_code: Preserve code blocks verbatim.
        """
        check_count(budget, "budget")
        self.index = index
        self.budget = budget
        self.keep_headers = keep_headers
        self.keep_code = keep_code

    @classmethod
    def from_documents(
        cls,
        documents: List[Any],
        budget: int = 2000,
        index_class: Optional[Any] = None,
        **index_kwargs,
    ) -> "TokenPakIndex":
        """
        Create a TokenPakIndex from documents.

        Args:
            documents: Native Documents or dicts with text or content, optional
                id and metadata. Custom index classes receive the original objects.
            budget: Max tokens for compressed query context.
            index_class: LlamaIndex index class (e.g. VectorStoreIndex).
                         Auto-detected if llama-index-core is installed.
            **index_kwargs: Additional kwargs passed to the index constructor.

        Returns:
            TokenPakIndex wrapping the built index.
        """
        check_count(budget, "budget")
        keep_headers = index_kwargs.pop("keep_headers", True)
        keep_code = index_kwargs.pop("keep_code", True)
        if index_class is None or getattr(index_class, "__module__", "").startswith("llama_index."):
            try:
                from llama_index.core import Document, VectorStoreIndex
            except ImportError:
                raise ImportError(
                    "llama-index-core is required for from_documents(). "
                    "Install it with: pip install llama-index-core"
                )

            if index_class is None:
                index_class = VectorStoreIndex
            documents = [_as_document(item, Document) for item in documents]

        index = index_class.from_documents(documents, **index_kwargs)
        return cls(index=index, budget=budget, keep_headers=keep_headers, keep_code=keep_code)

    def as_query_engine(self, **kwargs) -> "TokenPakQueryEngine":
        """
        Get a TokenPakQueryEngine backed by this index.

        Args:
            **kwargs: Passed to the underlying index's as_query_engine().

        Returns:
            TokenPakQueryEngine with compression enabled.
        """
        if self.index is None:
            raise ValueError("No index available. Supply an index or use from_documents().")
        base_engine = self.index.as_query_engine(**kwargs)
        return TokenPakQueryEngine(
            query_engine=base_engine,
            budget=self.budget,
            keep_headers=self.keep_headers,
            keep_code=self.keep_code,
        )

    def as_retriever(self, **kwargs) -> Any:
        """Get underlying retriever (no compression — use as_query_engine for that)."""
        if self.index is None:
            raise RuntimeError(
                "No index available. Use from_documents() or wrap an existing index."
            )
        return self.index.as_retriever(**kwargs)

    def compress_nodes(self, nodes: List[Any]) -> List[Dict[str, Any]]:
        """
        Compress a list of nodes to fit within budget.

        Useful for custom retrieval pipelines.

        Args:
            nodes: LlamaIndex nodes (dict or TextNode/NodeWithScore).

        Returns:
            Compressed nodes as LlamaIndex-compatible dicts.
        """
        synthesizer = TokenPakSynthesizer(
            budget=self.budget,
            keep_code=self.keep_code,
            keep_headers=self.keep_headers,
            system_prompt_reserve=0,
        )
        blocks = llamaindex_nodes_to_blocks(nodes)
        compressed = synthesizer._compress_blocks(blocks)
        return blocks_to_llamaindex_nodes(compressed)


__all__ = [
    "TokenPakIndex",
    "TokenPakQueryEngine",
    "TokenPakSynthesizer",
    "blocks_to_llamaindex_nodes",
    "llamaindex_nodes_to_blocks",
]
