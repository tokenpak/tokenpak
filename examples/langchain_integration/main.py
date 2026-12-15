"""Run TokenPak's LangChain integrations locally with an in-memory retriever."""

from tokenpak.sdk.langchain import TokenPakMemory, TokenPakRetriever


class LocalDocs:
    """Supply scored documents in the same shape as a LangChain retriever."""

    def invoke(self, query: str) -> list[dict]:
        return [
            {"page_content": "Old API notes. " * 40, "metadata": {"source": "notes", "score": 0.3}},
            {
                "page_content": f"{query} Retry only idempotent writes.",
                "metadata": {"source": "policy", "score": 0.9},
            },
        ]


def main() -> None:
    question = "Which writes can we retry?"
    history = TokenPakMemory(budget=80)
    history.add_message("system", "Cite the source.")
    history.add_message("assistant", "Earlier discussion of imports. " * 9)
    history.add_message("user", question)
    print("History", history.get_history())
    print("Content estimates", history.token_usage)

    retriever = TokenPakRetriever(LocalDocs(), budget=60, min_score=0.5)
    for doc in retriever.invoke(question):
        print(doc["metadata"]["source"], doc["page_content"])
    print("Retrieval", retriever.get_compression_stats())


if __name__ == "__main__":
    main()
