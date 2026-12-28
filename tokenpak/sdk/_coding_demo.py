# SPDX-License-Identifier: Apache-2.0
"""A repeatable first prompt. The sample is entirely in memory."""

from __future__ import annotations

from typing import Any

TASK = "Fix the empty cart without changing prices for a populated cart."


def sample(short: bool) -> dict[str, str]:
    """Return the same failure with or without a repeated setup message."""
    return {
        "cart.py": (
            "def total(items):\n    if items:\n        return sum(item.price for item in items)\n"
        ),
        "test_cart.py": (
            "from cart import total\n\ndef test_empty_cart():\n    assert total([]) == 0\n"
        ),
        "short-output.log" if short else "test-output.log": (
            "Starting cart tests\n"
            + "INFO inventory fixture loaded for the cart integration tests\n"
            * (0 if short else 40)
            + "AssertionError: expected 0, got None\n1 failed, 9 passed\n"
        ),
        "notes.md": "# Storefront\nAn empty cart should cost zero.\n",
    }


def explain(result: dict[str, Any]) -> str:
    """Describe actual outcomes, including when folding saves nothing."""
    report = result["report"]
    flow = report["workflow"]
    saved = flow["log_tokens_saved"]
    return (
        "TokenPak | Fix a failing test offline\n"
        f"Estimated prompt size: {flow['input_tokens']} -> {flow['output_tokens']} tokens\n"
        f"Log folding saved {saved} tokens. "
        f"File selection saved {flow['selection_tokens_saved']} tokens.\n"
        f"Prompt budget: {report['summary']['budget']} tokens. "
        f"Reserved for your reply: {report['reserve']}.\n"
        "\n--- Prompt ---\n"
        f"{result['text'].rstrip()}\n"
        "--- End prompt ---\n\n"
        "Compare the short log with python -m tokenpak.sdk --short-log\n"
        "Try your own files with python -m tokenpak.sdk "
        '--task "Fix the test" --keep app.py --log tests.log --tokenizer estimate\n'
        "Read the prompt before sharing it. No model request was sent.\n"
    )
