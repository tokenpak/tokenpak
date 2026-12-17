"""Bounded, local previews for line-oriented recipes."""

from __future__ import annotations

import re
from collections import deque
from difflib import SequenceMatcher
from itertools import groupby
from typing import Any


def _paragraphs(text: str, op: dict[str, Any]) -> str:
    # Track exact matches globally. Bound the more expensive comparison of
    # near duplicates to recent paragraphs, including across blank lines.
    seen: set[str] = set()
    recent: deque[list[str]] = deque(maxlen=8)
    keep = []
    for paragraph in re.split(r"\n[ \t]*\n+", text):
        normalized = " ".join(paragraph.split())
        if len(normalized) >= op["min_length"]:
            if normalized in seen:
                continue
            seen.add(normalized)
            words = normalized.split()
            threshold = op["similarity_threshold"]
            if threshold < 1 and any(
                SequenceMatcher(None, previous, words).ratio() >= threshold for previous in recent
            ):
                continue
            recent.append(words)
        keep.append(paragraph)
    return "\n\n".join(keep)


def _diff(lines: list[str], op: dict[str, Any]) -> list[str]:
    result: list[str] = []
    inside = False
    context = op["context_lines"]
    start = 0
    while start < len(lines):
        line = lines[start]
        if line.startswith("diff "):
            inside = False
        elif line.startswith("@@"):
            inside = True
        if inside and line.startswith(" "):
            stop = start + 1
            while stop < len(lines) and lines[stop].startswith(" "):
                stop += 1
            before = context if start and lines[start - 1].startswith(("+", "-")) else 0
            after = context if stop < len(lines) and lines[stop].startswith(("+", "-")) else 0
            if before + after >= stop - start:
                result.extend(lines[start:stop])
            else:
                result.extend(lines[start : start + before])
                result.append(f" ... {stop - start - before - after} context lines")
                result.extend(lines[stop - after : stop])
            start = stop
            continue
        if op["keep_headers"] or (inside and not line.startswith("@@")):
            result.append(line)
        start += 1
    return result


def _trace(lines: list[str], op: dict[str, Any]) -> list[str]:
    result: list[str] = []
    frames = 0
    skip_source = False
    omitted = 0
    for line in lines:
        if line.startswith("Traceback ("):
            frames = 0
        frame = re.match(r'^\s*(?:File ".+", line \d+|at\s+\S+)', line)
        if frame:
            frames += 1
            skip_source = frames > op["keep_frames"]
            if skip_source:
                omitted += 1
                continue
        elif skip_source and line[:1].isspace():
            continue
        elif not line[:1].isspace():
            if omitted:
                result.append(f"... {omitted} frames omitted")
                omitted = 0
            skip_source = False
            if frames and not op["keep_error_line"] and re.match(r"^\w+(?:Error|Exception):", line):
                continue
        result.append(line)
    if omitted:
        result.append(f"... {omitted} frames omitted")
    return result


def _headers(lines: list[str], op: dict[str, Any]) -> list[str]:
    starts = [re.compile(pattern) for pattern in op["start_patterns"]]
    end = re.compile(op["end_pattern"])
    result: list[str] = []
    i = 0
    while i < len(lines):
        if any(expression.search(lines[i]) for expression in starts):
            bound = min(len(lines), i + op["max_lines"] + 1)
            stop = next((j for j in range(i + 1, bound) if end.search(lines[j])), None)
            if stop is not None:
                i = stop + 1
                continue
        result.append(lines[i])
        i += 1
    return result


def line_preview(text: str, op: dict[str, Any]) -> str:
    kind = op["type"]
    if kind == "dedup_paragraphs":
        return _paragraphs(text, op)
    lines = text.splitlines()
    result: list[str] = []
    if kind == "remove_lines":
        if op["condition"] == "blank_only":
            result = [line for line in lines if line.strip()]
        else:
            result = [line for line in lines if not line.lstrip().startswith("#")]
    elif kind == "env_dedup_keys":
        seen: set[str] = set()
        last = op["keep"] == "last"
        for line in reversed(lines) if last else lines:
            match = re.match(r"^\s*(?:export\s+)?([a-zA-Z_]\w*)\s*=", line)
            if match:
                if match[1] in seen:
                    continue
                seen.add(match[1])
            result.append(line)
        if last:
            result.reverse()
    elif kind == "dedup_repeated_lines":
        for line, group in groupby(lines):
            count = sum(1 for _ in group)
            if count >= op["min_run"]:
                result.append(line + op["annotation"].replace("{count}", str(count)))
            else:
                result.extend([line] * count)
    elif kind == "dedup_consecutive_lines":
        for _, group in groupby(lines, key=str.strip if op["strip_before_compare"] else None):
            result.append(next(group))
    elif kind == "truncate_after":
        markers = [re.compile(pattern) for pattern in op["patterns"]]
        result = lines
        first = max(0, len(lines) - op["max_trailing_lines"] - 1)
        for i in range(len(lines) - 1, first - 1, -1):
            if any(pattern.search(lines[i]) for pattern in markers):
                result = lines[: i + int(op["keep_marker"])]
                break
    elif kind == "remove_block":
        result = _headers(lines, op)
    elif kind == "git_diff_compress":
        result = _diff(lines, op)
    elif kind == "truncate_stack_trace":
        result = _trace(lines, op)
    else:
        raise ValueError(f"Unknown line operation: {kind}")
    if lines == result:
        return text
    return "\n".join(result) + ("\n" if result and text.endswith("\n") else "")
