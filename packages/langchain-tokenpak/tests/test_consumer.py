"""Offline consumer tests. Exercise both runnable and older retrieval interfaces."""

import asyncio
import math
from types import SimpleNamespace

import pytest
from langchain_tokenpak import (
    TokenPakContextManager,
    TokenPakMemory,
    TokenPakRetriever,
    TokenPakState,
    block_to_langchain_document,
    langchain_document_to_block,
)


def test_total_budget_always_includes_memory():
    for total in (0, 1, 8, 300, 8000):
        cm = TokenPakContextManager(total, doc_ratio=0.99, min_memory_tokens=200)
        assert cm.memory_budget() >= min(200, total)
        assert cm.document_budget() + cm.memory_budget() == total
        for sizes in ((40, 23), (100000, 1)):
            adjusted = cm.adjust_budget(*sizes)
            assert min(adjusted.values()) >= 0
            assert sum(adjusted.values()) == total


def test_preserves_native_documents_and_measures_selection():
    doc = SimpleNamespace(page_content="print(1)\n" * 100, metadata={"score": 1}, id="code")
    low = SimpleNamespace(page_content="other", metadata={"score": 0.2})
    r = TokenPakRetriever(SimpleNamespace(invoke=lambda q: [low, doc]), budget=10, min_score=0.8)
    result = r.invoke("search")
    assert result[0].id == "code"
    assert len(result) == 1 and len(result[0].page_content) <= 40
    assert r.get_compression_stats()["output_tokens"] <= 10
    assert doc.metadata == {"score": 1}
    block = langchain_document_to_block(doc)
    assert block.id == "code"
    assert langchain_document_to_block(block_to_langchain_document(block)).id == "code"


def test_many_tiny_documents_never_overrun_a_one_token_cap():
    docs = [{"page_content": "hi", "metadata": {"score": 0.3}}] * 20

    async def fetch(query):
        return docs

    r = TokenPakRetriever(SimpleNamespace(ainvoke=fetch), budget=1)
    result = asyncio.run(r.ainvoke("q"))
    assert len(result) == 1 and result[0]["page_content"] == "hi"
    assert r.get_compression_stats()["input_tokens"] == 20


@pytest.mark.parametrize("state", [True, False])
def test_zero_retention_and_history_snapshots(state):
    memory = (
        TokenPakState(max_tokens=10, keep_recent_messages=0)
        if state
        else TokenPakMemory(max_tokens=10, keep_recent_turns=0)
    )
    for i in range(30):
        if state:
            memory.append_message("agent", f"run {i}")
        else:
            memory.add_user_message(f"run {i}")
    snapshot = memory.messages
    assert sum(math.ceil(len(m["content"]) / 4) for m in snapshot) <= 10
    assert snapshot[-1]["content"] == "run 29"
    snapshot[-1]["content"] = "edited"
    assert "edited" not in str(memory.messages)


@pytest.mark.parametrize("state", [True, False])
def test_conflicting_retention_is_explicit_in_strict_mode(state):
    memory = (
        TokenPakState(max_tokens=1, strict=True)
        if state
        else TokenPakMemory(max_tokens=1, strict=True)
    )
    if state:
        memory.append_message("agent", "one large message")
    else:
        memory.add_ai_message("one large message")
    with pytest.raises(ValueError, match="max_tokens"):
        _ = memory.messages


def test_batch_conversion_keeps_ids_order_and_independent_metadata():
    from langchain_tokenpak.converters import (
        blocks_to_langchain_documents,
        langchain_documents_to_blocks,
    )

    docs = [
        {"id": str(i), "page_content": "user guide", "metadata": {"line": [i]}} for i in range(3)
    ]
    blocks = langchain_documents_to_blocks(docs)
    restored = blocks_to_langchain_documents(blocks)
    assert [x["metadata"]["block_id"] for x in restored] == ["0", "1", "2"]
    restored[2]["metadata"]["line"].append(99)
    assert blocks[2].metadata["line"] == docs[2]["metadata"]["line"] == [2]


def test_memory_debug_view_displays_original_volume_without_message_text():
    history = TokenPakMemory()
    history.add_user_message("abcd")
    history.add_ai_message("efgh")
    assert repr(history) == "TokenPakMemory(messages=2, tokens=2)"
    history.clear()
    assert repr(history) == "TokenPakMemory(messages=0, tokens=0)"
