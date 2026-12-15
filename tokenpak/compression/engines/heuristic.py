# SPDX-License-Identifier: Apache-2.0
"""Local, deterministic compaction with an explicit character estimate."""

import re
from collections import deque
from collections.abc import Iterator
from typing import Optional

from .._text_markers import FENCE, IMPORTANT_LINE, PLAIN_LINE
from .base import CompactionEngine, CompactionHints

_REQUIRED, _DIAGNOSTIC, _HEADING, _EDGE, _BODY = range(5)
_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\r?\n+")


def _protected(text: str, hints: CompactionHints) -> Iterator[tuple[int, int]]:
    """Merge whole fences and lines matched by a preservation rule."""
    spans = []
    if hints.keep_code_blocks:
        marker = ""
        start = 0
        for match in FENCE.finditer(text):
            if not marker:
                marker, start = match[1], match.start()
            elif match[1].startswith(marker) and not match[2].strip():
                spans.append((start, match.end()))
                marker = ""
        if marker:
            spans.append((start, len(text)))

    for pattern in hints.preserve_patterns or ():
        line_end = -1
        for match in re.finditer(pattern, text, re.MULTILINE):
            if match.start() == match.end() or match.end() <= line_end:
                continue
            start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end() - 1)
            if line_end < 0:
                line_end = len(text)
            spans.append((start, line_end))

    left = right = -1
    for start, end in sorted(spans):
        if start > right:
            if right >= 0:
                yield left, right
            left = start
        right = max(right, end)
    if right >= 0:
        yield left, right


def _prose(text: str, hints: CompactionHints) -> Iterator[tuple[int, str]]:
    """Prioritize failure messages and headings over ordinary body text."""
    start = 0
    marker = IMPORTANT_LINE if ":" in text else PLAIN_LINE
    for match in marker.finditer(text):
        if match["heading"] and not hints.keep_headers:
            continue
        yield from _sentences(text[start : match.start()], hints)
        rank = _HEADING if match["heading"] else _DIAGNOSTIC
        yield rank, match[0].rstrip("\r")
        start = match.end()
    yield from _sentences(text[start:], hints)


def _sentences(text: str, hints: CompactionHints) -> Iterator[tuple[int, str]]:
    text = text.strip("\r\n")
    if not text:
        return
    first, last = hints.preserve_first_n_sentences, hints.preserve_last_n_sentences
    if not first and not last:
        yield _BODY, text
        return
    # Only the requested boundaries are needed, even for multi-megabyte logs.
    tail: deque[int] = deque(maxlen=min(last, len(text)))
    left = seen = 0
    for match in _BOUNDARY.finditer(text):
        seen += 1
        if seen == first:
            left = match.end()
        if last:
            tail.append(match.end())
        elif seen >= first:
            break
    if not seen and not last:
        yield _BODY, text
        return
    if seen < first + last:
        yield _EDGE, text
        return
    right = tail[0] if last else len(text)
    if left:
        yield _EDGE, text[:left].rstrip()
    if left < right:
        yield _BODY, text[left:right].rstrip()
    if last:
        yield _EDGE, text[right:]


def _fit(parts: list[tuple[int, str]], limit: int) -> str:
    """Reserve required content first and emit retained fragments in input order."""
    if not limit or sum(len(s) + 1 for _, s in parts) <= limit + 1:
        return "\n".join(s for _, s in parts)
    remaining = limit + 1  # Each retained part uses one separator except the last.
    chosen = {}
    # Recent diagnostics usually describe the current failure in a long build.
    order = sorted(
        range(len(parts)), key=lambda i: (parts[i][0], -i if parts[i][0] == _DIAGNOSTIC else i)
    )
    for index in order:
        priority, content = parts[index]
        if len(content) + 1 > remaining:
            if priority == _REQUIRED:
                raise ValueError("Protected context cannot fit target_tokens")
            if remaining <= 1:
                break
            content = content[: remaining - 2].rstrip() + "…"
        chosen[index] = content
        remaining -= len(content) + 1
    return "\n".join(chosen[i] for i in sorted(chosen))


class HeuristicEngine(CompactionEngine):
    """Compact prose locally while retaining code, identifiers and instructions."""

    name = "heuristic"

    def __init__(self) -> None:
        from ..processors.text import TextProcessor

        self._processors = (TextProcessor(aggressive=False), TextProcessor(aggressive=True))

    def compact(self, text: str, hints: Optional[CompactionHints] = None) -> str:
        """Fit four characters per estimated token, including separators and markers."""
        hints = hints or CompactionHints(aggressive=True)
        hints.validate()
        if not text:
            return text

        processor = self._processors[bool(hints.aggressive)]
        spans = list(_protected(text, hints))
        limit = hints.target_tokens * 4
        if not spans and not hints.preserve_last_n_sentences and "#" not in text:
            plain = processor.process(text, "")
            first = _BOUNDARY.split(text, maxsplit=1)[0]
            if hints.preserve_first_n_sentences <= 1 and (
                first == text or not hints.preserve_first_n_sentences or plain.startswith(first)
            ):
                # The processor already kept diagnostics. If the excerpt fits,
                # never rescan thousands of discarded lines looking for them.
                plain = plain or text
                if not limit or len(plain) <= limit:
                    return plain
                if IMPORTANT_LINE.search(plain):
                    return _fit(list(_prose(plain, hints)), limit)
                return _fit([(_BODY, plain)], limit)
            if plain == text and (not limit or len(plain) <= limit):
                return plain

        parts: list[tuple[int, str]] = []
        start = 0
        for left, right in spans:
            parts.extend(_prose(text[start:left], hints))
            parts.append((_REQUIRED, text[left:right].rstrip("\r\n")))
            start = right
        parts.extend(_prose(text[start:], hints))
        for index, (priority, content) in enumerate(parts):
            if priority == _BODY:
                parts[index] = (priority, processor.process(content, ""))
        compacted = [(rank, part) for rank, part in parts if part]
        return _fit(compacted, limit)
