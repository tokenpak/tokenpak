"""Budgeting and deterministic compression helpers for CrewAI contexts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Optional

from tokenpak.sdk._context import fit_document


def _check_budget(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
        raise ValueError("budget must be a non-negative integer")


def estimate_tokens(text: str) -> int:
    """Approximate token count without external tokenizer dependencies."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


@dataclass(frozen=True)
class CompressionResult:
    """Result returned by the deterministic context compressor."""

    text: str
    original_tokens: int
    compressed_tokens: int
    was_compressed: bool
    budget: int

    @property
    def savings_tokens(self) -> int:
        """Number of estimated tokens removed by compression."""
        return max(0, self.original_tokens - self.compressed_tokens)

    @property
    def savings_ratio(self) -> float:
        """Fraction of estimated tokens removed by compression."""
        if self.original_tokens == 0:
            return 0.0
        return self.savings_tokens / self.original_tokens


@dataclass(frozen=True)
class AgentContextConfig:
    """Optional per-agent override for context compression."""

    budget: Optional[int] = None
    prefix: str = ""
    suffix: str = ""


class TokenPakContext:
    """Manage budgets and usage accounting for multi-agent CrewAI runs."""

    def __init__(
        self,
        total_budget: int = 8000,
        per_agent_budget: Optional[int] = None,
        agent_overrides: Optional[Mapping[str, AgentContextConfig]] = None,
    ) -> None:
        _check_budget(total_budget)
        if per_agent_budget is not None:
            _check_budget(per_agent_budget)
        self.total_budget = total_budget
        self.per_agent_budget = (
            max(1, total_budget // 4) if per_agent_budget is None else per_agent_budget
        )
        self.agent_overrides = dict(agent_overrides or {})
        for override in self.agent_overrides.values():
            if override.budget is not None:
                _check_budget(override.budget)
        self._agent_tokens: Dict[str, int] = {}
        self._used = 0

    def allocate_budget(self, agent_id: str) -> int:
        """Cap each replacement context by the space left by all other agents."""
        override = self.agent_overrides.get(agent_id)
        requested = self.per_agent_budget
        if override and override.budget is not None:
            requested = override.budget
        free = self.total_budget - self._used + self._agent_tokens.get(agent_id, 0)
        return min(max(0, free), requested)

    def record_usage(self, agent_id: str, tokens_used: int) -> None:
        """Record non-negative token usage for an agent."""
        if (
            isinstance(tokens_used, bool)
            or not isinstance(tokens_used, int)
            or tokens_used >= 2**53
        ):
            raise ValueError("tokens_used must be an integer below 2**53")
        amount = max(0, tokens_used)
        self._used += amount - self._agent_tokens.get(agent_id, 0)
        self._agent_tokens[agent_id] = amount

    def get_usage(self) -> Dict[str, int]:
        """Get a copy of per-agent token usage."""
        return self._agent_tokens.copy()

    def remaining_budget(self) -> int:
        """Return the remaining global budget after recorded usage."""
        return max(0, self.total_budget - self._used)

    def reset_usage(self) -> None:
        """Clear recorded usage."""
        self._agent_tokens.clear()
        self._used = 0

    def report(self) -> Dict[str, int]:
        """Return a compact usage summary suitable for tests and logging."""
        return {
            "total_budget": self.total_budget,
            "per_agent_budget": self.per_agent_budget,
            "remaining_budget": self.remaining_budget(),
            "agents_tracked": len(self._agent_tokens),
        }

    def compress_text(
        self, text: str, budget: int, *, preserve_format: bool = False
    ) -> CompressionResult:
        """Fit text to a character estimate. Hooks preserve formatting by default."""
        _check_budget(budget)
        result = text if preserve_format else _normalize_text(text)
        limit = budget * 4
        if not limit:
            result = ""
        elif len(result) > limit:
            result = _fit_text(result, limit)
        return CompressionResult(
            text=result,
            original_tokens=estimate_tokens(text),
            compressed_tokens=estimate_tokens(result),
            was_compressed=result != text,
            budget=budget,
        )


def _fit_text(text: str, limit: int) -> str:
    """Preserve whole Markdown code examples and the tail of plain logs."""
    if not limit:
        return ""
    if len(text) <= limit:
        return text
    if "```" in text or "~~~" in text:
        return fit_document(text, limit, rate=1)
    return _clip_text(_dedupe_lines(text), limit)


def _normalize_text(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def _dedupe_lines(text: str) -> str:
    # Never drop repeated statements, indentation or fenced code delimiters.
    if (
        "```" in text
        or "~~~" in text
        or any(line.startswith((" ", "\t")) for line in text.splitlines())
    ):
        return text
    kept: list[str] = []
    for line in text.splitlines():
        if kept and line == kept[-1] and line and line.replace(" ", "").isalpha():
            continue
        kept.append(line)
    return "\n".join(kept)


def _clip_text(text: str, target_chars: int) -> str:
    if len(text) <= target_chars:
        return text
    if target_chars <= 12:
        return text[:target_chars]

    head = max(1, target_chars // 2 - 3)
    tail = max(1, target_chars - head - 5)
    return f"{text[:head]} ... {text[-tail:]}"
