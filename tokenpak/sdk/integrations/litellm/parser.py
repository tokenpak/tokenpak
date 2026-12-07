"""Parse TokenPak from LiteLLM-style request dicts.

Handles four detection patterns:

1. Explicit ``tokenpak`` kwarg — ``completion(tokenpak=pack)``
2. Message content with ``type: tokenpak`` — auto-detection in messages
3. Raw dict payload with a top-level ``"tokenpak"`` key
4. TOKPAK wire-format string in system message
"""

from __future__ import annotations

import re
from numbers import Real
from typing import Any, Dict, List, Optional, Tuple

from .formatter import _MAX_TOKEN_COUNT, _InvalidField

# Regex to detect TOKPAK wire-format preamble
_TOKPAK_PREAMBLE = re.compile(r"^TOKPAK:\d+", re.MULTILINE)
_MAX_BUDGET = int(_MAX_TOKEN_COUNT)
_BUDGET_SHAPE = (
    "a real non-boolean whole number or integer text in the inclusive range "
    f"0 through int({_MAX_TOKEN_COUNT!r})"
)


def parse_tokenpak_request(
    kwargs: Dict[str, Any],
) -> Tuple[Optional[Any], Dict[str, Any]]:
    """Extract a TokenPak from a LiteLLM completion kwargs dict.

    Returns:
        A tuple ``(pack, cleaned_kwargs)`` where ``pack`` is the detected
        TokenPak (or ``None``) and ``cleaned_kwargs`` has the ``tokenpak``
        key removed and is ready for ``litellm.completion(**cleaned_kwargs)``.
    """
    cleaned = dict(kwargs)

    # Pattern 1: explicit tokenpak kwarg
    if "tokenpak" in cleaned:
        pack = cleaned.pop("tokenpak")
        return pack, cleaned

    # Pattern 2: message content auto-detection
    messages: List[Dict] = cleaned.get("messages", [])
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if isinstance(content, dict) and content.get("type") == "tokenpak":
            pack_data = content.get("pack", content)
            # Remove the tokenpak message from the list
            new_messages = [m for j, m in enumerate(messages) if j != i]
            cleaned["messages"] = new_messages
            return pack_data, cleaned

    # Pattern 3: raw dict payload — called from proxy handler
    if "tokenpak" in (cleaned.get("_raw_body") or {}):
        raw = cleaned.pop("_raw_body", {})
        pack = raw["tokenpak"]
        return pack, cleaned

    # Pattern 4: existing system message is TOKPAK wire-format (passthrough)
    for msg in messages:
        if msg.get("role") == "system":
            content = msg.get("content", "")
            if isinstance(content, str) and _TOKPAK_PREAMBLE.search(content):
                # Already compiled — pass through as-is
                return None, cleaned

    return None, cleaned


def extract_budget_from_kwargs(kwargs: Dict[str, Any]) -> int:
    """Read an exact budget from tokenpak_budget, max_tokens, or 8000.

    Missing, null, empty text and numeric zero select the next source.
    Integer text, including zero, follows Python's int() string syntax.
    Real values must be exactly whole and booleans are excluded. The
    inclusive range is 0 through int(1.7976931348623157e+308).
    """
    budget = _read_budget(kwargs.get("tokenpak_budget"), "tokenpak_budget")
    if budget is None:
        budget = _read_budget(kwargs.get("max_tokens"), "max_tokens")
    return 8000 if budget is None else budget


def _read_budget(value: Any, field: str) -> Optional[int]:
    """Read a request budget, returning None for the supported fallback values."""
    if value is None or (isinstance(value, str) and not value):
        return None
    budget = _exact_budget(value, field)
    if budget == 0 and not isinstance(value, str):
        return None
    return budget


def _exact_budget(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, Real)):
        raise _InvalidField(field, _BUDGET_SHAPE)
    try:
        number = int(value)
    except (ValueError, OverflowError):
        raise _InvalidField(field, _BUDGET_SHAPE) from None
    # Use Python integers for the range check. A narrow real scalar can
    # overflow while casting the bound for a comparison in its own type.
    if not 0 <= number <= _MAX_BUDGET or (isinstance(value, Real) and value % 1 != 0):
        raise _InvalidField(field, _BUDGET_SHAPE)
    return number


def extract_compaction_from_kwargs(kwargs: Dict[str, Any]) -> str:
    """Extract compaction strategy from LiteLLM kwargs."""
    strategy = kwargs.get("tokenpak_compaction", "balanced")
    if strategy not in ("none", "balanced", "aggressive"):
        strategy = "balanced"
    return strategy
