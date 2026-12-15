"""Prepare and inspect a Anthropic request locally. No key, server or API call is needed."""

import json

from tokenpak import ContextPack, PackBlock
from tokenpak.sdk import AnthropicAdapter


def prepare() -> dict:
    pack = ContextPack(budget=96)
    pack.add(PackBlock("rule", "instructions", "Do not change the API.", priority="critical"))
    pack.add(PackBlock("test", "code", "assert retry_count(0) == 0", priority="critical"))
    pack.add(PackBlock("notes", "knowledge", "Old retry policy. " * 50, priority="low"))
    result = pack.compile(strict=True)
    # Use trusted material as system context. Put external input in user messages.
    system, messages = result.to_anthropic("Review this test and propose a patch.")

    # The adapter requires a nonempty key. This placeholder is for local validation only.
    adapter = AnthropicAdapter(base_url="http://127.0.0.1:8766", api_key="preview-only")
    return adapter.prepare_request(
        {"model": "claude-sonnet-4-6", "system": system, "messages": messages, "max_tokens": 256}
    )


if __name__ == "__main__":
    print(json.dumps(prepare(), indent=2))
