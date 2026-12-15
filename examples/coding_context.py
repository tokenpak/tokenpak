"""Turn a noisy test run into a budgeted debugging prompt. No provider is called."""

from __future__ import annotations

import argparse
import json

from tokenpak import ContextPack, PackBlock, RecipeSDK
from tokenpak.core.tokens import count_tokens_uncached


def build_prompt(budget: int) -> dict:
    """Keep the failing assertion and implementation intact, or fail before sending."""
    task = (
        "Fix the empty-cart bug. Preserve negative amounts for refunds. Return a patch and a test."
    )
    code = "cart.py\ndef subtotal(prices):\n    return sum(prices) or None"
    test = "test_cart.py\ndef test_empty():\n    assert subtotal([]) == 0"
    logs = "INFO loaded cart fixture\n" * 80 + "ERROR test_empty failed (expected 0, got None)"
    notes = "Unrelated style discussion from yesterday. " * 20

    reduced = RecipeSDK().apply_builtin(
        "cp-log-output-compression", input_text=logs, filename_hint="tests.log"
    )

    pack = ContextPack(budget=budget)
    pack.add(PackBlock("task", "instructions", task, priority="critical"))
    pack.add(PackBlock("source", "code", code, priority="critical"))
    pack.add(PackBlock("test", "code", test, priority="critical"))
    pack.add(PackBlock("failure", "evidence", reduced["output"], priority="critical"))
    pack.add(PackBlock("history", "conversation", notes, priority="low", quality=0.1))
    compiled = pack.compile(strict=True)

    # Compare like-for-like prompts. The compile report starts after log reduction.
    raw = pack.separator.join([task, code, test, logs, notes])
    return {
        "tokenizer": reduced["tokenizer"],
        "raw_tokens": count_tokens_uncached(raw),
        "log_tokens": [reduced["input_tokens"], reduced["output_tokens"]],
        "changed": reduced["ops_changed"],
        **compiled.to_json(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--budget", type=int, default=160, help="Total prompt budget")
    parser.add_argument("--json", action="store_true", help="Print the prompt and decision report")
    args = parser.parse_args()
    try:
        result = build_prompt(args.budget)
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, indent=2))
        return
    summary = result["report"]["summary"]
    print(result["text"])
    print(f"\nToken estimates using {result['tokenizer']}")
    print(f"Log only       {result['log_tokens'][0]} -> {result['log_tokens'][1]}")
    print(f"Whole prompt   {result['raw_tokens']} -> {summary['output_tokens']} of {args.budget}")
    for item in result["report"]["decisions"]:
        print(f"{item['block_id']:12} {item['action']:12} {item['reason']}")


if __name__ == "__main__":
    main()
