"""Regression coverage for real response shapes and request counts."""

from types import SimpleNamespace as NS

import pytest
from tokenpak_vectordb import (
    ChromaAdapter,
    PineconeAdapter,
    QdrantAdapter,
    VectorBlock,
    WeaviateAdapter,
)


def test_zero_and_invalid_limits_never_dispatch():
    fake = NS()
    for adapter in (
        ChromaAdapter(fake),
        PineconeAdapter(fake),
        QdrantAdapter(fake, "c"),
        WeaviateAdapter(fake, "c"),
    ):
        assert adapter.query_as_blocks([1.0], limit=0) == []
        assert adapter.batch_query_as_blocks(["q1", "q2"], limit=0).results == [[], []]
        for bad in (-1, False, 1.25, 2**53):
            with pytest.raises(ValueError, match="limit"):
                adapter.query_as_blocks([1.0], limit=bad)


def test_empty_results_are_distinct_from_failed_batch_items():
    def query(**kwargs):
        if kwargs["vector"] == [1]:
            raise TimeoutError("upstream")
        return NS(matches=[])

    adapter = PineconeAdapter(NS(query=query))
    assert adapter.query_as_blocks([0]) == []
    result = adapter.batch_query_as_blocks(iter([[1], [0]]))
    assert result.results == [[], []]
    assert result.queries == [[1], [0]]
    assert result.errors == {0: "TimeoutError"}
    with pytest.raises(TimeoutError):
        adapter.batch_query_as_blocks([[1]], strict=True)


def test_override_namespace_and_exact_limit_survive_over_returning_provider():
    items = [
        NS(id="low", score=0, metadata={"text": "a"}),
        NS(id="high", score=0.9, metadata={"text": "b"}),
    ]
    adapter = PineconeAdapter(NS(query=lambda **kw: NS(matches=items)), namespace="first")
    out = adapter.query_as_blocks([0], namespace="second", limit=1)
    assert [b.id for b in out] == ["high"]
    assert out[0].provenance["namespace"] == "second"


def test_query_points_only_clients_keep_the_filter_and_original_vector():
    sent = []

    def query_points(**kwargs):
        sent.append(kwargs)
        return NS(points=[NS(id=0, score=0, payload={"page_content": "abcde"})])

    client = QdrantAdapter(NS(query_points=query_points), "files")
    block = client.query_as_blocks([1.0], query_filter="py", limit=2)[0]
    assert block.id == "0" and block.content == "abcde" and block.tokens == 2
    assert sent == [
        {
            "collection_name": "files",
            "query": [1.0],
            "limit": 2,
            "with_payload": True,
            "query_filter": "py",
        }
    ]


def test_chroma_native_batch_reorders_mixed_query_types_without_duplicate_calls():
    calls = []

    def query(n_results, include, **kw):
        calls.append(kw)
        inputs = kw.get("query_texts", kw.get("query_embeddings"))
        return {"ids": [[str(x)] for x in inputs], "documents": [[str(x)] for x in inputs]}

    result = ChromaAdapter(NS(query=query)).batch_query_as_blocks(["x", [1], "y", [2]])
    assert len(calls) == 2
    assert [b.content for b in result.flat_blocks] == ["x", "[1]", "y", "[2]"]
    assert result.errors == {}


def test_chroma_batch_missing_slots_are_not_reported_as_empty_success():
    def query(**kw):
        return {"ids": [["1"]], "documents": [["first"]]}

    c = ChromaAdapter(NS(query=query))
    result = c.batch_query_as_blocks(["q", "q2"])
    assert result[0][0].content == "first" and result.errors == {1: "ValueError"}
    with pytest.raises(ValueError, match="missing"):
        c.batch_query_as_blocks(["q", "q2"], strict=True)


def test_score_edges_and_snapshot_boundaries():
    c = ChromaAdapter(NS(), distance_metric="ip")
    q = QdrantAdapter(NS(), "db", score_metric="dot")
    assert c._chroma_distance_to_quality(10000) == 0
    assert q._normalize_qdrant_score(-10000) == 0
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValueError):
            VectorBlock("id", "code", quality=bad)
    b = VectorBlock("id", "abcde", metadata={"tags": ["py"]})
    assert b.tokens == 2
    assert b.truncate(0).tokens == 0 and b.truncate(0).content == ""
    with pytest.raises(ValueError, match="max_tokens"):
        b.truncate(-1)
    b.to_dict()["metadata"]["tags"].clear()
    assert b.metadata["tags"] == ["py"]


def test_weaviate_distance_preference_and_response_errors():
    adapter = WeaviateAdapter(NS(), "files", distance_metric=True)
    b = adapter._result_to_block({"_certainty": 0.9, "_distance": 1.6, "text": "code"}, "evidence")
    assert b.quality == pytest.approx(0.2)
    with pytest.raises(ValueError, match="mode"):
        adapter.query_as_blocks("a", mode="fallback")


def test_pinecone_native_top_k_is_consistent_for_single_and_batch_requests():
    calls = []

    def query(**kwargs):
        calls.append(kwargs["top_k"])
        return {"matches": [{"id": str(i), "score": 0.5} for i in range(20)]}

    adapter = PineconeAdapter(NS(query=query))
    assert len(adapter.query_as_blocks([1], top_k=11)) == 11
    assert len(adapter.batch_query_as_blocks([[1], [0]], top_k=11).flat_blocks) == 22
    assert adapter.batch_query_as_blocks([[1]], top_k=0).results == [[]]
    assert calls == [11, 11, 11]
    for run in (adapter.query_as_blocks, adapter.batch_query_as_blocks):
        with pytest.raises(ValueError, match="top_k"):
            run([[1]], top_k=1, limit=0)
        with pytest.raises(ValueError):
            run([[1]], top_k=True, limit=1)
        with pytest.raises(ValueError):
            run([[1]], top_k=1, limit=True)
    assert calls == [11, 11, 11]


def test_weaviate_distance_query_omits_cosine_only_certainty():
    calls = []

    def execute(**kwargs):
        calls.append(kwargs)
        return NS(objects=[])

    client = NS(
        collections=NS(get=lambda name: NS(query=NS(near_text=execute, near_vector=execute)))
    )
    adapter = WeaviateAdapter(client, "code", distance_metric=True)
    adapter.query_as_blocks("frontend", distance=0.4)
    adapter.query_as_blocks([1], mode="near_vector")
    assert all("certainty" not in row and row["return_metadata"] == ["distance"] for row in calls)
    assert calls[0]["distance"] == 0.4
    meta = object()
    WeaviateAdapter(client, "code").query_as_blocks("frontend", distance=0.3, return_metadata=meta)
    assert "certainty" not in calls[-1] and calls[-1]["return_metadata"] is meta
