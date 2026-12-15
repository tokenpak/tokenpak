# SPDX-License-Identifier: Apache-2.0
"""TokenPak wire format generator."""

import hashlib
from collections.abc import Mapping
from typing import Any, Dict, List

from tokenpak.core._limits import check_text


def make_slice_id(content: str, ref: str) -> str:
    """Generate a stable short slice_id from content + ref."""
    check_text(ref, "ref")
    check_text(content, "content")
    digest = hashlib.sha256(f"{ref}:{content}".encode()).hexdigest()[:8]
    return f"s_{digest}"


def pack(
    blocks: List[Dict[str, Any]],
    budget: int,
    metadata: Dict[str, Any] | None = None,
    *,
    preserve_whitespace: bool = False,
) -> str:
    """
    Produce TOKPAK wire format.

    Expected block keys: ref, type, quality, tokens, content
    Each block gets a stable short slice_id for citation tracking.
    Use preserve_whitespace for indentation-sensitive snippets.
    """
    metadata = metadata or {}
    used = sum(int(b.get("tokens", 0)) for b in blocks)

    lines = [
        "TOKPAK:1",
        f"BUDGET: {{max:{budget}, used:{used}}}",
        f"BLOCKS: {len(blocks)}",
    ]

    if metadata:
        meta_parts = [f"{k}={v}" for k, v in metadata.items()]
        lines.append("META: " + ", ".join(meta_parts))

    for block in blocks:
        content = block.get("content", "")
        if not isinstance(content, str):
            raise ValueError("content must be text")
        if not preserve_whitespace:
            content = content.strip()
        ref = block.get("ref", "unknown")
        slice_id = block.get("slice_id")
        if slice_id:
            check_text(content, "content")
            check_text(ref, "ref")
            check_text(slice_id, "slice_id")
        else:
            slice_id = make_slice_id(content, ref)

        # Build header line
        header = (
            f"[REF: {ref}] "
            f"[TYPE: {block.get('type', 'unknown')}] "
            f"[QUALITY: {float(block.get('quality', 1.0)):.2f}] "
            f"[TOKENS: {int(block.get('tokens', 0))}] "
            f"[SLICE: {slice_id}]"
        )

        # Append provenance if present (from SourceAdapter)
        prov = block.get("provenance")
        if prov is not None:
            if isinstance(prov, Mapping):
                src_type, src_id, src_ver = (
                    prov.get("source_type"),
                    prov.get("source_id"),
                    prov.get("source_version"),
                )
            else:
                src_type = getattr(prov, "source_type", None)
                src_id = getattr(prov, "source_id", None)
                src_ver = getattr(prov, "source_version", None)
            if src_type and src_id:
                header += f" [SOURCE: {src_type}:{src_id}]"
            if src_ver:
                header += f" [VERSION: {str(src_ver)[:16]}]"

        lines.extend(["---", header, content])

    lines.append("---")
    return "\n".join(lines)


__all__ = ["make_slice_id", "pack"]
