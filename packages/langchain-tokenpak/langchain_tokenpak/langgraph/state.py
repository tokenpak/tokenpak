"""
TokenPakState — State management for LangGraph with compression.

Manages state in multi-agent workflows with automatic context compression
between agent calls.
"""

from copy import deepcopy
from typing import Any, Dict, Optional

from tokenpak.core._limits import check_count, check_text

from ..memory import _history_view


class TokenPakState:
    """
    LangGraph-compatible state object with TokenPak compression.

    Automatically compresses messages and context when the state
    exceeds a token budget.

    Usage:
        state = TokenPakState(max_tokens=4000)
        state.append_message("agent_name", "response text")
        compressed_messages = state.messages  # auto-compressed
    """

    def __init__(
        self,
        max_tokens: int = 4000,
        keep_recent_messages: int = 10,
        *,
        strict: bool = False,
    ):
        """
        Initialize TokenPakState.

        Args:
            max_tokens: Maximum tokens in the state
            keep_recent_messages: Number of recent messages to preserve uncompressed
        """
        check_count(max_tokens, "max_tokens")
        check_count(keep_recent_messages, "keep_recent_messages")
        self.strict = strict
        self.max_tokens = max_tokens
        self.keep_recent_messages = keep_recent_messages
        self._messages: list[Dict[str, Any]] = []

    def append_message(
        self,
        agent: str,
        content: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Add a message from an agent."""
        check_text(content, "content")
        self._messages.append(
            {
                "agent": agent,
                "content": content,
                "metadata": deepcopy(metadata or {}),
            }
        )

    @property
    def messages(self) -> list[Dict[str, Any]]:
        """Get messages, compressing older ones if needed."""
        return _history_view(
            self._messages, self.max_tokens, self.keep_recent_messages, self.strict
        )

    def clear(self) -> None:
        """Clear all messages."""
        self._messages = []

    def __len__(self) -> int:
        """Return number of messages."""
        return len(self._messages)
