# SPDX-License-Identifier: Apache-2.0
"""Local text excerpts for Markdown, plaintext and HTML."""

import re

from .._text_markers import FENCE, IMPORTANT_LINE

# ============================================================
# PRE-COMPILED PATTERNS (module-level for reuse)
# ============================================================

_BULLET = re.compile(r"^[\s]*[-*+•]\s")
_NUMBERED = re.compile(r"^[\s]*\d+\.\s")
_SENTENCE_END = re.compile(r"[.!?](?:\s|$)")
_HTML_SCRIPT_STYLE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]+>")
_WHITESPACE = re.compile(r"\s+")

# High-signal keywords for aggressive mode
_HIGH_SIGNAL_KEYWORDS = frozenset(
    [
        "critical",
        "risk",
        "decision",
        "result",
        "metric",
        "cost",
        "error",
        "warning",
        "important",
        "action",
        "deadline",
        "budget",
        "requirement",
        "blocker",
        "priority",
        "todo",
        "fix",
        "bug",
    ]
)


class TextProcessor:
    """Compress text by preserving structure and aggressively reducing verbosity."""

    def __init__(self, aggressive: bool = True):
        self.aggressive = aggressive

    def process(self, content: str, path: str = "") -> str:
        """
        Produce a shorter excerpt. Keep the original for edits and verification.

        Aggressive strategy (default):
        - Keep all headers (# ## ###)
        - Keep bullet points, truncate to 80 chars
        - Keep numbered list items, truncate to 80 chars
        - For paragraphs >80 chars, keep first sentence (max 100 chars)
        - Drop low-signal boilerplate lines
        - Preserve code fences (but not prose around them)
        - Remove excessive blank lines
        - Strip HTML tags for .html files
        """
        if path.lower().endswith((".html", ".htm")):
            content = self._strip_html(content)

        lines = content.split("\n")
        result = []
        marker = ""
        prev_blank = False
        kept_in_section = 0

        # A leading horizontal rule alone is not YAML frontmatter.
        start = 0
        if lines[0].strip() == "---":
            for index, line in enumerate(lines[1:], 1):
                if line.strip() in ("---", "..."):
                    if any(re.match(r"^[\w.-]+:", s) for s in lines[1:index]):
                        start = index + 1
                    break

        for i, line in enumerate(lines):
            if i < start:
                continue
            stripped = line.strip()

            # A shorter or different marker inside an example is literal code.
            if marker or stripped.startswith(("\x60\x60\x60", "~~~")):
                fence = FENCE.match(line)
                if fence:
                    if not marker:
                        marker = fence[1]
                    elif fence[1].startswith(marker) and not fence[2].strip():
                        marker = ""
                result.append(line)
                prev_blank = False
                continue

            # Blank lines — collapse multiples
            if not stripped:
                if not prev_blank:
                    result.append("")
                prev_blank = True
                continue
            prev_blank = False

            # Keep headings and test failures even after ordinary detail is capped.
            if stripped.startswith("#"):
                result.append(line)
                kept_in_section = 0
                continue
            # Prefix diagnostics start with one of these letters. Typed
            # exceptions and file locations can start anywhere but need ':'.
            if (stripped[0] in "[AaEeFfNnPpTt" or ":" in stripped) and IMPORTANT_LINE.match(
                stripped
            ):
                result.append(line)
                continue
            listed = (stripped[0] in "-*+•" and _BULLET.match(stripped)) or (
                stripped[0].isdecimal() and _NUMBERED.match(stripped)
            )
            if self.aggressive and kept_in_section >= 5:
                if not (listed and self._has_signal(stripped)):
                    continue

            # Bullet/numbered points — truncate aggressively (using compiled patterns)
            if listed:
                max_len = 80 if self.aggressive else 120
                if len(stripped) > max_len:
                    result.append(line[:max_len].rsplit(" ", 1)[0] + "…")
                else:
                    result.append(line)
                kept_in_section += 1
                continue

            # Blockquotes — keep as-is
            if stripped.startswith(">"):
                result.append(line)
                kept_in_section += 1
                continue

            # Drop low-signal boilerplate in aggressive mode
            if self.aggressive and self._is_boilerplate(stripped):
                continue

            # Regular paragraphs — aggressively keep first sentence
            para_limit = 80 if self.aggressive else 150
            if len(stripped) > para_limit:
                first_sentence = self._first_sentence(
                    stripped, max_chars=100 if self.aggressive else 150
                )
                result.append(first_sentence)
            else:
                result.append(line)
            kept_in_section += 1

        return "\n".join(result).strip("\r\n")

    def _has_signal(self, line: str) -> bool:
        """Check if line contains high-signal keywords."""
        line_lower = line.lower()
        return any(kw in line_lower for kw in _HIGH_SIGNAL_KEYWORDS)

    def _first_sentence(self, text: str, max_chars: int = 150) -> str:
        """Extract the first sentence from text with max length."""
        match = _SENTENCE_END.search(text)
        if match:
            sent = text[: match.end()].strip()
            if len(sent) > max_chars:
                return sent[:max_chars].rsplit(" ", 1)[0] + "…"
            return sent
        if len(text) > max_chars:
            return text[:max_chars].rsplit(" ", 1)[0] + "…"
        return text

    def _is_boilerplate(self, line: str) -> bool:
        """Check if line is low-signal boilerplate."""
        low = line.lower()
        patterns = (
            "all rights reserved",
            "privacy policy",
            "terms of service",
            "click here",
            "subscribe",
            "follow us",
            "prepared by:",
            "powered by",
            "copyright",
        )
        return any(p in low for p in patterns)

    def _strip_html(self, content: str) -> str:
        """Remove HTML tags, keeping text content."""
        # Remove script and style blocks (using compiled pattern)
        content = _HTML_SCRIPT_STYLE.sub("", content)
        # Remove tags
        content = _HTML_TAG.sub(" ", content)
        # Collapse whitespace
        content = _WHITESPACE.sub(" ", content)
        return content.strip()
