# LangChain with TokenPak

Keep a failing test and its source file in the retrieved documents before generation. The example uses a local runnable with one Markdown document.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/langchain-tokenpak
```

```python
from langchain_core.documents import Document
from langchain_core.runnables import RunnableLambda
from langchain_tokenpak import TokenPakRetriever

source = Document(
    page_content="# Cart\n" + "notes\n"*200 + "~~~py\nassert cart([]) == 0\n~~~",
    metadata={"source": "cart.md", "score": 0.9},
)
retrieve = TokenPakRetriever(RunnableLambda(lambda query: [source]), budget=24)
doc = retrieve.invoke("Why does an empty cart fail?")[0]
assert doc.metadata["source"] == "cart.md"
assert "assert cart([]) == 0" in doc.page_content and len(doc.page_content) <= 96
assert len(source.page_content) > 1000
print(doc.page_content, retrieve.get_compression_stats())
```

## Connect a retriever

Replace `RunnableLambda(...)` with your vector store’s `as_retriever()`. Call `invoke(query)` or `await ainvoke(query)` on the wrapper. To compose a runnable pipeline, wrap `retrieve.invoke` and `retrieve.ainvoke` with `RunnableLambda`. Older retrieval methods are supported too.

- `budget` covers the selected page content, estimated at four characters per token. Account for the instructions, chat history, separators, tool definitions and reply separately.
- `keep_headers` and `keep_code` favor headings and complete fenced blocks when they fit. Larger blocks can be omitted. Keep required tests in a separate critical block if their loss must stop a request.
- `min_score` filters results. Use `get_compression_stats()` to compare document counts and estimated input and output tokens. Inspect `_tokenpak_compressed` in the returned metadata.
- `TokenPakMemory` budgets chat content. `TokenPakContextManager` partitions a window. `TokenPakState` exposes state for LangGraph. The converters preserve document identifiers and source metadata.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
