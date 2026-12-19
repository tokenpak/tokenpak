"""Markdown previews that keep fenced examples separate from their prose."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^( {0,3})(#{1,6})([ \t]+.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_LINK = re.compile(r"(?<!!)\[([^\]\n]+)\]\((https?://[^()\s]+)\)")


def _tables(lines: list[str]) -> list[str]:
    def split(line: str) -> list[str]:
        return [
            s.strip()
            for s in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))
        ]

    result = []
    i = 0
    while i < len(lines):
        if "|" not in lines[i] or i + 2 >= len(lines) or "|" not in lines[i + 1]:
            result.append(lines[i])
            i += 1
            continue
        first = split(lines[i])
        separator = split(lines[i + 1])
        if len(first) != len(separator) or not all(
            re.fullmatch(r":?-{3,}:?", s) for s in separator
        ):
            result.append(lines[i])
            i += 1
            continue
        j = i + 2
        rows = [first, separator]
        while j < len(lines) and "|" in lines[j]:
            rows.append(split(lines[j]))
            j += 1
        if len(rows) > 2 and all(len(row) == len(first) for row in rows):
            used = [idx for idx in range(len(first)) if any(row[idx] for row in rows[2:])]
        else:
            used = []
        if used and len(used) < len(first):
            result.extend("| " + " | ".join(row[k] for k in used) + " |" for row in rows)
        else:
            result.extend(lines[i:j])
        i = j
    return result


def _list_items(lines: list[str]) -> list[str]:
    # Compare the indentation and marker too, so an item only matches an
    # earlier item at the same nesting level. Trailing spaces do not count.
    seen: set[str] = set()
    result = []
    for i, line in enumerate(lines):
        item = _BULLET.match(line)
        continuation = i + 1 < len(lines) and lines[i + 1].startswith((" ", "\t"))
        key = line.rstrip()
        if not item or continuation:
            seen.clear()
        elif key in seen:
            continue
        else:
            seen.add(key)
        result.append(line)
    return result


def markdown_preview(text: str, op: dict[str, Any]) -> str:
    kind = op["type"]
    lines = text.splitlines()
    chunks: list[tuple[bool, list[str]]] = []
    i = start = 0
    while i < len(lines):
        fence = _FENCE.match(lines[i])
        if not fence:
            i += 1
            continue
        if i > start:
            chunks.append((False, lines[start:i]))
        close = re.compile(r"^ {0,3}" + fence[1][0] + "{" + str(len(fence[1])) + r",}\s*$")
        j = i + 1
        while j < len(lines) and not close.match(lines[j]):
            j += 1
        block = lines[i : j + 1]
        if (
            kind == "md_truncate_code_blocks"
            and j < len(lines)
            and j - i - 1 > max(op["min_block_lines"], op["max_lines"])
        ):
            block = [*block[: 1 + op["max_lines"]], op["ellipsis"], lines[j]]
        chunks.append((True, block))
        i = start = j + 1
    chunks.append((False, lines[start:]))

    counts: Counter[str] = Counter()
    refs: dict[str, str] = {}
    if kind == "md_consolidate_links":
        for code, chunk in chunks:
            if not code:
                counts.update(
                    m[2] for line in chunk if "`" not in line for m in _LINK.finditer(line)
                )
    occupied = set(re.findall(r"(?i)\[(tp-\d+)\]", text.lower()))
    serial = 1

    def replace_link(m: re.Match[str]) -> str:
        nonlocal serial
        url = m[2]
        if counts[url] < op["min_occurrences"]:
            return m[0]
        if url not in refs:
            while f"tp-{serial}" in occupied:
                serial += 1
            refs[url] = f"tp-{serial}"
            serial += 1
        return f"[{m[1]}][{refs[url]}]"

    result = []
    levels: list[int] = []
    for code, chunk in chunks:
        if code or kind == "md_truncate_code_blocks":
            result.extend(chunk)
        elif kind == "md_prune_empty_table_columns":
            result.extend(_tables(chunk))
        elif kind == "md_dedup_list_items":
            result.extend(_list_items(chunk))
        elif kind == "md_consolidate_links":
            result.extend(
                _LINK.sub(replace_link, line) if "`" not in line else line for line in chunk
            )
        elif kind == "md_normalize_heading_levels":
            for line in chunk:
                match = _HEADING.match(line)
                if match:
                    depth = len(match[2])
                    while levels and levels[-1] >= depth:
                        levels.pop()
                    levels.append(depth)
                    line = match[1] + "#" * len(levels) + match[3]
                result.append(line)
    if refs:
        result.append("")
        result.extend(f"[{label}]: {url}" for url, label in refs.items())
    if lines == result:
        return text
    return "\n".join(result) + ("\n" if result and text.endswith("\n") else "")
