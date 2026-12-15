"""TokenPakMessage utilities for AutoGen conversations."""

from typing import Any, Dict

from tokenpak.sdk.autogen._conversation import budget_history as budget_history


class TokenPakMessage:
    """Utilities for compressing AutoGen-style messages."""

    @staticmethod
    def compress_content(content: str, max_tokens: int = 200, *, strict: bool = False) -> str:
        """Use strict mode to include the legacy ellipsis within the allowance."""
        if strict:
            if (
                isinstance(max_tokens, bool)
                or not isinstance(max_tokens, int)
                or not 0 <= max_tokens < 2**53
            ):
                raise ValueError("max_tokens must be a non-negative integer")
            chars = max_tokens * 4
            if len(content) <= chars or not chars:
                return content[:chars]
            return content[: chars - 3] + "..."
        if max_tokens <= 0:
            return "..."
        if len(content) // 4 <= max_tokens:
            return content
        new_len = max_tokens * 4
        return content[:new_len] + "..."

    @staticmethod
    def compress_message(
        message: Dict[str, Any], max_tokens: int = 200, *, strict: bool = False
    ) -> Dict[str, Any]:
        """Compress a message dict while preserving existing keys."""
        return {
            **message,
            "content": TokenPakMessage.compress_content(
                message.get("content", ""), max_tokens=max_tokens, strict=strict
            ),
        }
