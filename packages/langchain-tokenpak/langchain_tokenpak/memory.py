"""
TokenPakMemory — LangChain-compatible chat message history with compression.

Automatically compresses older messages when exceeding a token budget,
keeping recent turns intact for quality.
"""

import warnings
from copy import deepcopy
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import estimate, select_history


def _history_view(
    messages: list[dict[str, Any]], max_tokens: int, keep: int, strict: bool
) -> list[dict[str, Any]]:
    """Bound older messages and retain policies, explicitly handling impossible windows."""
    if sum(estimate(m["content"]) for m in messages) <= max_tokens:
        return deepcopy(messages)
    cutoff = max(0, len(messages) - keep)
    prepared = []
    for i, msg in enumerate(messages):
        content = msg["content"]
        if i < cutoff and msg.get("role") not in ("system", "developer") and len(content) > 130:
            excerpt = content[:50] + f"\n[...{len(content) - 100} chars...]\n" + content[-50:]
            msg = {**msg, "content": excerpt, "_compressed": True, "_original_length": len(content)}
        prepared.append(msg)
    try:
        selected = select_history(
            prepared,
            max_tokens,
            lambda m: estimate(m["content"]),
            keep_recent=keep,
            field="max_tokens",
        )
    except ValueError:
        if strict:
            raise
        warnings.warn(
            "Required messages alone exceed max_tokens. Keeping the legacy recent window. "
            "Reduce retention or set strict=True to reject overflow.",
            RuntimeWarning,
            stacklevel=3,
        )
        selected = prepared
    return deepcopy(selected)


class TokenPakMemory:
    """
    LangChain-compatible chat message history with TokenPak compression.

    Compresses older messages when exceeding a token budget, preserving
    recent conversation turns for better context quality.

    Usage:
        memory = TokenPakMemory(max_tokens=2000, keep_recent_turns=4)
        memory.add_user_message("Hello!")
        memory.add_ai_message("Hi there!")
        messages = memory.messages  # auto-compressed if over budget
    """

    def __init__(
        self,
        max_tokens: int = 2000,
        keep_recent_turns: int = 4,
        session_id: Optional[str] = None,
        *,
        strict: bool = False,
    ):
        """
        Initialize TokenPakMemory.

        Args:
            max_tokens: Maximum tokens for entire message history
            keep_recent_turns: Number of user-AI turns to always keep uncompressed
            session_id: Optional session identifier
        """
        check_count(max_tokens, "max_tokens")
        check_count(keep_recent_turns, "keep_recent_turns")
        self.strict = strict
        self.max_tokens = max_tokens
        self.keep_recent_turns = keep_recent_turns
        self.session_id = session_id or "default"
        self._messages: List[Dict[str, Any]] = []

    def add_user_message(self, content: str) -> None:
        """Add a user message."""
        self.add_message("human", content)

    def add_ai_message(self, content: str) -> None:
        """Add an AI message."""
        self.add_message("ai", content)

    def add_message(self, role: str, content: str) -> None:
        """Add a message with explicit role."""
        check_text(content, "content")
        self._messages.append(
            {
                "role": role,
                "content": content,
                "type": role,
            }
        )

    @property
    def messages(self) -> List[Dict[str, Any]]:
        """
        Return messages, compressing older ones if over budget.

        This is the property LangChain chains call to get message history.
        """
        return _history_view(
            self._messages, self.max_tokens, self.keep_recent_turns * 2, self.strict
        )

    def _estimate_tokens(self) -> int:
        """Estimate the uncompressed history."""
        return sum(estimate(m["content"]) for m in self._messages)

    def clear(self) -> None:
        """Clear all messages."""
        self._messages = []

    def __len__(self) -> int:
        """Return number of messages."""
        return len(self._messages)

    def __repr__(self) -> str:
        return f"TokenPakMemory(messages={len(self._messages)}, tokens={self._estimate_tokens()})"
