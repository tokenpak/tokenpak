# SPDX-License-Identifier: Apache-2.0
from copy import deepcopy
from typing import Any

from tokenpak.sdk._context import clip, estimate

from ._wire import TokenPakHandoff as _WireHandoff


class TokenPakHandoff(_WireHandoff):
    """Budget the values of a state dictionary, preserving structured metadata."""

    def __init__(self, budget=2000, avg_tokens_per_char=0.25, *, keep_recent=10, manager=None):
        super().__init__(budget, keep_recent, manager, avg_tokens_per_char=avg_tokens_per_char)

    def compress(self, state: dict[str, Any]) -> dict[str, Any]:
        rate = self.avg_tokens_per_char
        remaining = self.budget - sum(
            estimate(v, rate) for v in state.values() if not isinstance(v, str)
        )
        if remaining < 0:
            raise ValueError("Structured handoff values exceed budget")
        result = {}
        for key, value in state.items():
            if isinstance(value, str):
                value = clip(value, remaining, rate)
                remaining -= estimate(value, rate)
            result[key] = deepcopy(value)
        return result

    def package(self, agent_output, metadata=None):
        state = {"output": agent_output}
        if metadata is not None:
            state["metadata"] = metadata
        return self.compress(state)


__all__ = ["TokenPakHandoff"]
