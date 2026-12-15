# SPDX-License-Identifier: Apache-2.0
"""Find code identifiers in bounded, in-memory notes."""

import asyncio

from tokenpak_agents.semantic_kernel import TokenPakMemory


async def main() -> None:
    memory = TokenPakMemory(budget=32, compaction_mode="whole", max_entries=10)
    await memory.save_information(
        "code", "def normalize_cart(items): return items or []", "cart.py"
    )
    await memory.save_information("code", "def validate_address(): pass", "order.py")
    hits = await memory.get_information("code", "normalize_cart", limit=1)
    assert hits[0]["id"] == "cart.py"
    print(hits[0]["text"], memory.to_prompt("code"))


if __name__ == "__main__":
    asyncio.run(main())
