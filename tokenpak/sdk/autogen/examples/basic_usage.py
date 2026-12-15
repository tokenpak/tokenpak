# SPDX-License-Identifier: Apache-2.0
"""Keep the active test and the refund requirement in a local coding session."""

from tokenpak.sdk.autogen.message import compress_messages


def example():
    messages = [
        {"role": "system", "content": "Keep refunds working."},
        {"role": "assistant", "content": "old logs " * 80},
        {"role": "user", "content": "Fix test_empty_cart."},
    ]
    selected = compress_messages(messages, budget=16)
    assert selected == [messages[0], messages[-1]]
    print(selected)


if __name__ == "__main__":
    example()


__all__ = ["example"]
