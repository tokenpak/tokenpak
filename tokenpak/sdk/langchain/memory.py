# SPDX-License-Identifier: Apache-2.0
"""Bounded history for LangChain. Costs cover the displayed message contents."""

from __future__ import annotations

from tokenpak.core._limits import check_count, check_fraction, check_text
from tokenpak.sdk._context import check_rate, clip, estimate

_POLICY = ("system", "developer")
_PREFIX = "[Summary]: "


class TokenPakMemory:
    def __init__(
        self,
        budget: int = 2000,
        compression_ratio: float = 0.5,
        avg_tokens_per_char: float = 0.25,
    ) -> None:
        check_count(budget, "budget")
        check_fraction(compression_ratio, "compression_ratio")
        if compression_ratio == 0:
            raise ValueError("compression_ratio must be positive")
        check_rate(avg_tokens_per_char)
        self.budget = budget
        self.compression_ratio = compression_ratio
        self.avg_tokens_per_char = avg_tokens_per_char
        self._messages: list[dict[str, str]] = []
        self._compressed_summary: str | None = None
        self._active = self._policy = self._summary_cost = 0

    def _estimate_tokens(self, text: str) -> int:
        return estimate(text, self.avg_tokens_per_char)

    def _total_tokens(self) -> int:
        return self._active + self._summary_cost

    def _compress(self) -> None:
        """Retain policies and a recent suffix, then fit a single bounded excerpt."""
        if not self._messages:
            return
        keep = max(1, int(len(self._messages) * (1 - self.compression_ratio)))
        remaining = self.budget - self._policy
        recent = []
        older = []
        for msg in reversed(self._messages):
            if msg["role"] in _POLICY:
                recent.append(msg)
                continue
            cost = self._estimate_tokens(msg["content"])
            if not older and keep and cost <= remaining:
                recent.append(msg)
                remaining -= cost
                keep -= 1
            else:
                content = msg["content"]
                snippet = content if len(content) <= 100 else content[:97] + "..."
                older.append(f"[{msg['role']}]: {snippet}")
        self._messages = list(reversed(recent))
        self._active = self.budget - remaining
        if self._compressed_summary:
            older.append(self._compressed_summary)
        excerpt = clip(_PREFIX + " | ".join(older), remaining, self.avg_tokens_per_char)
        # Never emit a clipped label with no useful history.
        self._compressed_summary = (
            excerpt[len(_PREFIX) :] if older and excerpt.startswith(_PREFIX) else None
        )
        self._summary_cost = self._estimate_tokens(excerpt) if self._compressed_summary else 0

    def add_message(self, role: str, content: str) -> None:
        check_text(content, "content")
        tokens = self._estimate_tokens(content)
        if tokens + self._policy > self.budget:
            raise ValueError("Current message and instructions exceed the history budget")
        self._messages.append({"role": role, "content": content})
        self._active += tokens
        if role in _POLICY:
            self._policy += tokens
        if self._total_tokens() > self.budget:
            self._compress()

    def get_history(self) -> list[dict[str, str]]:
        result = []
        if self._compressed_summary:
            # An excerpt of user text must retain ordinary message priority.
            result.append({"role": "user", "content": _PREFIX + self._compressed_summary})
        index = 0
        for msg in self._messages:
            if msg["role"] not in _POLICY:
                break
            index += 1
        return [
            *(msg.copy() for msg in self._messages[:index]),
            *result,
            *(msg.copy() for msg in self._messages[index:]),
        ]

    def clear(self) -> None:
        self._messages.clear()
        self._compressed_summary = None
        self._active = self._policy = self._summary_cost = 0

    @property
    def token_usage(self) -> dict[str, int]:
        used = self._total_tokens()
        return {
            "used": used,
            "budget": self.budget,
            "remaining": max(0, self.budget - used),
            "messages": len(self._messages),
        }


__all__ = ["TokenPakMemory"]
