# SPDX-License-Identifier: Apache-2.0
"""Token counts and cuts for the opt-in bounded prompt paths.

The default compiler keeps its own counter. These helpers serve only the
new strict compile, recipe receipts and ``python -m tokenpak.sdk``. They
read model control-token spellings in source files and logs as literal text,
and never cut text through a UTF-8 code point.
"""

from __future__ import annotations

from typing import Any, Optional

from tokenpak.core.tokens import _count_ordinary
from tokenpak.core.tokens import _prompt_encoder as _get_encoder


def _encode(enc: Any) -> Any:
    return getattr(enc, "encode_ordinary", enc.encode)


def count(text: str) -> int:
    """Count with cl100k_base when installed, otherwise about four characters a token."""
    return _count_ordinary(text)


def _token_prefix(enc: Any, text: str, limit: int) -> Optional[tuple[str, int]]:
    """Use the tokenizer's byte decoder when available. Verify the rendered prefix."""
    decode = getattr(enc, "decode_bytes", None)
    if not callable(decode):
        return None
    encode = _encode(enc)
    # Grow a prefix instead of re-encoding the entire tail for a small excerpt.
    end = min(len(text), max(64, limit * 4))
    while True:
        ids = encode(text[:end])
        if len(ids) > limit:
            break
        if end == len(text):
            return text, len(ids)
        end = min(len(text), end * 2)
    # One character may span several tokens. Drop only a dangling partial
    # code point. A non-prefix or an oversized re-encoding uses the fallback.
    prefix = decode(ids[:limit]).decode("utf-8", errors="ignore")
    if not text.startswith(prefix):
        return None
    used = count(prefix)
    return (prefix, used) if used <= limit else None


def truncate(text: str, max_tokens: int, *, known_tokens: int | None = None) -> tuple[str, int]:
    """Return a verified prefix of at most ``max_tokens`` and its count."""
    if max_tokens <= 0 or not text:
        return "", 0
    # Only pass a receipt for this exact source, never for a larger slice.
    current = count(text) if known_tokens is None else known_tokens
    if current <= max_tokens:
        return text, current

    # Search character offsets, so a cut cannot split UTF-8 bytes.
    enc = _get_encoder()
    if enc is None:
        best_text = text[: max_tokens * 4]
        best_count = count(best_text)
    elif (direct := _token_prefix(enc, text, max_tokens)) is not None:
        best_text, best_count = direct
    else:
        left, right = 0, len(text) - 1
        best_count = 0
        while left < right:
            mid = (left + right + 1) // 2
            used = count(text[:mid])
            if used <= max_tokens:
                left, best_count = mid, used
            else:
                right = mid - 1
        best_text = text[:left]

    # A marker can cost several tokens. Keep the verified prefix when a
    # word boundary would waste most of it or the marker does not fit.
    if len(best_text) > 10:
        boundary = best_text.rfind(" ")
        if boundary * 4 >= len(best_text) * 3 and not best_text[boundary - 1].isspace():
            marked = best_text[:boundary] + "…"
            marked_count = count(marked)
            if marked_count <= max_tokens:
                return marked, marked_count

    return best_text, best_count
