# SPDX-License-Identifier: Apache-2.0
"""`tokenpak compress` — compress text/JSON/code and show savings.

Free-tier feature (L5). Runs fully offline — no proxy dependency. Useful
for developers to preview how tokenpak compresses arbitrary content before
wiring the proxy into their workflow.

What it does:
    - Read content from --file or stdin.
    - Run HeuristicEngine (rule-based, no ML deps) with sensible defaults.
    - Minify JSON without dropping provider fields or editing tool calls.
    - Deduplicate exact repeats in simple role/content arrays only.
    - Report original vs compressed size + token delta.
    - --verbose prints the compressed output itself.
    - --json emits a structured report for downstream tooling.

Pro-compatibility hook: the compression engine is pluggable — a Pro tier
can register `LLMLinguaEngine` or Pro-specific processors via the existing
``tokenpak/compression/engines/__init__.py`` registry and this command
picks it up without further changes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tokenpak.cli._prompt_input import read_prompt
from tokenpak.cli._ui import console_text

__all__ = ["CompressReport", "compress", "run_compress"]


@dataclass
class CompressReport:
    source: str = "<stdin>"
    engine: str = "heuristic"
    original_chars: int = 0
    original_tokens: int = 0
    compressed_chars: int = 0
    compressed_tokens: int = 0
    compressed: str = ""  # included in JSON; kept out of text summary unless verbose
    dedup_turns_removed: int = 0  # non-zero only when input was a messages list

    @property
    def chars_saved(self) -> int:
        return max(0, self.original_chars - self.compressed_chars)

    @property
    def tokens_saved(self) -> int:
        return max(0, self.original_tokens - self.compressed_tokens)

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
        return d


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


# The JSON decoder checks the grammar. Work on the original lexemes so a
# numeric argument, duplicate object key or escape spelling survives a pipe.
_JSON_PARTS = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[ \t\r\n]+')


def _compact_json(text: str, report: CompressReport) -> str:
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
        isinstance(data, list)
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
        if any(re.search(r"[\ud800-\udfff]", m["content"]) for m in data):
            return text
        deduped = dedup_messages(data, threshold=1.0)
        if len(deduped) < len(data):
            report.dedup_turns_removed = len(data) - len(deduped)
            report.engine = "json+dedup"
            return json.dumps(deduped, ensure_ascii=False, separators=(",", ":"))

    return _JSON_PARTS.sub(lambda m: m[0] if m[0].startswith('"') else "", text)


def compress(text: str, source: str = "<stdin>") -> CompressReport:
    """Compact content locally. Keep the original if the candidate grows."""
    report = CompressReport(
        source=source, original_chars=len(text), original_tokens=_estimate_tokens(text)
    )
    if text.lstrip().startswith(("[", "{")):
        report.compressed = _compact_json(text, report)
    else:
        from tokenpak.compression.engines.heuristic import HeuristicEngine

        engine = HeuristicEngine()
        try:
            report.compressed = engine.compact(text)
            report.engine = engine.name
        except Exception as exc:
            report.compressed = text
            report.engine = f"heuristic (error: {exc})"

    if not report.compressed.strip() or len(report.compressed) > len(text):
        report.compressed = text
        report.dedup_turns_removed = 0
    report.compressed_chars = len(report.compressed)
    report.compressed_tokens = _estimate_tokens(report.compressed)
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
    lines.append("")
    if verbose:
        lines.append("  " + "─" * 40)
        lines.append("  Compressed output:")
        lines.append("")
        # Indent for readability
        for ln in report.compressed.splitlines()[:200]:
            lines.append("    " + ln)
        if len(report.compressed.splitlines()) > 200:
            lines.append("    … (truncated — full output available via --json)")
        lines.append("")
    return console_text("\n".join(lines))


def run_compress(args: argparse.Namespace) -> int:
    """CLI handler."""
    as_json = getattr(args, "json", False) or getattr(args, "as_json", False)
    try:
        path = getattr(args, "file", None)
        source = str(Path(path)) if path else "<stdin>"
        text = read_prompt(path)
        if not text.strip():
            raise ValueError("empty input — nothing to compress")
    except (OSError, ValueError) as exc:
        if as_json:
            print(json.dumps({"state": "error", "message": str(exc)}))
        else:
            print(f"compress: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, FileNotFoundError) else 1

    report = compress(text, source=source)
    if as_json:
        print(json.dumps(report.to_dict(), indent=2))
    elif getattr(args, "raw", False):
        # Avoid implicit newlines, platform newline conversion and code pages.
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(report.compressed.encode("utf-8"))
        else:
            sys.stdout.write(report.compressed)
    else:
        print(_render_text(report, verbose=getattr(args, "verbose", False)))
    return 0
