# SPDX-License-Identifier: Apache-2.0
"""Compare selection at two budgets with a local observation sink."""

from types import SimpleNamespace

from langfuse_tokenpak import TokenPakTracer

from tokenpak import ContextPack, PackBlock


def main() -> None:
    observations = []

    def observe(**fields):
        observations.append(fields)
        return SimpleNamespace(end=lambda: fields.update(closed=True))

    sink = SimpleNamespace(start_observation=observe)
    tracer = TokenPakTracer(sink, trace_blocks=False)
    task = "Retain refund handling in the cart"
    savings = 0
    for budget in (48, 256):
        pack = ContextPack(budget=budget)
        pack.add(PackBlock("task", "instructions", task, priority="critical"))
        pack.add(PackBlock("test", "code", "assert subtotal([]) == 0", priority="critical"))
        pack.add(PackBlock("notes", "context", "style guide " * 45, priority="low"))
        result = pack.compile(strict=True)
        with tracer.trace_pack(result, name="cart-review"):
            assert task in result.text and "assert subtotal" in result.text
        assert observations[-1]["closed"]
        assert observations[-1]["metadata"]["total_tokens"] == result.report.output_tokens
        assert task not in str(observations[-1])
        savings += result.report.tokens_saved
        print(budget, result.report.final_order, result.report.output_tokens)
    assert tracer.get_analytics()["tokens_saved"] == savings > 0


if __name__ == "__main__":
    main()
