# SPDX-License-Identifier: Apache-2.0
"""End-to-end indexing with local mock embeddings."""

from copy import deepcopy

import pytest
from llamaindex_tokenpak import TokenPakIndex


def test_from_mixed_documents_keeps_native_text_ids_and_sources():
    pytest.importorskip("llama_index.core")
    from llama_index.core import Document
    from llama_index.core.embeddings import MockEmbedding
    from llama_index.core.llms import MockLLM

    rows = [
        {"id": "a", "text": "hello world", "metadata": {"path": "a.py"}},
        {"id_": "b", "content": "more facts", "metadata": {"path": "b.py"}},
        Document(text="text", id_="c"),
    ]
    original = deepcopy(rows[:2])
    wrapper = TokenPakIndex.from_documents(
        rows, budget=96, embed_model=MockEmbedding(embed_dim=8), show_progress=False
    )
    nodes = wrapper.as_retriever(similarity_top_k=3).retrieve("hello")
    actual = {n.node.ref_doc_id: (n.text, n.metadata.get("path")) for n in nodes}
    assert actual == {
        "a": ("hello world", "a.py"),
        "b": ("more facts", "b.py"),
        "c": ("text", None),
    }
    assert rows[:2] == original
    assert wrapper.as_query_engine(llm=MockLLM(max_tokens=3)).query("hello").response
