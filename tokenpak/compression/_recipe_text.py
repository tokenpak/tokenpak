# SPDX-License-Identifier: Apache-2.0
"""Line-oriented recipe operations for command output and reference text."""

from __future__ import annotations

import itertools
import re
from operator import itemgetter
from typing import Any

_Op = dict[str, Any]
_REGEX_FLAGS = {
    "I": re.I,
    "IGNORECASE": re.I,
    "M": re.M,
    "MULTILINE": re.M,
    "S": re.S,
    "DOTALL": re.S,
    "A": re.A,
    "ASCII": re.A,
    "X": re.X,
    "VERBOSE": re.X,
    "U": re.U,
    "UNICODE": re.U,
}


def compile_replace(op: _Op) -> re.Pattern[str]:
    names = op.get("flags", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise ValueError("flags must be a name or list of names")
    flags = re.MULTILINE if op.get("scope") == "line" else 0
    for name in names:
        if not isinstance(name, str) or name.upper() not in _REGEX_FLAGS:
            raise ValueError(f"unsupported regex flag {name!r}")
        flags |= _REGEX_FLAGS[name.upper()]
    if not isinstance(op.get("pattern"), str) or not op["pattern"]:
        raise ValueError("regex_replace needs a nonempty pattern")
    return re.compile(op["pattern"], flags)


def _regex(text: str, op: _Op) -> str:
    pattern = compile_replace(op)
    replacement = op.get("replacement", "")
    if op.get("replacement_fn") == "add_space_after_hash":
        replacement = r"\g<0> "
    if op.get("scope") == "inline":
        return "\n".join(pattern.sub(replacement, line) for line in text.split("\n"))
    return pattern.sub(replacement, text)


def _remove_lines(text: str, op: _Op) -> str:
    remove_blank = op.get("condition") == "blank_only"
    return "".join(
        line
        for line in text.splitlines(keepends=True)
        if (bool(line.strip()) if remove_blank else not line.lstrip().startswith("#"))
    )


def _empty_lines(text: str, op: _Op) -> str:
    limit = op.get("max_consecutive", 1)
    blanks = 0
    kept = []
    for line in text.splitlines(keepends=True):
        blanks = 0 if line.strip() else blanks + 1
        if blanks <= limit:
            kept.append(line)
    return "".join(kept)


# Match the content and terminator separately. A zero-length match at EOF
# would incorrectly add one empty line to a trailing run of blank lines.
_LINE = re.compile(r"(?!\Z)([^\r\n]*)(\r\n|[\r\n]|\Z)")


def _fold_runs(text: str, sep: str, limit: int, annotation: str) -> str:
    """Fold exact repeats in a log with a consistent line ending."""
    out: list[str] = []
    start = pos = 0
    length = len(text)
    while (end := text.find(sep, pos)) != -1:
        after = end + len(sep)
        row = text[pos:after]
        width = len(row)
        remaining = length - after
        if remaining >= width and not text.startswith(row, after):
            pos = after
            continue
        # Skip long runs in batches. Bound temporary storage for very wide rows.
        if remaining >= 16 * width and width <= 4096:
            batch = row * 16
            while text.startswith(batch, after):
                after += len(batch)
        while text.startswith(row, after):
            after += width
        count = (after - pos) // width
        ending = sep
        # A final unterminated line can complete the run. EOF alone cannot.
        if 0 < length - after == end - pos and text.endswith(text[pos:end]):
            count += 1
            after = length
            ending = ""
        if count >= limit:
            out.extend((text[start:end], annotation.replace("{count}", str(count)), ending))
            start = after
        pos = after
    if not out:
        return text
    out.append(text[start:])
    return "".join(out)


def _dedup(text: str, op: _Op) -> str:
    out: list[str] = []
    if op["type"] == "deduplicate_lines":
        seen = set()
        for line in text.splitlines():
            if line.strip() not in seen:
                seen.add(line.strip())
                out.append(line)
        return "\n".join(out) + ("\n" if text.endswith("\n") and out else "")

    # Copy untouched spans verbatim. A large, repeated log run needs only
    # its first and last line and a counter, regardless of its length.
    limit = op.get("min_run", 2)
    annotation = op.get("annotation", "")
    strip = op.get("strip_before_compare")
    if not strip and limit > 1:
        if "\r" not in text:
            return _fold_runs(text, "\n", limit, annotation)
        if text.count("\r") == text.count("\r\n") == text.count("\n"):
            return _fold_runs(text, "\r\n", limit, annotation)
    # Mixed line endings and whitespace-insensitive comparisons need a
    # content key separate from the original line terminator.
    key = (lambda m: m[1].strip()) if strip else itemgetter(1)
    start = 0
    for _, group in itertools.groupby(_LINE.finditer(text), key=key):
        first = last = next(group)
        count = 1
        for count, last in enumerate(group, 2):
            pass
        if count < limit:
            continue
        out.append(text[start : first.end(1)])
        out.append(annotation.replace("{count}", str(count)))
        out.append(last[2])
        start = last.end()
    if not out:
        return text
    out.append(text[start:])
    return "".join(out)


def _paragraphs(text: str, op: _Op) -> str:
    """Only merge paragraphs with identical words in the same order."""
    from difflib import SequenceMatcher

    threshold = op.get("similarity_threshold", 1.0)
    minimum = op.get("min_length", 80)
    seen: dict[str, str] = {}
    out = []
    for paragraph in re.split(r"\n[ \t]*\n", text):
        if len(paragraph) >= minimum:
            key = " ".join(paragraph.split())
            prior = seen.get(key)
            if prior is not None and (
                paragraph == prior or SequenceMatcher(None, prior, paragraph).ratio() >= threshold
            ):
                continue
            seen[key] = paragraph
        out.append(paragraph)
    return "\n\n".join(out)


def _remove_block(text: str, op: _Op) -> str:
    starts = [re.compile(p) for p in op["start_patterns"]]
    end = re.compile(op.get("end_pattern", r"^\s*$"))
    lines = text.splitlines(keepends=True)
    out = []
    i = 0
    while i < len(lines):
        if any(p.search(lines[i]) for p in starts):
            stop = min(len(lines), i + op.get("max_lines", 30))
            # A missing terminator must not eat the following source file.
            j = next((j for j in range(i + 1, stop) if end.search(lines[j])), None)
            if j is not None and all(
                line.lstrip().startswith(("#", "//", "/*", "*")) for line in lines[i:j]
            ):
                i = j + 1
                continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def _trailing(text: str, op: _Op) -> str:
    lines = text.splitlines(keepends=True)
    patterns = [re.compile(p) for p in op["patterns"]]
    limit = op.get("max_trailing_lines", 5)
    for i in range(len(lines) - 1, max(0, len(lines) - limit - 2), -1):
        if any(pattern.search(lines[i]) for pattern in patterns):
            return "".join(lines[: i + int(op.get("keep_marker", False))])
    return text


def _diff(text: str, op: _Op) -> str:
    context = op.get("context_lines", 2)
    lines = text.splitlines(keepends=True)
    out = []
    in_hunk = False
    pending = []
    before = False
    for line in lines:
        if line.startswith("diff --git"):
            in_hunk = False
        if in_hunk and line.startswith(" "):
            pending.append(line)
            continue
        change = in_hunk and line.startswith(("+", "-"))
        if pending:
            # Keep both margins of a long run. Overlapping margins are
            # coalesced so the same line is never charged twice.
            left = min(len(pending), context) if before else 0
            right = max(left, len(pending) - context) if change else len(pending)
            out.extend(pending[:left])
            out.extend(pending[right:])
            pending.clear()
        if line.startswith("@@"):
            in_hunk = True
        if change or op.get("keep_headers", True):
            out.append(line)
        before = change
    if before:
        out.extend(pending[:context])
    return "".join(out)


_FRAME = re.compile(r'^\s*(?:File ".+?", line \d+|at\s+\S+)')


def _trace(text: str, op: _Op) -> str:
    lines = text.splitlines(keepends=True)
    frames = [i for i, line in enumerate(lines) if _FRAME.match(line)]
    count = op.get("keep_frames", 5)
    if len(frames) <= count:
        return text
    marker = f"… {len(frames) - count} frames omitted\n"
    # Python places the failing frame last. JS and JVM stacks put it first.
    if lines[frames[0]].lstrip().startswith("File "):
        return "".join(lines[: frames[0]]) + marker + "".join(lines[frames[-count] :])
    return "".join(lines[: frames[count]]) + marker + "".join(lines[frames[-1] + 1 :])


_FILLERS = re.compile(
    r"\b(?:In conclusion|It is worth noting that|It should be noted that|"
    r"As mentioned (?:above|before|earlier)|Needless to say|Obviously|Clearly)\b,?[ \t]*",
    re.IGNORECASE,
)


def _simple(text: str, op: _Op) -> str:
    if op["type"] == "truncate_lines":
        limit = op.get("max_length", 120)
        return "\n".join(line[:limit] for line in text.split("\n"))
    if op["type"] == "keyword_filter":
        return "".join(
            line
            for line in text.splitlines(keepends=True)
            if any(kw in line for kw in op["keep_keywords"])
        )
    if op["type"] == "remove_filler_phrases":
        return _FILLERS.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text))


OPERATIONS = {
    "regex_replace": _regex,
    "remove_lines": _remove_lines,
    "strip_comments": _remove_lines,
    "remove_empty_lines": _empty_lines,
    "deduplicate_lines": _dedup,
    "dedup_consecutive_lines": _dedup,
    "dedup_repeated_lines": _dedup,
    "dedup_paragraphs": _paragraphs,
    "remove_block": _remove_block,
    "truncate_after": _trailing,
    "git_diff_compress": _diff,
    "truncate_stack_trace": _trace,
    "remove_filler_phrases": _simple,
    "collapse_whitespace": _simple,
    "truncate_lines": _simple,
    "keyword_filter": _simple,
}
