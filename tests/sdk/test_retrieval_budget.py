# SPDX-License-Identifier: Apache-2.0
"""Budget and fidelity for retrieval, conversation memory and graph snapshots."""

import math
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from tokenpak.sdk.langchain import (
    TokenPakContextManager,
    TokenPakMemory,
    TokenPakRetriever,
    block_to_doc,
    doc_to_block,
)
from tokenpak.sdk.langchain.langgraph import TokenPakState


@dataclass(frozen=True)
class Source:
    page_content: str
    metadata: dict
    id: str = "file.py"

    def __str__(self):
        raise AssertionError("An available page_content must not be stringified")


def test_reallocation_reuses_own_limit_and_rounds_up():
    m = TokenPakContextManager(total_budget=6)
    assert m.allocate("retrieval", 4) == 4
    assert m.allocate("history", 2) == 2
    assert m.allocate("retrieval", 5) == 4
    assert m.allocate("retrieval", 1) == 1
    assert m.remaining == 3
    assert not m.fits("retrieval", "12345")
    assert m.trim_to_budget("retrieval", "12345") == "1234"
    with pytest.raises(ValueError, match="tokens"):
        m.allocate("code", -1)


@pytest.mark.parametrize("budget", [True, -1, 3.5, 2**53])
def test_bad_limits_fail_before_retrieval(budget):
    for ctor in (
        lambda: TokenPakContextManager(budget),
        lambda: TokenPakRetriever(None, budget),
        lambda: TokenPakMemory(budget),
        lambda: TokenPakState(budget),
    ):
        with pytest.raises(ValueError, match="budget"):
            ctor()


def test_conversion_handles_mappings_real_documents_and_nested_metadata():
    doc = Source("contents", {"tags": ["py"], "score": 0.8})
    block = doc_to_block(doc)
    converted = block_to_doc(block)
    assert isinstance(converted, Source)
    assert converted.id == "file.py"
    assert converted.page_content == "contents"
    converted.metadata["tags"].append("edited")
    assert doc.metadata["tags"] == block.metadata["tags"] == ["py"]
    mapping = {"page_content": "text", "metadata": {"relevance_score": 0.4}, "id": "src"}
    assert block_to_doc(doc_to_block(mapping))["id"] == "src"
    assert doc_to_block(mapping).priority == 0.4
    with pytest.raises(ValueError, match="score"):
        doc_to_block(Source("x", {"score": float("nan")}))


def test_retrieval_preserves_identity_marks_truncation_and_publishes_metrics():
    docs = [Source("old", {"score": 0.2}), Source("a" * 1000, {"score": 0.8})]
    r = TokenPakRetriever(SimpleNamespace(invoke=lambda query, config: docs), budget=5)
    result = r.invoke("find", config={"tag": "local"})
    assert len(result) == 1
    assert result[0].page_content == "a" * 17 + "..."
    assert result[0].metadata["_tokenpak_compressed"]
    assert len(docs[1].page_content) == 1000
    stats = r.get_compression_stats()
    assert stats["input_tokens"] == 251 and stats["output_tokens"] == 5
    assert stats["input_docs"] == 2 and stats["output_docs"] == 1
    assert r.get_compression_stats() == stats


def test_retrieval_prefers_an_intact_fence_and_heading_over_a_cut_one():
    fence = "\x60\x60\x60py\nx = 42\n\x60\x60\x60"
    content = "# Fix\n" + "intro " * 80 + "\n" + fence + "\nmore"
    r = TokenPakRetriever(SimpleNamespace(invoke=lambda q: [Source(content, {})]), budget=10)
    text = r.get_relevant_documents("x")[0].page_content
    assert "# Fix" in text and fence in text and len(text) <= 40
    r = TokenPakRetriever(SimpleNamespace(invoke=lambda q: [Source(fence, {})]), budget=2)
    assert r.invoke("x") == []


@pytest.mark.asyncio
async def test_async_fallback_never_retrieves_twice_and_uses_a_thread_for_sync():
    calls = []

    async def fetch(query):
        calls.append(query)
        raise AttributeError("inside provider")

    def sync(query):
        calls.append(threading.get_ident())
        return [Source("x", {})]

    r = TokenPakRetriever(
        SimpleNamespace(aget_relevant_documents=fetch, get_relevant_documents=sync)
    )
    with pytest.raises(AttributeError, match="inside provider"):
        await r.aget_relevant_documents("q")
    assert calls == ["q"]
    r = TokenPakRetriever(SimpleNamespace(invoke=sync))
    assert (await r.ainvoke("q"))[0].page_content == "x"
    assert calls[-1] != threading.get_ident()


def test_graph_snapshot_is_detached_and_restores_actual_capacity():
    graph = TokenPakState(budget=2)
    assert graph.add_context("code", "code")
    graph.add_message("user", "ask")
    snapshot = graph.to_dict()
    restored = TokenPakState.from_dict(snapshot)
    snapshot["context"]["code"].clear()
    snapshot["messages"][0]["content"] = "b" * 100
    graph.get_context("code").append("x")
    assert graph.to_dict() == restored.to_dict()
    assert restored.get_context("code") == ["code"]
    assert restored.remaining_tokens == 0
    with pytest.raises(ValueError, match="budget"):
        restored.add_message("user", "more")
    with pytest.raises(ValueError, match="budget"):
        TokenPakState.from_dict({"budget": 1, "context": {"code": ["a" * 50]}})


def test_bounded_memory_counts_the_summary_label_and_protects_instructions():
    m = TokenPakMemory(budget=32)
    m.add_message("system", "keep the tests")
    for i in range(200):
        m.add_message("user", f"issue {i} " * 4)
        history = m.get_history()
        used = sum(math.ceil(len(x["content"]) / 4) for x in history)
        assert used == m.token_usage["used"] <= 32
        assert history[0] == {"role": "system", "content": "keep the tests"}
        assert history[-1]["content"] == f"issue {i} " * 4
    history[-1]["content"] = "changed"
    assert "changed" not in str(m.get_history())
    with pytest.raises(ValueError, match="budget"):
        m.add_message("user", "x" * 1000)
    assert m.get_history()[-1]["content"] == "issue 199 " * 4
    with pytest.raises(ValueError, match="compression_ratio"):
        TokenPakMemory(compression_ratio=0)
