"""Token-budget allocation helpers for LangChain contexts."""

from __future__ import annotations

from tokenpak.core._limits import check_count
from tokenpak.sdk._context import check_rate, clip, estimate


class TokenPakContextManager:
    def __init__(self, total_budget: int = 8000, avg_tokens_per_char: float = 0.25) -> None:
        check_count(total_budget, "total_budget")
        check_rate(avg_tokens_per_char)
        self._allocated = 0
        self.total_budget = total_budget
        self.avg_tokens_per_char = avg_tokens_per_char
        self._allocations: dict[str, int] = {}

    def allocate(self, source: str, tokens: int) -> int:
        check_count(tokens, "tokens")
        previous = self._allocations.get(source, 0)
        actual = min(tokens, self.remaining + previous)
        self._allocated += actual - previous
        self._allocations[source] = actual
        return actual

    @property
    def allocated(self) -> int:
        return self._allocated

    @property
    def remaining(self) -> int:
        return max(0, self.total_budget - self.allocated)

    def estimate_tokens(self, text: str) -> int:
        return estimate(text, self.avg_tokens_per_char)

    def fits(self, source: str, text: str) -> bool:
        return self.estimate_tokens(text) <= self._allocations.get(source, 0)

    def trim_to_budget(self, source: str, text: str) -> str:
        allocation = self._allocations.get(source, 0)
        if allocation <= 0:
            return ""
        return clip(text, allocation, self.avg_tokens_per_char, marker="")

    def status(self) -> dict[str, int | dict[str, int]]:
        return {
            "total": self.total_budget,
            "allocated": self.allocated,
            "remaining": self.remaining,
            "allocations": dict(self._allocations),
        }


__all__ = ["TokenPakContextManager"]
