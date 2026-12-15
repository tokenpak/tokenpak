# SPDX-License-Identifier: Apache-2.0
"""Check the system message before connecting to a local model."""

from tokenpak_local import Block, TokenPak, auto_budget


def main():
    pack = TokenPak(budget=40, instructions="Keep refunds working.")
    pack.add(Block(type="log", content="old build " * 80, quality=0.1))
    pack.add(Block(type="code", content="assert cart([]) == 0", quality=1))
    prompt = pack.compile().to_messages()[0]["content"]
    assert "cart([])" in prompt and "old build" not in prompt
    assert len(prompt) <= 40 * 4
    print(prompt)
    print(auto_budget("local", context_length=4096, output_fraction=0.25))


if __name__ == "__main__":
    main()
