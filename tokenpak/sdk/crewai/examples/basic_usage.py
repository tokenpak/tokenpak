# SPDX-License-Identifier: Apache-2.0
"""Keep the active test and the refund requirement in a local coding session."""

from tokenpak.sdk.crewai import TokenPakContext


def example():
    ctx = TokenPakContext(total_budget=24)
    ctx.register_agent("reviewer", budget=20)
    accepted = ctx.add_context("reviewer", "Keep refunds. Run test_cart.py")
    extra = ctx.add_context("reviewer", "old logs " * 80)
    assert accepted and not extra
    print(ctx.get_context("reviewer"), ctx.get_usage("reviewer"))


if __name__ == "__main__":
    example()


__all__ = ["example"]
