"""Standalone LangChain retriever with the package's historical argument order."""

from typing import Any

from tokenpak.sdk.langchain.retrievers import TokenPakRetriever as _Retriever


class TokenPakRetriever(_Retriever):
    """Supports invoke/ainvoke and older retrieval methods. Keeps document types."""

    def __init__(
        self,
        retriever: Any,
        budget: int = 4000,
        keep_headers: bool = True,
        keep_code: bool = True,
        min_score: float = 0.0,
    ) -> None:
        super().__init__(
            retriever, budget, keep_headers=keep_headers, keep_code=keep_code, min_score=min_score
        )
