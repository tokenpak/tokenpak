"""Base compaction engine interface."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional

from tokenpak.core._limits import check_count


@dataclass
class CompactionHints:
    """Compaction preferences.

    The heuristic engine budgets four characters per token (zero disables
    clipping). Matching lines and fenced code must fit intact. Recognized
    failures, headings and boundary sentences have priority over body text.
    Use preserve_patterns for identifiers that must survive a tight budget.
    """

    target_tokens: int = 1000
    preserve_patterns: Optional[List[str]] = None  # Regex patterns to never remove
    preserve_first_n_sentences: int = 1
    preserve_last_n_sentences: int = 0
    keep_headers: bool = True
    keep_code_blocks: bool = True
    aggressive: bool = False

    def validate(self) -> None:
        """Check mutable hints at the point of use."""
        for flag in ("keep_headers", "keep_code_blocks", "aggressive"):
            if not isinstance(getattr(self, flag), bool):
                raise ValueError(f"{flag} must be a boolean.")
        if self.preserve_patterns is not None:
            if not isinstance(self.preserve_patterns, (list, tuple)):
                raise ValueError("preserve_patterns must be a list of regex strings.")
            for index, pattern in enumerate(self.preserve_patterns):
                if not isinstance(pattern, str):
                    raise ValueError(f"preserve_patterns[{index}] must be a regex string.")
                try:
                    re.compile(pattern, re.MULTILINE)
                except (re.error, OverflowError) as exc:
                    raise ValueError(f"Invalid preserve_patterns[{index}]: {exc}") from exc
        check_count(self.target_tokens, "target_tokens")
        check_count(self.preserve_first_n_sentences, "preserve_first_n_sentences")
        check_count(self.preserve_last_n_sentences, "preserve_last_n_sentences")


class CompactionEngine(ABC):
    """Base class for compaction engines."""

    name: str = "base"

    @abstractmethod
    def compact(self, text: str, hints: Optional[CompactionHints] = None) -> str:
        """
        Compact text according to hints.

        Args:
            text: Input text to compact
            hints: Optional compaction hints

        Returns:
            Compacted text
        """
        pass

    def estimate_tokens(self, text: str) -> int:
        """Estimate token count for text."""
        return max(1, len(text) // 4)


__all__ = ["CompactionEngine", "CompactionHints"]
