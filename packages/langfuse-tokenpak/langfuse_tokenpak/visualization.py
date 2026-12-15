"""
visualization.py — Block visualization helpers for Langfuse traces.

Provides functions to render TokenPak block breakdowns as structured
data and ASCII summaries suitable for embedding in trace metadata.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count
from tokenpak.core.tokens import count_tokens

# Block type icons for visual identification in dashboards
BLOCK_TYPE_ICONS = {
    "instructions": "📋",
    "knowledge": "📚",
    "evidence": "🔍",
    "conversation": "💬",
    "memory": "🧠",
    "tool_output": "🔧",
    "system": "⚙️",
    "user": "👤",
    "assistant": "🤖",
}

PRIORITY_LABELS = {
    "critical": "🔴",
    "high": "🟠",
    "medium": "🟡",
    "low": "🟢",
    "optional": "⚪",
}


def block_to_dict(block: Any) -> Dict[str, Any]:
    """Normalize mappings, blocks and compile decisions without copying prompt text."""

    def read(field: str, default: Any = None) -> Any:
        return (
            block.get(field, default) if isinstance(block, dict) else getattr(block, field, default)
        )

    btype = str(read("type", read("block_type", "unknown")))
    priority = str(read("priority", "medium"))
    tokens = read("tokens_after", read("tokens", read("token_count")))
    if tokens is None:
        tokens = count_tokens(read("content", ""))
    check_count(tokens, "tokens")
    action = read("action")
    compacted = getattr(action, "value", action) in ("compacted", "truncated")
    return {
        "id": str(read("id", read("block_id", "unknown"))),
        "type": btype,
        "tokens": tokens,
        "priority": priority,
        "compacted": bool(read("compacted", read("compressed", compacted))),
        "source": read("source"),
        "icon": BLOCK_TYPE_ICONS.get(btype, "📄"),
        "priority_label": PRIORITY_LABELS.get(priority, "🟡"),
    }


def blocks_to_metadata(
    blocks: List[Any], budget: Optional[int] = None, *, delivered_tokens: Optional[int] = None
) -> Dict[str, Any]:
    """Prefer the real rendered total, including separators, when a receipt supplies it."""
    block_dicts = [block_to_dict(b) for b in blocks]
    content_tokens = sum(b["tokens"] for b in block_dicts)
    total_tokens = content_tokens if delivered_tokens is None else delivered_tokens
    check_count(total_tokens, "total_tokens")
    if budget is not None:
        check_count(budget, "budget")

    # Type distribution
    type_counts: Dict[str, int] = {}
    type_tokens: Dict[str, int] = {}
    for b in block_dicts:
        btype = b["type"]
        type_counts[btype] = type_counts.get(btype, 0) + 1
        type_tokens[btype] = type_tokens.get(btype, 0) + b["tokens"]

    type_distribution = {}
    for btype, tokens in type_tokens.items():
        pct = round(tokens / content_tokens * 100, 1) if content_tokens else 0
        type_distribution[btype] = {
            "count": type_counts[btype],
            "tokens": tokens,
            "percent": pct,
            "icon": BLOCK_TYPE_ICONS.get(btype, "📄"),
        }

    compacted_count = sum(1 for b in block_dicts if b["compacted"])

    result: Dict[str, Any] = {
        "version": "1.0",
        "blocks": block_dicts,
        "block_count": len(block_dicts),
        "total_tokens": total_tokens,
        "compacted_blocks": compacted_count,
        "type_distribution": type_distribution,
    }

    if budget is not None:
        utilization = round(total_tokens / budget * 100, 1) if budget > 0 else 0
        result["budget"] = budget
        result["utilization_pct"] = utilization
        result["tokens_remaining"] = max(0, budget - total_tokens)

    return result


def ascii_block_summary(blocks: List[Any], budget: Optional[int] = None) -> str:
    """
    Render an ASCII block summary for embedding in text traces.

    Example output:
        TokenPak Pack (3 blocks, 880 tokens)
        ├── 📋 instructions  [critical] 150 tok
        ├── 📚 knowledge     [high]     420 tok  [compacted]
        └── 🔍 evidence      [medium]   310 tok  source:pinecone
    """
    block_dicts = [block_to_dict(b) for b in blocks]
    total = sum(b["tokens"] for b in block_dicts)
    budget_str = f"/{budget}" if budget is not None else ""

    lines = [f"TokenPak Pack ({len(block_dicts)} blocks, {total}{budget_str} tokens)"]

    for i, b in enumerate(block_dicts):
        is_last = i == len(block_dicts) - 1
        prefix = "└──" if is_last else "├──"
        icon = b["icon"]
        btype = b["type"].ljust(14)
        priority = f"[{b['priority']}]".ljust(10)
        tok_str = f"{b['tokens']} tok"
        extras = []
        if b["compacted"]:
            extras.append("[compacted]")
        if b.get("source"):
            extras.append(f"src:{b['source']}")
        extra_str = "  " + "  ".join(extras) if extras else ""
        lines.append(f"{prefix} {icon} {btype} {priority} {tok_str}{extra_str}")

    return "\n".join(lines)
