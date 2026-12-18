# SPDX-License-Identifier: Apache-2.0
"""`tokenpak optimize --file <path>` — analyze a prompt for token-reduction.

Free-tier feature (L21). The analyzer is a read-only linter that surfaces
reword candidates — it never modifies files. Users review the suggestions
and hand-apply the ones that make sense.

What it reports:
    - Baseline token count (char//4 heuristic).
    - Whitespace bloat: blank-line runs, trailing whitespace.
    - Repeated phrases (4+ word collocations appearing >=3 times).
    - Verbose phrasing patterns with concrete replacements
      ("in order to" -> "to", "make sure that" -> "ensure", etc.).
    - Estimated savings if every suggestion is applied.

Design notes:
    - No LLM call, no proxy dependency — runs fully offline.
    - Deterministic: same input -> same report.
    - Pro-compatible hook: ``analyze()`` returns a structured dict so Pro
      tiers can layer LLM-based rewording on top.
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tokenpak.cli._prompt_input import read_prompt

__all__ = ["Finding", "OptimizationReport", "analyze", "run_optimize_prompt"]

# Verbose-phrase replacements — conservative, widely-agreed redundancies.
_VERBOSE_PATTERNS: list[tuple[str, str, str]] = [
    # (human_label, regex_pattern, replacement)
    ("in order to", r"\bin order to\b", "to"),
    ("make sure that", r"\bmake sure (?:that )?", "ensure "),
    ("due to the fact that", r"\bdue to the fact that\b", "because"),
    ("at this point in time", r"\bat this point in time\b", "now"),
    ("in the event that", r"\bin the event that\b", "if"),
    ("a number of", r"\ba number of\b", "several"),
    ("with regard to", r"\bwith regard to\b", "about"),
    ("it is important to note that", r"\bit is important to note that\b", ""),
    ("please note that", r"\bplease note that\b", ""),
    ("as a matter of fact", r"\bas a matter of fact\b", ""),
    ("for the purpose of", r"\bfor the purpose of\b", "to"),
    ("in spite of the fact that", r"\bin spite of the fact that\b", "although"),
    ("on the grounds that", r"\bon the grounds that\b", "because"),
    ("the reason why", r"\bthe reason why\b", "why"),
    ("the question as to whether", r"\bthe question as to whether\b", "whether"),
]


@dataclass
class Finding:
    kind: str  # "whitespace" | "repeated_phrase" | "verbose"
    summary: str
    evidence: str = ""
    count: int = 1
    est_chars_saved: int = 0
    suggestion: str = ""


@dataclass
class OptimizationReport:
    source: str = "<unknown>"
    original_chars: int = 0
    original_tokens: int = 0
    findings: list[Finding] = field(default_factory=list)
    strategy: str = "balanced"

    @property
    def est_chars_saved(self) -> int:
        return sum(f.est_chars_saved for f in self.findings)

    @property
    def est_tokens_saved(self) -> int:
        return self.est_chars_saved // 4

    @property
    def est_pct_saved(self) -> float:
        if self.original_chars <= 0:
            return 0.0
        return 100.0 * self.est_chars_saved / self.original_chars

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "strategy": self.strategy,
            "est_tokens_after": self.original_tokens - self.est_tokens_saved,
            "original_chars": self.original_chars,
            "original_tokens": self.original_tokens,
            "est_chars_saved": self.est_chars_saved,
            "est_tokens_saved": self.est_tokens_saved,
            "est_pct_saved": round(self.est_pct_saved, 1),
            "findings": [
                {
                    "kind": f.kind,
                    "summary": f.summary,
                    "count": f.count,
                    "est_chars_saved": f.est_chars_saved,
                    "suggestion": f.suggestion,
                    "evidence": f.evidence,
                }
                for f in self.findings
            ],
        }


def _analyze_whitespace(text: str) -> tuple[list[Finding], str]:
    findings: list[Finding] = []

    # Anchor each run at its start, including long indentation in code.
    stripped, trailing = re.subn(r"(?<![ \t])[ \t]+(?=\r?\n|\Z)", "", text)
    if trailing:
        findings.append(
            Finding(
                kind="whitespace",
                summary="Trailing whitespace on lines",
                count=trailing,
                est_chars_saved=len(text) - len(stripped),
                suggestion="Strip trailing spaces/tabs from line endings.",
            )
        )

    shorter, blank_runs = re.subn(r"((?:\r?\n){2})(?:\r?\n)+", r"\1", stripped)
    if blank_runs:
        findings.append(
            Finding(
                kind="whitespace",
                summary="Consecutive blank-line runs",
                count=blank_runs,
                est_chars_saved=len(stripped) - len(shorter),
                suggestion="Collapse runs of 3+ newlines to a single blank line.",
            )
        )

    return findings, shorter


def _analyze_repeated_phrases(
    text: str, min_words: int = 4, min_occurrences: int = 3
) -> list[Finding]:
    """Find collocations of min_words+ that appear min_occurrences+ times."""
    words = text.split()
    if len(words) < min_words * min_occurrences:
        return []

    # Repeated n-grams overlap heavily. A single repeated instruction used to
    # produce ten suggestions whose combined "savings" exceeded the input.
    counts: Counter[tuple[str, ...]] = Counter()
    for n in (min_words, min_words + 2):
        counts.update(tuple(words[i : i + n]) for i in range(len(words) - n + 1))

    findings: list[Finding] = []
    used = bytearray(len(words))
    for parts, occurrences in counts.most_common(10):
        if occurrences < min_occurrences:
            break
        phrase = " ".join(parts)
        if len(phrase) <= 20:
            continue
        n = len(parts)
        starts: list[int] = []
        for i, word in enumerate(words):
            if word != parts[0] or (starts and i < starts[-1] + n):
                continue
            if not any(used[i : i + n]) and tuple(words[i : i + n]) == parts:
                starts.append(i)
        count = len(starts)
        est = (len(phrase) - 20) * (count - 1)
        if count < min_occurrences or est < 30:
            continue
        for start in starts:
            used[start : start + n] = b"\x01" * n
        findings.append(
            Finding(
                kind="repeated_phrase",
                summary=f"Phrase repeated {count}x",
                evidence=phrase[:80],
                count=count,
                est_chars_saved=est,
                suggestion="Consider naming this concept once and referring back by shorter name.",
            )
        )
    return findings


def _analyze_verbose_patterns(text: str) -> tuple[list[Finding], str]:
    findings: list[Finding] = []
    for label, pat, repl in _VERBOSE_PATTERNS:
        matches = list(re.finditer(pat, text, flags=re.IGNORECASE))
        if not matches:
            continue
        orig_chars = sum(m.end() - m.start() for m in matches)
        new_chars = len(repl) * len(matches)
        est = max(0, orig_chars - new_chars)
        if est < 5:
            continue
        text = re.sub(pat, repl, text, flags=re.IGNORECASE)
        findings.append(
            Finding(
                kind="verbose",
                summary=f'"{label}" ({len(matches)}x)',
                count=len(matches),
                est_chars_saved=est,
                suggestion=(
                    f'Replace "{label}" with "{repl.strip()}"'
                    if repl.strip()
                    else f'Drop "{label}"'
                ),
            )
        )
    return findings, text


def analyze(
    text: str, source: str = "<stdin>", *, strategy: str = "balanced"
) -> OptimizationReport:
    """Return a structured optimization report for the given text."""
    if strategy not in ("conservative", "balanced", "aggressive"):
        raise ValueError("strategy must be conservative, balanced or aggressive")
    report = OptimizationReport(source=source, strategy=strategy)
    report.original_chars = len(text)
    report.original_tokens = max(1, len(text) // 4)
    whitespace, shorter = _analyze_whitespace(text)
    report.findings.extend(whitespace)
    if strategy != "conservative":
        # Estimate each step against the remaining text, leaving the input intact.
        verbose, shorter = _analyze_verbose_patterns(shorter)
        report.findings.extend(verbose)
        report.findings.extend(
            _analyze_repeated_phrases(shorter, min_occurrences=2 if strategy == "aggressive" else 3)
        )
    report.findings.sort(key=lambda f: f.est_chars_saved, reverse=True)
    return report


def _render(report: OptimizationReport, *, show_diff: bool = False) -> str:
    lines: list[str] = [""]
    lines.append("  TOKENPAK optimize")
    lines.append("  " + "─" * 40)
    lines.append(f"  Source       {report.source}")
    lines.append(
        f"  Size         {report.original_chars:,} chars  (~{report.original_tokens:,} tokens)"
    )
    lines.append(f"  Strategy     {report.strategy}")
    if show_diff:
        after = report.original_tokens - report.est_tokens_saved
        lines.append(
            f"  Est. tokens  {report.original_tokens:,} -> {after:,} if all suggestions apply"
        )
    lines.append("")
    if not report.findings:
        lines.append("  ✅ No optimization opportunities found.")
        lines.append("")
        return "\n".join(lines)

    lines.append(
        f"  Estimated savings:  ~{report.est_chars_saved:,} chars  "
        f"(~{report.est_tokens_saved:,} tokens, {report.est_pct_saved:.1f}%)"
    )
    lines.append("")
    lines.append(f"  Findings ({len(report.findings)}):")
    shown = 0
    for f in report.findings:
        badge = {"whitespace": "⬜", "repeated_phrase": "🔁", "verbose": "✂️"}.get(f.kind, "•")
        lines.append(f"    {badge} [{f.kind}] {f.summary}")
        if f.evidence:
            lines.append(f"       evidence: {f.evidence}")
        lines.append(f"       save ~{f.est_chars_saved:,} chars — {f.suggestion}")
        shown += 1
        if shown >= 20:
            remaining = len(report.findings) - shown
            if remaining > 0:
                lines.append(f"    … +{remaining} more (use --json for full list)")
            break
    lines.append("")
    return "\n".join(lines)


def run_optimize_prompt(args: argparse.Namespace) -> int:
    """Handler for `tokenpak optimize --file <path>`."""
    import json as _json
    import sys

    try:
        path = getattr(args, "file", None)
        source = str(Path(path)) if path else "<stdin>"
        text = read_prompt(path)
        if not text.strip():
            raise ValueError("empty input — nothing to analyze")
    except (OSError, ValueError) as e:
        if getattr(args, "as_json", False) or getattr(args, "json", False):
            print(_json.dumps({"state": "error", "message": str(e)}))
        else:
            print(f"optimize: {e}", file=sys.stderr)
        return 2 if isinstance(e, FileNotFoundError) else 1

    report = analyze(text, source=source, strategy=getattr(args, "strategy", "balanced"))

    if getattr(args, "as_json", False) or getattr(args, "json", False):
        print(_json.dumps(report.to_dict(), indent=2))
    else:
        from tokenpak.cli._ui import console_text

        print(console_text(_render(report, show_diff=getattr(args, "show_diff", False))))

    return 0
