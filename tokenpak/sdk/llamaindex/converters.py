"""
Node ↔ TokenPak Block conversion utilities for LlamaIndex.

Converts between LlamaIndex Node format and TokenPak Block format,
supporting both dict-style nodes and real LlamaIndex TextNode/NodeWithScore
objects when llama-index-core is installed.
"""

from __future__ import annotations

import hashlib
import math
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import estimate

# ---------------------------------------------------------------------------
# Lightweight Block representation (no hard dep on tokenpak-sdk)
# ---------------------------------------------------------------------------


@dataclass
class LlamaBlock:
    """
    Portable Block representation compatible with TokenPak protocol.

    Maps LlamaIndex node data to TokenPak block semantics:
      - id          → node id
      - content     → node text
      - quality     → retrieval score (0-1)
      - tokens      → estimated token count
      - metadata    → node metadata
      - provenance  → source info (document, page, etc.)
    """

    id: str
    content: str
    block_type: str = "evidence"
    quality: float = 1.0
    tokens: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)
    compressed: bool = False
    _original_tokens: int = 0  # before compression

    _raw: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        check_text(self.content, "content")
        check_count(self.tokens, "tokens")
        if (
            isinstance(self.quality, bool)
            or not isinstance(self.quality, (int, float))
            or not math.isfinite(self.quality)
        ):
            raise ValueError("Node quality must be finite")
        if not self.tokens:
            self.tokens = _estimate_tokens(self.content)
        if not self._original_tokens:
            self._original_tokens = self.tokens

    def to_llamaindex_node(self) -> Dict[str, Any]:
        """Export as LlamaIndex-compatible dict."""
        return block_to_llamaindex_node(self)

    def to_tokenpak_dict(self) -> Dict[str, Any]:
        """Export as TokenPak wire format."""
        return {
            "type": self.block_type,
            "id": self.id,
            "content": self.content,
            "quality": self.quality,
            "tokens": self.tokens,
            "metadata": deepcopy(self.metadata),
            "provenance": deepcopy(self.provenance),
            "compressed": self.compressed,
        }


# Also export as Node for backward compatibility
Node = LlamaBlock


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    """Estimate token count (1 token ≈ 4 chars). Fast, no imports."""
    return estimate(text)


def _make_node_id(text: str, metadata: Dict[str, Any]) -> str:
    """Stable ID from content hash."""
    source = metadata.get("file_name") or metadata.get("source") or metadata.get("url") or ""
    digest = hashlib.sha256(f"{len(str(source))}:{source}{text}".encode()).hexdigest()[:16]
    return f"node_{digest}"


# ---------------------------------------------------------------------------
# LlamaIndex Node → LlamaBlock
# ---------------------------------------------------------------------------


def llamaindex_node_to_block(
    node: Any,
    block_type: str = "evidence",
    block_id: Optional[str] = None,
) -> LlamaBlock:
    """
    Convert a LlamaIndex node to a LlamaBlock.

    Accepts:
      - dict: {text, id, metadata, score?, node_type?}
      - llama_index TextNode / NodeWithScore objects (when installed)
    """
    raw = node
    score = getattr(node, "score", None)
    if hasattr(node, "node") and hasattr(node, "score"):
        node = node.node

    if isinstance(node, dict):
        text = node.get("text", node.get("content", ""))
        metadata = deepcopy(dict(node.get("metadata") or {}))
        node_id = node.get("id", node.get("node_id", node.get("id_")))
        if score is None:
            score = node.get("score")
    else:
        text = getattr(node, "text", None)
        if text is None:
            text = node.get_content()
        metadata = deepcopy(dict(getattr(node, "metadata", None) or {}))
        node_id = getattr(node, "node_id", None)
    check_text(text, "text")
    if block_id is not None:
        node_id = block_id
    if node_id is None or node_id == "":
        node_id = _make_node_id(text, metadata)
    saved_score = metadata.pop("_tokenpak_quality", 1.0)
    compressed = metadata.pop("_tokenpak_compressed", False)
    metadata.pop("_tokenpak_tokens", None)
    provenance: Dict[str, Any] = {
        "source_type": metadata.pop("source_type", "llamaindex"),
        "retrieved_at": metadata.pop("retrieved_at", None)
        or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    for key in ("file_name", "file_path", "url", "source", "doc_id", "page_label"):
        if key in metadata:
            provenance[key] = metadata.pop(key)

    return LlamaBlock(
        id=str(node_id),
        content=str(text),
        block_type=block_type,
        quality=float(saved_score if score is None else score),
        compressed=bool(compressed),
        _raw=raw,
        metadata=metadata,
        provenance=provenance,
    )


def block_to_llamaindex_node(block: LlamaBlock, **extra_metadata) -> Dict[str, Any]:
    """Convert a LlamaBlock back to LlamaIndex node dict format."""
    metadata = {
        **block.metadata,
        **block.provenance,
        **extra_metadata,
        "_tokenpak_quality": block.quality,
        "_tokenpak_compressed": block.compressed,
        "_tokenpak_tokens": block.tokens,
    }
    return {
        "id": block.id,
        "text": block.content,
        "metadata": deepcopy(metadata),
    }


def llamaindex_nodes_to_blocks(
    nodes: List[Any],
    block_type: str = "evidence",
) -> List[LlamaBlock]:
    """Batch convert LlamaIndex nodes to LlamaBlocks."""
    return [llamaindex_node_to_block(n, block_type=block_type) for n in nodes]


def blocks_to_llamaindex_nodes(blocks: List[LlamaBlock]) -> List[Dict[str, Any]]:
    """Batch convert LlamaBlocks to LlamaIndex node dicts."""
    return [block_to_llamaindex_node(b) for b in blocks]


__all__ = [
    "LlamaBlock",
    "Node",
    "block_to_llamaindex_node",
    "blocks_to_llamaindex_nodes",
    "llamaindex_node_to_block",
    "llamaindex_nodes_to_blocks",
]
