# SPDX-License-Identifier: Apache-2.0
"""Markdown outline and excerpt rules. Keep code fences independent of prose."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterator

_Op = dict[str, Any]
_FENCE = re.compile(r"^ {0,3}(~{3,}|`{3,})")
_LINK = re.compile(r"(?<!!)\[([^\]\n]+)\]\((https?://[^()\s]+)\)")
_HEADING = re.compile(r"^( {0,3})(#{1,6})(?!#)[ \t]*(.+)$")
_BULLET = re.compile(r"^( *)(?:[-*+]|\d+[.)])\s+(.+)$")


def _sections(text: str) -> Iterator[tuple[bool, list[str]]]:
    rows: list[str] = []
    close = None
    for line in text.splitlines(keepends=True):
        if close is not None:
            rows.append(line)
            if close.fullmatch(line.rstrip("\r\n")):
                yield True, rows
                rows = []
                close = None
            continue
        marker = _FENCE.match(line)
        if marker:
            if rows:
                yield False, rows
            rows = [line]
            close = re.compile(
                r" {0,3}" + re.escape(marker[1][0]) + "{" + str(len(marker[1])) + r",}[ \t]*"
            )
        else:
            rows.append(line)
    if rows:
        # An unfinished code block can be part of a streaming response.
        yield close is not None, rows


def _tables(rows: list[str]) -> str:
    out = []
    i = 0
    while i < len(rows):
        line = rows[i]
        if not line.strip().startswith("|") or i + 2 >= len(rows):
            out.append(line)
            i += 1
            continue
        end = i
        table = []
        while end < len(rows) and rows[end].strip().startswith("|"):
            table.append(
                [
                    v.strip()
                    for v in rows[end].strip().removeprefix("|").removesuffix("|").split("|")
                ]
            )
            end += 1
        width = len(table[0])
        if (
            len(table) > 2
            and all(len(r) == width for r in table)
            and all(re.fullmatch(r":?-+:?", col) for col in table[1])
            and all(r"\|" not in row and "`" not in row for row in rows[i:end])
        ):
            keep = [j for j in range(width) if any(r[j] for r in table[2:])]
            if 0 < len(keep) < width:
                for raw, columns in zip(rows[i:end], table):
                    out.append(
                        "| "
                        + " | ".join(columns[j] for j in keep)
                        + " |"
                        + ("\n" if raw.endswith("\n") else "")
                    )
                i = end
                continue
        out.extend(rows[i:end])
        i = end
    return "".join(out)


def _closed(rows: list[str]) -> bool:
    marker = _FENCE.match(rows[0])
    return bool(
        marker
        and len(rows) > 1
        and re.fullmatch(
            r" {0,3}" + re.escape(marker[1]) + re.escape(marker[1][0]) + r"*[ \t]*",
            rows[-1].rstrip("\r\n"),
        )
    )


def _markdown(text: str, op: _Op) -> str:
    kind = op["type"]
    parts = list(_sections(text))
    out: list[str] = []
    previous = 0
    refs: dict[str, str] = {}
    if kind == "md_consolidate_links":
        urls = Counter(
            m[2]
            for code, rows in parts
            if not code
            for line in rows
            if "`" not in line
            for m in _LINK.finditer(line)
        )
        n = 1
        for url, total in urls.items():
            if total >= op.get("min_occurrences", 2):
                while f"[tp{n}]" in text:
                    n += 1
                if (total - 1) * len(url) > (total + 1) * len(f"tp{n}") + 7:
                    refs[url] = f"tp{n}"
                    n += 1

    def reference(m: re.Match[str]) -> str:
        return f"[{m[1]}][{refs[m[2]]}]" if m[2] in refs else m[0]

    for code, rows in parts:
        if code:
            if (
                kind == "md_truncate_code_blocks"
                and len(rows) - 2 > max(op.get("min_block_lines", 50), op.get("max_lines", 20))
                and _closed(rows)
            ):
                rows = [
                    *rows[: op.get("max_lines", 20) + 1],
                    op.get("ellipsis", "…") + "\n",
                    rows[-1],
                ]
            out.extend(rows)
            continue
        if kind == "md_prune_empty_table_columns":
            out.append(_tables(rows))
            continue
        seen = set()
        for line in rows:
            if kind == "md_dedup_list_items":
                item = _BULLET.match(line)
                if item:
                    key = (item[1], item[2].strip())
                    if key in seen:
                        continue
                    seen.add(key)
                else:
                    seen.clear()
            elif kind == "md_consolidate_links" and "`" not in line:
                line = _LINK.sub(reference, line)
            elif kind in ("md_normalize_heading_levels", "md_normalize_formatting"):
                m = _HEADING.match(line)
                if m and m[3].strip():
                    level = len(m[2])
                    if kind == "md_normalize_heading_levels":
                        if previous:
                            level = min(level, previous + 1)
                        previous = level
                    line = m[1] + "#" * level + " " + m[3] + line[m.end() :]
                if kind == "md_normalize_formatting" and "`" not in line:
                    line = re.sub(r"\*{3,}([^\n*]+)\*{3,}", r"**\1**", line)
            out.append(line)
    if refs:
        out.append("\n\n" + "\n".join(f"[{name}]: {url}" for url, name in refs.items()))
    return "".join(out)


OPERATIONS = dict.fromkeys(
    (
        "md_dedup_list_items",
        "md_prune_empty_table_columns",
        "md_consolidate_links",
        "md_truncate_code_blocks",
        "md_normalize_heading_levels",
        "md_normalize_formatting",
    ),
    _markdown,
)
