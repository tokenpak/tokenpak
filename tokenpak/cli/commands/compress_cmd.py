# SPDX-License-Identifier: Apache-2.0
"""`tokenpak compress`: make JSON smaller without loss, or shorten text with `--lossy`.

It runs offline and needs no proxy.

- JSON loses only the white space between its parts, and a byte order mark before it.
- All other content stays as it is, byte for byte: code, YAML, diffs, prose, logs.
- ``--lossy`` shortens such content with the rules of ``HeuristicEngine``. Lines get lost,
  and the report says how many. In an array of plain role/content messages, only the last
  one of exact copies stays. Other JSON, and text that starts like JSON, loses nothing.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tokenpak.cli._prompt_input import read_prompt
from tokenpak.cli._ui import console_text

__all__ = ["CompressReport", "compress", "run_compress"]


@dataclass
class CompressReport:
    source: str = "<stdin>"
    engine: str = "passthrough"
    original_chars: int = 0
    original_tokens: int = 0
    compressed_chars: int = 0
    compressed_tokens: int = 0
    compressed: str = ""  # included in JSON; kept out of text summary unless verbose
    dedup_turns_removed: int = 0  # non-zero only when input was a messages list
    original_lines: int = 0  # without empty lines
    lost_lines: int = 0  # gone or shorter, only with ``--lossy``
    note: str = ""

    @property
    def chars_saved(self) -> int:
        return max(0, self.original_chars - self.compressed_chars)

    @property
    def tokens_saved(self) -> int:
        return max(0, self.original_tokens - self.compressed_tokens)

    @property
    def lossless(self) -> bool:
        return self.engine != "heuristic" and not self.dedup_turns_removed

    @property
    def pct_saved(self) -> float:
        if self.original_chars <= 0:
            return 0.0
        return 100.0 * self.chars_saved / self.original_chars

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["chars_saved"] = self.chars_saved
        d["tokens_saved"] = self.tokens_saved
        d["pct_saved"] = round(self.pct_saved, 1)
        d["lossless"] = self.lossless
        return d


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


# The JSON decoder checks the grammar. Work on the original lexemes so a
# numeric argument, duplicate object key or escape spelling survives a pipe.
_JSON_PARTS = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[ \t\r\n]+')


def _compact_json(text: str, report: CompressReport, lossy: bool) -> str:
    def check_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("repeated object key")
        return obj

    def invalid_number(value: str) -> None:
        raise ValueError("non-JSON numeric constant")

    try:
        data = json.loads(text, object_pairs_hook=check_keys, parse_constant=invalid_number)
    except (ValueError, RecursionError):
        # This could also be JSONL, an incomplete document, or a log excerpt.
        # A prose heuristic could silently change its meaning.
        report.engine = "passthrough"
        return text

    report.engine = "json"
    if (
        lossy
        and isinstance(data, list)
        and data
        and all(
            isinstance(m, dict)
            and set(m) == {"role", "content"}
            and m["role"] in ("user", "assistant", "system")
            and isinstance(m["content"], str)
            and m["content"].strip()
            for m in data
        )
    ):
        from tokenpak.compression.dedup import dedup_messages

        # Escaped lone surrogates must stay escaped. Hashing them with
        # replacement characters can also conflate distinct messages.
        if not any(re.search(r"[\ud800-\udfff]", m["content"]) for m in data):
            deduped = dedup_messages(data, threshold=1.0)
            if len(deduped) < len(data):
                report.dedup_turns_removed = len(data) - len(deduped)
                report.engine = "json+dedup"
                return json.dumps(deduped, ensure_ascii=False, separators=(",", ":"))

    return _JSON_PARTS.sub(lambda m: m[0] if m[0].startswith('"') else "", text)


def _lines(text: str) -> Counter[str]:
    return Counter(line.rstrip() for line in text.splitlines() if line.strip())


def _shorten(text: str, target_tokens: int, report: CompressReport) -> str:
    from tokenpak.compression.engines.heuristic import (  # type: ignore[attr-defined]
        CompactionHints,
        HeuristicEngine,
    )

    engine = HeuristicEngine()
    report.engine = engine.name
    return engine.compact(text, CompactionHints(target_tokens=target_tokens))


def compress(
    text: str, source: str = "<stdin>", *, lossy: bool = False, target_tokens: int = 0
) -> CompressReport:
    """Make JSON smaller without loss, and keep other content as it is.

    With *lossy*, shorten other content, and cut it at about *target_tokens* if this is
    not 0. Also leave out exact copies of messages. The original stays if the result is not
    smaller.
    """
    report = CompressReport(
        source=source, original_chars=len(text), original_tokens=_estimate_tokens(text)
    )
    content = text.removeprefix("\ufeff")
    before = _lines(content)
    report.original_lines = before.total()
    report.compressed = text
    if content.lstrip().startswith(("[", "{")):
        report.compressed = _compact_json(content, report, lossy)
        report.note = (
            "It starts like JSON, but it is not one document that can get smaller safely."
            if report.engine == "passthrough"
            else "Nothing can go without loss."
        )
    elif lossy:
        report.compressed = _shorten(content, target_tokens, report)
        report.note = "--lossy found nothing to shorten."
    else:
        report.note = "Only JSON gets smaller without loss. --lossy shortens other content."

    smaller = report.compressed.strip() and len(report.compressed) < len(text)
    if report.engine == "passthrough" or not smaller:
        report.compressed = text
        report.engine = "passthrough"
        report.dedup_turns_removed = 0
    elif report.engine == "heuristic":
        report.lost_lines = (before - _lines(report.compressed)).total()
        report.note = (
            f"{report.lost_lines:,} of {report.original_lines:,} lines are gone or shorter. "
            "Do not use the result as code or as complete instructions."
            if report.lost_lines
            else "Only empty lines or spaces are gone."
        )
    elif report.dedup_turns_removed:
        copies = "copy" if report.dedup_turns_removed == 1 else "copies"
        report.note = (
            f"{report.dedup_turns_removed:,} {copies} of a later message gone. "
            "An answer that a user gave two times is there only one time."
        )
    else:
        report.note = ""
    report.compressed_chars = len(report.compressed)
    report.compressed_tokens = _estimate_tokens(report.compressed)
    if report.engine != "heuristic" and 0 < target_tokens < report.compressed_tokens:
        report.note += f" The result has more than {target_tokens:,} tokens."
        report.note = report.note.strip()
    return report


def _render_text(report: CompressReport, verbose: bool) -> str:
    lines: list[str] = [""]
    lines.append("  TOKENPAK compress")
    lines.append("  " + "─" * 40)
    lines.append(f"  Source       {report.source}")
    lines.append(f"  Engine       {report.engine}")
    lines.append(
        f"  Original     {report.original_chars:,} chars  (~{report.original_tokens:,} tokens)"
    )
    lines.append(
        f"  Compressed   {report.compressed_chars:,} chars  (~{report.compressed_tokens:,} tokens)"
    )
    if report.dedup_turns_removed:
        lines.append(f"  Dedup        -{report.dedup_turns_removed} duplicate turn(s) removed")
    lines.append(
        f"  Saved        {report.chars_saved:,} chars  "
        f"({report.tokens_saved:,} tokens, {report.pct_saved:.1f}%)"
    )
    if report.note:
        label = "Not lossless"
        if report.lossless:
            label = "Unchanged" if report.engine == "passthrough" else "Note"
        lines.append(f"  {label:<12} {report.note}")
    lines.append("")
    if verbose:
        lines.append("  " + "─" * 40)
        lines.append("  Compressed output:")
        lines.append("")
        # Indent for readability
        content = report.compressed.splitlines()
        lines.extend("    " + ln for ln in content[:200])
        hidden = len(content) - 200
        if hidden > 0:
            more = "1 more line is" if hidden == 1 else f"{hidden:,} more lines are"
            lines.append("")
            lines.append(f"  This is only a preview: {more} not shown. --raw writes all of them.")
        lines.append("")
    return console_text("\n".join(lines))


def run_compress(args: argparse.Namespace) -> int:
    """CLI handler."""
    as_json = getattr(args, "json", False) or getattr(args, "as_json", False)
    lossy = getattr(args, "lossy", False)
    target_tokens = getattr(args, "target_tokens", None)
    try:
        if target_tokens is not None and not (lossy and target_tokens > 0):
            raise ValueError("--target-tokens needs --lossy and a number above 0")
        path = getattr(args, "file", None)
        source = str(Path(path)) if path else "<stdin>"
        text = read_prompt(path, encoding="utf-8")  # A byte order mark stays.
        if not text.removeprefix("\ufeff").strip():
            raise ValueError("empty input — nothing to compress")
    except (OSError, ValueError) as exc:
        if as_json:
            print(json.dumps({"state": "error", "message": str(exc)}))
        else:
            print(f"compress: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, FileNotFoundError) else 1

    report = compress(text, source=source, lossy=lossy, target_tokens=target_tokens or 0)
    raw = not as_json and getattr(args, "raw", False)
    try:
        if as_json:
            print(json.dumps(report.to_dict(), indent=2))
        elif not raw:
            print(_render_text(report, verbose=getattr(args, "verbose", False)))
        # Avoid implicit newlines, platform newline conversion and code pages.
        elif hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(report.compressed.encode("utf-8"))
        else:
            sys.stdout.write(report.compressed)
        sys.stdout.flush()
    except OSError as exc:
        return _output_failed(exc)
    # Without a place for messages, ``print`` would write into the data.
    if raw and lossy and report.note and sys.stderr:
        kind = "" if report.lossless else "not lossless: "
        print(f"compress: {kind}{report.note}", file=sys.stderr)
    return 0


def _output_failed(exc: OSError) -> int:
    # Python writes the rest of its buffer at the end. Give it a place.
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    # Windows takes that place for a terminal, and the question about updates would come.
    os.environ["TOKENPAK_NONINTERACTIVE"] = "1"
    if isinstance(exc, BrokenPipeError) or exc.errno == errno.EINVAL:  # EINVAL: on Windows.
        return 0  # The program behind the pipe, such as ``head``, has enough.
    print(f"compress: the result is not complete: {exc.strerror}", file=sys.stderr)
    return 1
