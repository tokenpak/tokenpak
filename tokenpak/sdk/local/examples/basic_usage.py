# SPDX-License-Identifier: Apache-2.0
"""Inspect model requests offline. Only the final transport uses local test doubles."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from tokenpak.sdk.local import (
    Block,
    TokenPak,
    TokenPakLMStudio,
    TokenPakOllama,
    auto_budget,
    blocks_from_texts,
    pack_from_blocks,
)

__all__ = ["demo_auto_budget", "demo_utils", "demo_ollama", "demo_lmstudio", "demo_rag_pipeline"]


def demo_auto_budget():
    """Estimate input room with the actual configured window."""
    budget = auto_budget("local", context_length=4096, output_fraction=0.25)
    assert budget == 3072
    print("Input allowance", budget)


def demo_utils():
    """Compile evidence without changing the source collection."""
    blocks = blocks_from_texts(["build " * 200, "assert cart([]) == 0"])
    pack = pack_from_blocks(blocks, instructions="Keep refunds.", budget=48)
    message = pack.compile().to_messages()[0]
    assert "cart([])" in message["content"] and "build" not in message["content"]
    print("Selected content", message)


def demo_ollama():
    """Inspect the model request and the question sent to Ollama."""
    client = Mock()
    with patch.dict("sys.modules", {"ollama": SimpleNamespace(Client=lambda **kwargs: client)}):
        local = TokenPakOllama(auto_detect_context=False)
    pack = TokenPak(budget=64, instructions="Keep refunds.")
    pack.add(Block(type="code", content="assert cart([]) == 0"))
    question = {"role": "user", "content": "What fails?"}
    local.chat(model="llama3", tokenpak=pack, messages=[question])
    sent = client.chat.call_args.kwargs["messages"]
    assert sent[-1] == question and "assert cart" in sent[0]["content"]
    print("Ollama messages", sent)


def demo_lmstudio():
    """Check the output reserve on a local OpenAI-compatible endpoint."""
    client = Mock()
    with patch.dict("sys.modules", {"openai": SimpleNamespace(OpenAI=lambda **kwargs: client)}):
        local = TokenPakLMStudio(context_length=512)
    pack = TokenPak(instructions="Run the tests.")
    pack.add(Block(type="log", content="stale " * 2000))
    local.complete(model="local", tokenpak=pack, user_message="Review cart.py", max_tokens=128)
    request = client.chat.completions.create.call_args.kwargs
    assert request["max_tokens"] == 128
    assert "stale" not in str(request["messages"])
    print("LM Studio messages", request["messages"])


def demo_rag_pipeline():
    """Select retrieved code in quality order and keep only whole blocks."""
    pack = TokenPak(budget=22, instructions="Review code.")
    pack.add(Block(type="log", content="old build notes " * 3, quality=0.1))
    pack.add(Block(type="code", content="def cart(xs): return sum(xs)", quality=0.98))
    message = pack.to_messages()[0]["content"]
    assert "def cart" in message and "old build" not in message
    print(message)


if __name__ == "__main__":
    demo_auto_budget()
    demo_utils()
    demo_ollama()
    demo_lmstudio()
    demo_rag_pipeline()
