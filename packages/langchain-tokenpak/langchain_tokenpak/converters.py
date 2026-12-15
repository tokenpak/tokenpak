"""
Document ↔ TokenPak Block conversion utilities for LangChain.

Converts between LangChain's Document format and TokenPak's Block format
for seamless integration in RAG pipelines.
"""

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from tokenpak.sdk.langchain.converters import doc_to_block


@dataclass
class Block:
    """Minimal Block representation for TokenPak."""

    id: str
    content: str
    metadata: Dict[str, Any]
    block_type: str = "document"
    encoding: str = "utf-8"


def langchain_document_to_block(doc: Any, block_id: Optional[str] = None) -> Block:
    """
    Convert a LangChain Document to a TokenPak Block.

    Args:
        doc: LangChain Document or mapping with 'page_content' and 'metadata'
        block_id: Optional custom block ID (auto-generated if not provided)

    Returns:
        TokenPak Block
    """
    converted = doc_to_block(doc)
    page_content = converted.content
    metadata = converted.metadata
    original_id = doc.get("id") if isinstance(doc, dict) else getattr(doc, "id", None)
    block_id = block_id or original_id or metadata.get("block_id")

    if not block_id:
        import hashlib

        block_id = f"doc_{hashlib.md5(page_content.encode()).hexdigest()[:12]}"

    return Block(
        id=block_id,
        content=page_content,
        metadata=metadata,
        block_type="document",
    )


def block_to_langchain_document(block: Block, **extra_metadata) -> Dict[str, Any]:
    """
    Convert a TokenPak Block back to LangChain Document format.

    Args:
        block: TokenPak Block
        extra_metadata: Additional metadata to merge

    Returns:
        LangChain Document dict
    """
    metadata = deepcopy({**block.metadata, **extra_metadata})
    metadata["block_id"] = block.id
    metadata["block_type"] = block.block_type

    return {
        "page_content": block.content,
        "metadata": metadata,
    }


def langchain_documents_to_blocks(docs: List[Dict[str, Any]]) -> List[Block]:
    """Batch convert LangChain Documents to TokenPak Blocks."""
    return [langchain_document_to_block(doc) for doc in docs]


def blocks_to_langchain_documents(blocks: List[Block]) -> List[Dict[str, Any]]:
    """Batch convert TokenPak Blocks to LangChain Documents."""
    return [block_to_langchain_document(block) for block in blocks]
