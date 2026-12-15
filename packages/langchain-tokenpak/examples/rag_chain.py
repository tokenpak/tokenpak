# SPDX-License-Identifier: Apache-2.0
"""Budget LangChain documents before passing them to a generation step."""

from langchain_core.documents import Document
from langchain_core.runnables import RunnableLambda
from langchain_tokenpak import TokenPakRetriever


def setup_rag_with_compression():
    source = Document(
        page_content="# Cart\n" + "notes\n" * 200 + "~~~py\nassert cart([]) == 0\n~~~",
        metadata={"source": "cart.md", "score": 0.9},
    )
    retrieve = TokenPakRetriever(RunnableLambda(lambda query: [source]), budget=24)
    doc = retrieve.invoke("Why does an empty cart fail?")[0]
    assert doc.metadata["source"] == "cart.md"
    assert "assert cart([]) == 0" in doc.page_content and len(doc.page_content) <= 96
    assert len(source.page_content) > 1000
    print(doc.page_content, retrieve.get_compression_stats())


if __name__ == "__main__":
    setup_rag_with_compression()
