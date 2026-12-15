# SPDX-License-Identifier: Apache-2.0
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import check_rate, clip, estimate, select_history


class TokenPakMessage:
    def __init__(
        self,
        role: str,
        content: str,
        budget: Optional[int] = None,
        avg_tokens_per_char: float = 0.25,
    ) -> None:
        check_text(content, "content")
        check_rate(avg_tokens_per_char)
        if budget is not None:
            check_count(budget, "budget")
        self.role = role
        self._content = content
        self.budget = budget
        self.avg_tokens_per_char = avg_tokens_per_char

    @property
    def content(self) -> str:
        if self.budget is not None:
            return clip(self._content, self.budget, self.avg_tokens_per_char, marker="")
        return self._content

    @property
    def token_count(self) -> int:
        return estimate(self.content, self.avg_tokens_per_char)

    def to_dict(self) -> Dict[str, str]:
        return {"role": self.role, "content": self.content}


def compress_messages(
    messages: List[Dict[str, Any]],
    budget: int = 4000,
    avg_tokens_per_char: float = 0.25,
) -> List[Dict[str, Any]]:
    """Keep system policy, the latest turn and complete tool exchanges."""
    check_count(budget, "budget")
    check_rate(avg_tokens_per_char)

    def cost(message: Dict[str, Any]) -> int:
        if message.get("tool_calls") or message.get("function_call"):
            return estimate(message, avg_tokens_per_char)
        return estimate(message.get("content", ""), avg_tokens_per_char)

    return select_history(messages, budget, cost)


__all__ = ["TokenPakMessage", "compress_messages"]
