# SPDX-License-Identifier: Apache-2.0
"""Opt-in strict compile for ContextPack: the whole rendered prompt fits the budget.

``ContextPack.compile()`` keeps its default per-block accounting. This path
runs only for ``compile(strict=True)``. It counts the rendered text,
separators included, never shortens or drops a critical block to meet the
total budget, and raises ``ValueError`` when the critical blocks cannot fit.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from tokenpak.core._limits import check_count, check_fraction, check_text
from tokenpak.core.tokens import tokenizer_name

from ._token_budget import count, truncate
from .report import Action, CompileReport, Decision

if TYPE_CHECKING:
    from .pack import CompiledResult, ContextPack

_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def _rank(priority: object) -> int:
    if type(priority) is str and (rank := _RANK.get(priority)) is not None:
        return rank
    check_text(priority, "priority")  # type: ignore[arg-type]
    try:
        return _RANK[priority.lower()]  # type: ignore[union-attr]
    except KeyError:
        raise ValueError("priority must be critical, high, medium or low.") from None


def _remove_for_budget(decision: Decision) -> None:
    decision.action = Action.REMOVED
    decision.reason = "over total budget"
    decision.tokens_after = 0
    decision.method = None


def _fit(
    pack: "ContextPack", order: list[int], parts: list[str], decisions: list[Decision]
) -> list[int]:
    """Select whole blocks first, with a partial last high block."""
    blocks = pack._blocks
    # Measure the protected prefix as delivered. Tokens can merge at
    # boundaries, so adding standalone counts can reject a valid prompt.
    required: list[int] = []
    for i in order:  # sorted by priority
        if blocks[i].priority.lower() != "critical":
            break
        required.append(i)
    prefix = pack.separator.join(parts[i] for i in required)
    used = count(prefix)
    if used > pack.budget:
        raise ValueError(
            f"critical blocks need {used} tokens, budget is {pack.budget}. "
            "Increase the budget or supply explicit block caps."
        )

    # The fallback counts the joined character length, including any
    # remainder from previous parts. BPE counts are verified after joining.
    by_chars = tokenizer_name() is None
    remaining = pack.budget - used
    if by_chars:
        remaining = 4 * pack.budget + (3 if pack.budget else 0) - len(prefix)
    gap = len(pack.separator) if by_chars else count(pack.separator)
    selected = required.copy()
    for i in order[len(required) :]:
        decision = decisions[i]
        available = remaining - (gap if selected else 0)
        cost = len(parts[i]) if by_chars else decision.tokens_after
        if cost > available:
            cap = available // 4 if by_chars else available
            if by_chars and available > 0 and cap == 0 and pack.budget:
                # The per-block counter has a one-token minimum.
                cap = 1
            if cap > 0 and decision.priority.lower() in ("critical", "high"):
                source = parts[i][:available] if by_chars else parts[i]
                cut, actual = truncate(source, cap)
                if cut:
                    parts[i] = cut
                    decision.action = Action.TRUNCATED
                    decision.reason = "truncated to fit total budget"
                    decision.tokens_after = actual
                    decision.method = None
                    cost = len(cut) if by_chars else actual
            if cost > available:
                _remove_for_budget(decision)
                continue
        remaining = available - cost
        selected.append(i)

    # With subword tokenizers a boundary can also increase the count.
    # Find a verified fitting prefix without removing a protected block.
    if not by_chars and count(pack.separator.join(parts[i] for i in selected)) > pack.budget:
        lo, hi = len(required), len(selected) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if count(pack.separator.join(parts[i] for i in selected[:mid])) <= pack.budget:
                lo = mid
            else:
                hi = mid - 1
        for i in selected[lo:]:
            _remove_for_budget(decisions[i])
        del selected[lo:]
    return selected


def compile_strict(pack: "ContextPack") -> "CompiledResult":
    """Render a prompt and one decision per input in insertion order.

    Report totals count the entire input and output, including separators.
    Per-block decisions count the text of that block alone. The total limit
    never shortens or discards a critical block. A cap explicitly set on a
    critical block still applies.
    """
    from .pack import CompiledResult

    started = time.perf_counter()
    check_count(pack.budget, "budget")
    check_fraction(pack.quality_threshold, "quality_threshold")
    check_text(pack.separator, "separator")

    # Use input positions as identity. Repeated labels from retrieval
    # sources must not overwrite each other's content or token counts.
    blocks = pack._blocks
    decisions: list[Decision] = []
    parts: list[str] = []
    tiers: list[list[int]] = [[], [], [], []]
    cuts: dict[tuple[str, int], tuple[str, int, str]] = {}
    by_chars = tokenizer_name() is None
    modified = False
    for index, block in enumerate(blocks):
        check_text(block.id, "id")
        check_text(block.type, "type")
        check_text(block.content, "content")
        rank = _rank(block.priority)
        tiers[rank].append(index)
        if block.max_tokens is not None:
            check_count(block.max_tokens, "max_tokens")
        if block.quality is not None:
            check_fraction(block.quality, "quality")

        text = block.content
        before = ((len(text) // 4 or 1) if text else 0) if by_chars else count(text)
        after = before
        action = Action.KEPT
        if rank >= 2 and block.quality is not None and block.quality < pack.quality_threshold:
            text, after = "", 0
            action = Action.REMOVED
            reason = f"below quality threshold ({block.quality:.2f} < {pack.quality_threshold:.2f})"
        elif block.max_tokens is not None and before > block.max_tokens:
            # Reuse an identical cut while keeping a distinct receipt per block.
            key = (text, block.max_tokens)
            if key not in cuts:
                excerpt, used = truncate(text, block.max_tokens)
                cuts[key] = (excerpt, used, f"exceeded block budget (max {block.max_tokens:,})")
            text, after, reason = cuts[key]
            action = Action.COMPACTED if text else Action.REMOVED
        elif not text:
            action = Action.REMOVED
            reason = "empty content"
        else:
            reason = f"{block.priority} priority"

        modified = modified or text is not block.content
        parts.append(text)
        decisions.append(
            Decision(
                block.id,
                block.type,
                action,
                reason,
                block.priority,
                before,
                after,
                quality=block.quality,
                method="extractive_truncation" if action == Action.COMPACTED else None,
            )
        )

    ordered = tiers[0] + tiers[1] + tiers[2] + tiers[3]
    survivors = [i for i in ordered if parts[i]]
    output = None
    if by_chars:
        # Count characters across block boundaries before rendering.
        total_chars = sum(map(len, parts))
        total_chars += max(0, len(survivors) - 1) * len(pack.separator)
        output_tokens = max(1, total_chars // 4) if survivors else 0
        input_tokens = output_tokens
        if modified:
            contents = [b.content for b in blocks if b.content]
            chars = sum(map(len, contents)) + (len(contents) - 1) * len(pack.separator)
            input_tokens = max(1, chars // 4) if contents else 0
    else:
        output = pack.separator.join(parts[i] for i in survivors)
        output_tokens = count(output)
        input_tokens = output_tokens
        if modified:
            input_tokens = count(
                pack.separator.join(blocks[i].content for i in ordered if blocks[i].content)
            )

    if output_tokens > pack.budget:
        survivors = _fit(pack, survivors, parts, decisions)
        output = pack.separator.join(parts[i] for i in survivors)
        output_tokens = count(output)
    elif output is None:
        output = pack.separator.join(parts[i] for i in survivors)

    report = CompileReport(
        input_blocks=len(blocks),
        output_blocks=len(survivors),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        budget=pack.budget,
        compile_time_ms=(time.perf_counter() - started) * 1000,
        decisions=decisions,
        final_order=[blocks[i].id for i in survivors],
    )
    return CompiledResult(text=output, report=report)
