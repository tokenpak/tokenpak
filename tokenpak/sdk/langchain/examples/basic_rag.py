# SPDX-License-Identifier: Apache-2.0
"""Keep the active test and the refund requirement in a local coding session."""

from tokenpak.sdk.langchain import TokenPakMemory


def example():
    memory = TokenPakMemory(budget=32)
    memory.add_message("system", "Keep refunds working.")
    for i in range(12):
        memory.add_message("assistant", f"Run {i} finished")
    memory.add_message("user", "Fix test_empty_cart.")
    history = memory.get_history()
    assert history[0]["role"] == "system"
    assert history[-1]["content"] == "Fix test_empty_cart."
    assert memory.token_usage["used"] <= 32
    print(history, memory.token_usage)


if __name__ == "__main__":
    example()


__all__ = ["example"]
