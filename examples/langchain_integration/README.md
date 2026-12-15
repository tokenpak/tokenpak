# LangChain history and retrieval

Run `python examples/langchain_integration/main.py` with the matching TokenPak
checkout installed. The script uses local data and makes no provider requests.

`TokenPakMemory` keeps an excerpt of older conversation when its content
budget fills. Read the resulting role and content dictionaries with
`get_history()`. The excerpt is literal text and can omit details.

`TokenPakRetriever` takes any retriever with `invoke` or
`get_relevant_documents`. Swap `LocalDocs()` for a configured retriever to
use native documents. Inspect `get_compression_stats()` after each call.
Budget separately for the question, prompt formatting, tools and answer.
