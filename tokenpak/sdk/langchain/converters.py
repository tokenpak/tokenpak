# SPDX-License-Identifier: Apache-2.0
"""Convert LangChain documents without erasing their identity or source metadata."""

import math
from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, is_dataclass, replace
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_text


@dataclass
class Block:
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    priority: float = 1.0
    source: Optional[str] = None
    token_count: Optional[int] = None
    _document: Any = field(default=None, repr=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content": self.content,
            "metadata": deepcopy(self.metadata),
            "priority": self.priority,
            "source": self.source,
        }


def doc_to_block(doc: Any) -> Block:
    if isinstance(doc, Mapping):
        content = doc.get("page_content", "")
        metadata = doc.get("metadata")
    else:
        content = doc if isinstance(doc, str) else doc.page_content
        metadata = getattr(doc, "metadata", None)
    check_text(content, "page_content")
    metadata = deepcopy(dict(metadata or {}))
    score = metadata.get(
        "score", metadata.get("relevance_score", metadata.get("tokenpak_priority", 1.0))
    )
    try:
        priority = 1.0 if score is None else float(score)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Document score must be a finite number") from exc
    if not math.isfinite(priority):
        raise ValueError("Document score must be a finite number")
    return Block(content, metadata, priority, metadata.get("source"), _document=doc)


def block_to_doc(block: Block) -> Any:
    meta = deepcopy(block.metadata)
    if block.source:
        meta["source"] = block.source
    meta["tokenpak_priority"] = block.priority
    fields = {"page_content": block.content, "metadata": meta}
    doc = block._document
    if isinstance(doc, Mapping):
        return {**doc, **fields}
    if isinstance(doc, str):
        return block.content
    if doc is None:
        return SimpleNamespace(**fields)
    if callable(getattr(doc, "model_copy", None)):
        return doc.model_copy(update=fields)
    if is_dataclass(doc) and not isinstance(doc, type):
        return replace(doc, **fields)
    result = copy(doc)
    result.page_content = block.content
    result.metadata = meta
    return result


def docs_to_blocks(docs: List[Any]) -> List[Block]:
    return [doc_to_block(d) for d in docs]


def blocks_to_docs(blocks: List[Block]) -> List[Any]:
    return [block_to_doc(b) for b in blocks]


__all__ = ["Block", "block_to_doc", "blocks_to_docs", "doc_to_block", "docs_to_blocks"]
