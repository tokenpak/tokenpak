# SPDX-License-Identifier: Apache-2.0
"""Shared estimates for adapters that expose a character-based budget."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from typing import Any

from tokenpak.core._limits import check_count, check_text


def check_rate(rate: float) -> None:
    if isinstance(rate, bool) or not isinstance(rate, (float, int)) or not 0 < rate <= 2**53 - 1:
        raise ValueError("avg_tokens_per_char must be positive and finite")


def estimate(value: Any, rate: float = 0.25) -> int:
    """Count text directly and charge structured content at its compact JSON size."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return math.ceil(len(value) * rate)


def clip(text: str, budget: int, rate: float, marker: str = "...") -> str:
    """Keep a text prefix and include any omission mark in the same budget."""
    if estimate(text, rate) <= budget:
        return text
    length = max(0, int(budget / rate))
    while length > 0 and math.ceil(length * rate) > budget:
        length -= 1
    if length <= len(marker):
        return text[:length]
    return text[: length - len(marker)] + marker


def select_history(
    messages: Sequence[dict[str, Any]],
    budget: int,
    cost: Callable[[dict[str, Any]], int],
    *,
    keep_recent: int = 1,
    field: str = "budget",
) -> list[dict[str, Any]]:
    """Reserve policy and current messages, then keep a contiguous recent suffix.

    Each assistant call and the tool replies that follow it form one unit.
    Split calls can cause a provider to reject an otherwise valid history.
    """
    check_count(keep_recent, "keep_recent")
    groups: list[tuple[int, int, int, bool]] = []
    start = 0
    while start < len(messages):
        end = start + 1
        msg = messages[start]
        if msg.get("tool_calls") or msg.get("function_call"):
            while end < len(messages) and messages[end].get("role") in ("tool", "function"):
                end += 1
        required = msg.get("role") in ("system", "developer") or end > len(messages) - keep_recent
        size = sum(cost(messages[i]) for i in range(start, end))
        groups.append((start, end, size, required))
        if required:
            budget -= size
        start = end
    if budget < 0:
        raise ValueError(f"Required context exceeds {field}")
    keep = [False] * len(messages)
    exhausted = False
    for start, end, size, required in reversed(groups):
        if not required:
            if exhausted or size > budget:
                exhausted = True
                continue
            budget -= size
        for i in range(start, end):
            keep[i] = True
    return [m for i, m in enumerate(messages) if keep[i]]


def fit_document(
    text: str,
    budget: int,
    *,
    rate: float = 0.25,
    keep_headers: bool = True,
    keep_code: bool = True,
    marker: str = "...",
) -> str:
    """Keep headings and whole Markdown fences before filling space with prose."""
    check_text(text, "text")
    check_count(budget, "budget")
    check_rate(rate)
    check_text(marker, "marker")
    if not isinstance(keep_headers, bool) or not isinstance(keep_code, bool):
        raise ValueError("keep_headers and keep_code must be booleans.")
    if estimate(text, rate) <= budget:
        return text
    if not budget:
        return ""
    if not (keep_headers or keep_code) or not any(c in text for c in ("#", "~", "\x60")):
        return clip(text, budget, rate, marker)
    # A positive result of the preceding estimate bounds this division.
    limit = int(budget / rate)
    while limit > 0 and math.ceil(limit * rate) > budget:
        limit -= 1
    lines = text.splitlines(keepends=True)
    sections: list[tuple[int, str]] = []
    index = 0
    while index < len(lines):
        start = index
        line = lines[index]
        index += 1
        fence = re.match(r"^ {0,3}(\x60{3,}|~{3,})", line) if keep_code else None
        if fence:
            delimiter = fence.group(1)
            while index < len(lines):
                end = lines[index].strip()
                index += 1
                if end.startswith(delimiter) and not end.strip(delimiter[0]):
                    sections.append((0, "".join(lines[start:index])))
                    break
            # An unterminated fence cannot be preserved as a complete sample.
        elif keep_headers and re.match(r"^ {0,3}#{1,6}\s", line):
            sections.append((1, line))
        else:
            sections.append((2, line))
    output: dict[int, str] = {}
    for priority in (0, 1, 2):
        for pos, (kind, content) in enumerate(sections):
            if not limit:
                break
            if kind != priority:
                continue
            if len(content) > limit:
                if priority != 2:
                    continue
                content = (
                    content[: limit - len(marker)] + marker
                    if limit > len(marker)
                    else content[:limit]
                )
                if any(idx > pos for idx in output):
                    content = content[:-1] + "\n"
            output[pos] = content
            limit -= len(content)
    return "".join(output[i] for i in range(len(sections)) if i in output).rstrip("\r\n")
