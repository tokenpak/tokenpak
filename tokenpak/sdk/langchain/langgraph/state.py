# SPDX-License-Identifier: Apache-2.0
"""Serializable graph state capped across both messages and context fragments."""

from __future__ import annotations

from typing import Any

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import estimate


class TokenPakState:
    def __init__(self, budget: int = 8000) -> None:
        check_count(budget, "budget")
        self.budget = budget
        self._context: dict[str, list[str]] = {}
        self._messages: list[dict[str, str]] = []
        self.avg_tokens_per_char = 0.25
        self._used = 0

    def _estimate_tokens(self, text: str) -> int:
        check_text(text, "content")
        return estimate(text, self.avg_tokens_per_char)

    def add_context(self, key: str, content: str) -> bool:
        tokens = self._estimate_tokens(content)
        if tokens > self.remaining_tokens:
            return False
        self._context.setdefault(key, []).append(content)
        self._used += tokens
        return True

    def add_message(self, role: str, content: str) -> None:
        tokens = self._estimate_tokens(content)
        if tokens > self.remaining_tokens:
            raise ValueError("Message exceeds graph budget")
        self._messages.append({"role": role, "content": content})
        self._used += tokens

    @property
    def used_tokens(self) -> int:
        return self._used

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.budget - self.used_tokens)

    def get_context(self, key: str) -> list[str]:
        return list(self._context.get(key, []))

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget": self.budget,
            "used_tokens": self.used_tokens,
            "remaining_tokens": self.remaining_tokens,
            "context": {k: list(v) for k, v in self._context.items()},
            "messages": [msg.copy() for msg in self._messages],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TokenPakState:
        state = cls(budget=data.get("budget", 8000))
        for key, items in data.get("context", {}).items():
            if not isinstance(items, list):
                raise ValueError("Each context entry must be a list")
            for content in items:
                if not state.add_context(key, content):
                    raise ValueError("Saved context exceeds graph budget")
        for msg in data.get("messages", []):
            state.add_message(msg["role"], msg["content"])
        return state


__all__ = ["TokenPakState"]
