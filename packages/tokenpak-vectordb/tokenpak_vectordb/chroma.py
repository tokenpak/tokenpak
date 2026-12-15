"""
TokenPak adapter for Chroma vector database (bonus adapter).

Converts Chroma query results into TokenPak VectorBlocks.
Works with chromadb v0.4+.

Usage:
    import chromadb
    from tokenpak_vectordb import ChromaAdapter

    client = chromadb.Client()
    collection = client.get_collection("docs")
    adapter = ChromaAdapter(collection)

    query_embedding = [0.1, 0.2, ...]
    blocks = adapter.query_as_blocks(query_embedding, limit=10)

    # Or with text query (uses Chroma's built-in embedding)
    blocks = adapter.query_as_blocks("What is TokenPak?", limit=10)
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Sequence

from .base import BatchQueryResult, VectorBlock, VectorDBAdapter


class ChromaAdapter(VectorDBAdapter):
    """
    Adapter for Chroma Collection → TokenPak VectorBlocks.

    Chroma returns results as parallel lists:
      - ids: List[List[str]]
      - documents: List[List[str]]
      - distances: List[List[float]]  (lower = more similar)
      - metadatas: List[List[dict]]

    Distance mapping:
      - L2 distance: quality = 1 / (1 + distance)
      - Cosine distance: quality = 1 - distance/2 (0=identical, 2=opposite)
    """

    source_type = "chroma"

    def __init__(
        self,
        collection: Any,
        content_field: str = "text",
        default_block_type: str = "evidence",
        default_limit: int = 10,
        distance_metric: str = "l2",
    ):
        """
        Args:
            collection: chromadb.Collection object
            content_field: Metadata key for document text (if not in documents)
            default_block_type: Default TokenPak block type
            default_limit: Default result limit
            distance_metric: "l2" (default), "cosine", or "ip" (inner product)
        """
        super().__init__(
            default_block_type=default_block_type,
            default_limit=default_limit,
            content_field=content_field,
        )
        self._collection = collection
        self.distance_metric = distance_metric.lower()
        if self.distance_metric not in ("cosine", "l2", "ip"):
            raise ValueError("distance_metric must be cosine, l2 or ip")
        self.collection_name = getattr(collection, "name", "chroma")

    def query_as_blocks(
        self,
        query: Any,
        limit: int | None = None,
        block_type: str | None = None,
        where: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> List[VectorBlock]:
        """
        Query Chroma and return results as VectorBlocks.

        Args:
            query: Query embedding (list of floats) or text string
            limit: Max results
            block_type: TokenPak block type override
            where: Chroma metadata filter dict
            **kwargs: Extra args passed to collection.query()

        Returns:
            List[VectorBlock] ordered by descending quality
        """
        if where is not None:
            kwargs["where"] = where
        return self.batch_query_as_blocks([query], limit, block_type, strict=True, **kwargs)[0]

    def batch_query_as_blocks(
        self,
        queries: Sequence[Any],
        limit: int | None = None,
        block_type: str | None = None,
        *,
        strict: bool = False,
        **kwargs: Any,
    ) -> BatchQueryResult:
        """Submit text and vector batches separately, keeping original positions."""
        t0 = time.monotonic()
        n = self._limit(limit)
        batch = BatchQueryResult(list(queries), [])
        batch.results = [[] for _ in batch.queries]
        groups: dict[str, list[int]] = {}
        if n:
            for i, query in enumerate(batch.queries):
                key = "query_texts" if isinstance(query, str) else "query_embeddings"
                groups.setdefault(key, []).append(i)
        for key, positions in groups.items():
            request = {
                "include": ["documents", "distances", "metadatas"],
                **kwargs,
                "n_results": n,
                key: [batch.queries[i] for i in positions],
            }
            try:
                response = self._collection.query(**request)
            except Exception as exc:
                if strict:
                    raise
                batch.errors.update({i: type(exc).__name__ for i in positions})
                continue
            for row, position in enumerate(positions):
                try:
                    batch.results[position] = self._row(
                        response, row, n, block_type or self.default_block_type
                    )
                except Exception as exc:
                    if strict:
                        raise
                    batch.errors[position] = type(exc).__name__
        batch.elapsed_ms = (time.monotonic() - t0) * 1000
        return batch

    def _row(
        self,
        response: dict[str, Any],
        row: int,
        limit: int,
        block_type: str,
    ) -> list[VectorBlock]:
        ids = response.get("ids")
        if ids is None or row >= len(ids):
            raise ValueError("Chroma response missing query row")

        def value(key: str, index: int) -> Any:
            column = response.get(key)
            if column is None or len(column) <= row or column[row] is None:
                return None
            return column[row][index] if index < len(column[row]) else None

        blocks = []
        for i, result_id in enumerate(ids[row]):
            block = self._result_to_block(
                {
                    "id": result_id,
                    "document": value("documents", i),
                    "distance": value("distances", i),
                    "metadata": value("metadatas", i),
                },
                block_type,
            )
            if block is not None:
                blocks.append(block)
        return sorted(blocks, key=lambda b: b.quality, reverse=True)[:limit]

    def _result_to_block(
        self,
        result: Any,
        block_type: str,
    ) -> Optional[VectorBlock]:
        """Convert a Chroma result dict to VectorBlock."""
        result_id = str(result.get("id", "unknown"))
        document = result.get("document", "")
        distance = result.get("distance")
        metadata = dict(result.get("metadata", {}) or {})

        # Content: prefer document field, fall back to metadata
        if document:
            content = document
        else:
            content = self._extract_content(metadata)

        quality = self._chroma_distance_to_quality(float(distance)) if distance is not None else 0.5

        clean_meta = {
            k: v for k, v in metadata.items() if k not in (self.content_field, "text", "content")
        }

        return VectorBlock(
            id=result_id,
            content=content,
            block_type=block_type,
            quality=quality,
            metadata=clean_meta,
            provenance=self._make_provenance(
                result_id,
                extra={
                    "collection": self.collection_name,
                    "raw_distance": distance,
                    "distance_metric": self.distance_metric,
                },
            ),
        )

    def _chroma_distance_to_quality(self, distance: float) -> float:
        """Convert Chroma distance to quality score."""
        if self.distance_metric == "cosine":
            # Chroma cosine distance: 0 = identical, 2 = opposite
            return self._score_to_quality(1.0 - distance / 2.0)
        elif self.distance_metric == "ip":
            # Inner product: higher is better; Chroma stores as negative distance
            # quality = sigmoid(-distance) ≈ 1/(1+e^distance)
            return self._sigmoid(-distance)
        else:
            # L2: lower distance = better quality; quality = 1/(1+d)
            return self._score_to_quality(distance, invert=True)
