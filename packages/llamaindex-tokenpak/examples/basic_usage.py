# SPDX-License-Identifier: Apache-2.0
"""Build labelled LlamaIndex evidence without calling a model."""

from llamaindex_tokenpak import TokenPakSynthesizer


def main():
    nodes = [
        {
            "id": "test",
            "text": "assert cart([]) == 0",
            "score": 0.97,
            "metadata": {"file_name": "test_cart.py"},
        },
        {"id": "log", "text": "building " * 200, "score": 0.2},
    ]
    synth = TokenPakSynthesizer(budget=96, system_prompt_reserve=16)
    result = synth.synthesize("Which test failed?", nodes)
    assert "assert cart([]) == 0" in result["response"]
    stats = result["compression_stats"]
    assert stats["prompt_tokens"] <= 80
    print(result["response"], stats)


if __name__ == "__main__":
    main()
