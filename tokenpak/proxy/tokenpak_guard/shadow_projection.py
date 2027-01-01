# SPDX-License-Identifier: Apache-2.0
"""Shadow-only token projection decomposition and route-calibrated candidate.

Strictly for offline evaluation and opt-in shadow comparison.
This module never alters live TokenPakGuard admission decisions, policy
thresholds, reservations, or forwarded provider wire bytes.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from . import estimator
from ._context_window import _reservation_window
from ._gemini import guard_view
from .usage_anchor import Projection, _continues_stored_history, _stored_input

__all__: list[str] = []

_LARGEST_WINDOW = 1_000_000
_DEFAULT_OUTPUT_TOKENS = 4096

# Conservative per-turn framing allowance (role/control/special tokens).
_PLAIN_FRAMING_TOKENS = 8
# Plain-text continuation bounds (no unchanged prefix opaque items).
_MAX_PLAIN_SUFFIX_CHARS = 128
_MAX_PLAIN_SUFFIX_UTF8_BYTES = 384
# Opaque-prefix continuation visible-suffix bound (supports tool-loop turns).
_MAX_OPAQUE_ROUTE_SUFFIX_BYTES = 16_384

_BASIC_PROSE_PUNCTUATION = frozenset(".,?!'-")

_MEDIA_BLOCK_TYPES = frozenset(
    {
        "image",
        "input_image",
        "image_url",
        "input_audio",
        "document",
        "input_file",
        "file",
        "gemini_file",
    }
)
_MEDIA_KEYS = frozenset(
    {
        "inlineData",
        "inline_data",
        "fileData",
        "file_data",
        "image_url",
        "input_audio",
    }
)
_RESPONSES_TOOL_TYPES = frozenset(
    {
        "custom_tool_call",
        "custom_tool_call_output",
        "function_call",
        "function_call_output",
    }
)
_MESSAGES_TOOL_TYPES = frozenset(
    {
        "tool_use",
        "server_tool_use",
        "tool_result",
        "custom_tool_call",
        "custom_tool_call_output",
        "function_call",
        "function_call_output",
    }
)


def canonical_encode(body: object) -> bytes:
    """Serialize JSON preserving key order with compact separators."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class ShadowRouteSpec:
    """Route identity and verified context-window metadata for shadow eval.

    A count of another client, profile or session is no evidence for this one, so
    ``project_shadow`` pairs two requests only when all fields are the same. A field
    without a value is not known, so it is not the same as another one without a value.
    """

    name: str
    provider: str
    model: str
    field: str
    window: int | None
    client: str = ""
    profile: str = ""
    session: str = ""


@dataclass(frozen=True)
class ComponentBreakdown:
    """Disjoint, additive breakdown of standalone projected input + output."""

    visible_and_structure: int
    opaque: int
    tools: int
    tool_history: int
    files: int
    raw_allowance: int
    allowance: int
    estimated_cached: int
    output_allowance: int

    @property
    def standalone_input(self) -> int:
        return (
            self.visible_and_structure
            + self.opaque
            + self.tools
            + self.tool_history
            + self.files
            + self.allowance
        )


@dataclass(frozen=True)
class ShadowProjection:
    """Result of evaluating the conservative shadow projection candidate."""

    projected_input_tokens: int
    reason: str
    anchored: bool = False
    prefix_opaque_tokens: int = 0
    new_opaque_tokens: int = 0
    suffix_est_tokens: int = 0
    suffix_upper_tokens: int = 0
    capped_by_baseline: bool = False


def _is_responses_opaque_reasoning(item: object) -> bool:
    """True only for a validated top-level Responses reasoning item with string encrypted_content."""
    return (
        isinstance(item, dict)
        and item.get("type") == "reasoning"
        and isinstance(item.get("encrypted_content"), str)
        and bool(item["encrypted_content"])
    )


def _is_anthropic_redacted_thinking(block: object) -> bool:
    """True only for a validated Anthropic redacted_thinking block.

    Requires ``type == "redacted_thinking"``, a non-empty string ``data``
    field, and NO ``text`` field, so counting and clearing operate on the exact
    same string payload and never drop ambiguous or malformed content.
    """
    return (
        isinstance(block, dict)
        and block.get("type") == "redacted_thinking"
        and "text" not in block
        and isinstance(block.get("data"), str)
        and bool(block["data"])
    )


def _clear_opaque_items_in_place(items: list[Any], field: str, *, provider: str = "") -> None:
    """Clear only provider-validated opaque reasoning payloads on a private copy.

    Operates on the exact same validated field that ``opaque_tokens_in_items``
    counts:
    - ``field == "input"``: top-level Responses reasoning ``encrypted_content``.
    - ``field == "messages"`` on Anthropic routes (explicit
      ``provider == "anthropic"``): direct assistant content
      ``redacted_thinking`` ``data`` string (only when ``text`` is absent).

    Never inspects or clears arbitrary nested keys inside tool arguments, tool
    outputs, user turns, or OpenAI Chat messages.
    """
    if field == "input":
        for item in items:
            if _is_responses_opaque_reasoning(item):
                item["encrypted_content"] = ""
    elif field == "messages" and provider == "anthropic":
        for msg in items:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for blk in content:
                if _is_anthropic_redacted_thinking(blk):
                    blk["data"] = ""


def _clear_opaque_body_in_place(parsed: object, *, provider: str = "") -> None:
    """Clear provider-validated opaque reasoning payloads on a parsed request copy.

    Requires explicit ``provider == "anthropic"`` for ``messages``
    ``redacted_thinking`` blocks so counting and clearing always agree.
    """
    if not isinstance(parsed, dict):
        return
    if isinstance(parsed.get("input"), list):
        _clear_opaque_items_in_place(parsed["input"], "input", provider=provider)
    if isinstance(parsed.get("messages"), list) and provider == "anthropic":
        _clear_opaque_items_in_place(parsed["messages"], "messages", provider="anthropic")


def _strip_tool_history_in_place(parsed: dict[str, Any]) -> None:
    """Remove tool call and tool output items on a private copy."""
    if isinstance(parsed.get("input"), list):
        parsed["input"] = [
            item
            for item in parsed["input"]
            if not isinstance(item, dict) or item.get("type") not in _RESPONSES_TOOL_TYPES
        ]
    if isinstance(parsed.get("messages"), list):
        cleaned_messages = []
        for msg in parsed["messages"]:
            if not isinstance(msg, dict):
                cleaned_messages.append(msg)
                continue
            if msg.get("role") in ("tool", "function"):
                continue
            item = dict(msg)
            item.pop("tool_calls", None)
            item.pop("function_call", None)
            content = item.get("content")
            if isinstance(content, list):
                item["content"] = [
                    blk
                    for blk in content
                    if not isinstance(blk, dict) or blk.get("type") not in _MESSAGES_TOOL_TYPES
                ]
            cleaned_messages.append(item)
        parsed["messages"] = cleaned_messages
    if isinstance(parsed.get("contents"), list):
        cleaned_contents = []
        for entry in parsed["contents"]:
            if not isinstance(entry, dict):
                cleaned_contents.append(entry)
                continue
            item = dict(entry)
            parts = item.get("parts")
            if isinstance(parts, list):
                item["parts"] = [
                    part
                    for part in parts
                    if not isinstance(part, dict)
                    or not (
                        "functionCall" in part
                        or "function_call" in part
                        or "functionResponse" in part
                        or "function_response" in part
                    )
                ]
            cleaned_contents.append(item)
        parsed["contents"] = cleaned_contents


def _non_file_tokens(size: estimator.InputSize) -> int:
    return size.fresh + size.cached - size.files


def opaque_tokens_in_items(items: Sequence[Any], field: str, *, provider: str = "") -> int:
    """Exact token count attributed to provider-validated opaque reasoning items in ``items``.

    Restricts recognition to:
    - Top-level Responses ``{"type": "reasoning", "encrypted_content": "<str>"}``
      when ``field == "input"``.
    - Direct assistant message content ``{"type": "redacted_thinking", "data": "<str>"}``
      blocks (with no ``text`` key) when ``field == "messages"`` and
      ``provider == "anthropic"``.

    Arbitrary nested lookalike keys inside tool inputs, tool outputs, user turns,
    malformed blocks, or OpenAI Chat messages are never treated as opaque.
    """
    if not items:
        return 0
    total = 0
    if field == "input":
        for item in items:
            if _is_responses_opaque_reasoning(item):
                total += estimator._count_text_tokens(item["encrypted_content"])
    elif field == "messages" and provider == "anthropic":
        for msg in items:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for blk in content:
                if _is_anthropic_redacted_thinking(blk):
                    total += estimator._count_text_tokens(blk["data"])
    return total


def decompose_request(
    body: bytes,
    model: str,
    *,
    window: int | None = None,
    provider: str = "",
) -> ComponentBreakdown:
    """Decompose a request into disjoint standalone input components + output allowance.

    Deltas run on a fresh parsed copy for diagnostics only. Nothing is stripped
    from live requests or baseline estimation. Pass ``provider="anthropic"`` to
    attribute Anthropic ``redacted_thinking`` blocks to ``opaque``; omitted or
    non-Anthropic providers keep ``messages`` blocks visible.
    """
    parsed = json.loads(body)
    view = guard_view(parsed) if isinstance(parsed, dict) else {}
    output_allowance = int(
        view.get("max_tokens")
        or view.get("max_output_tokens")
        or view.get("max_completion_tokens")
        or _DEFAULT_OUTPUT_TOKENS
    ) * estimator.answer_count(view)

    full = estimator.measure(parsed, model)
    full_nf = _non_file_tokens(full)
    full_files = full.files
    raw_allowance = full.unreadable
    full_cached = full.cached

    _clear_opaque_body_in_place(parsed, provider=provider)
    plain_nf = _non_file_tokens(estimator.measure(parsed, model))

    if isinstance(parsed, dict):
        parsed.pop("tools", None)
    without_tools_nf = _non_file_tokens(estimator.measure(parsed, model))

    if isinstance(parsed, dict):
        _strip_tool_history_in_place(parsed)
    visible_nf = _non_file_tokens(estimator.measure(parsed, model))

    resolved_window = window if window is not None else _reservation_window(model)
    allowance = min(raw_allowance, resolved_window or _LARGEST_WINDOW) if raw_allowance else 0

    return ComponentBreakdown(
        visible_and_structure=visible_nf,
        opaque=full_nf - plain_nf,
        tools=plain_nf - without_tools_nf,
        tool_history=without_tools_nf - visible_nf,
        files=full_files,
        raw_allowance=raw_allowance,
        allowance=allowance,
        estimated_cached=full_cached,
        output_allowance=output_allowance,
    )


def _contains_media_or_file(root: object) -> bool:
    """Return True if ``root`` contains any image, audio, video, or file block."""
    stack: list[object] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("type") in _MEDIA_BLOCK_TYPES:
                return True
            for key in _MEDIA_KEYS:
                if node.get(key):
                    return True
            if node.get("thoughtSignature") or node.get("thought_signature"):
                return True
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
    return False


def _has_stored_history(parsed: dict[str, Any], field: str) -> bool:
    history = parsed.get(field)
    items = history if isinstance(history, list) else []
    return _continues_stored_history(parsed) or bool(_stored_input(parsed, items))


def _extract_plain_turn_text(turn: object, field: str) -> str | None:
    """Return the text of a single canonical plain-text user turn, or None.

    Strictly rejects extra keys (such as ``name``) so hidden content cannot
    bypass the byte bound.
    """
    if not isinstance(turn, dict):
        return None
    if field == "contents":
        if set(turn) != {"role", "parts"} or turn.get("role") != "user":
            return None
        parts = turn.get("parts")
        if (
            not isinstance(parts, list)
            or len(parts) != 1
            or not isinstance(parts[0], dict)
            or set(parts[0]) != {"text"}
        ):
            return None
        text = parts[0].get("text")
        return text if isinstance(text, str) else None
    if set(turn) != {"role", "content"} or turn.get("role") != "user":
        return None
    text = turn.get("content")
    return text if isinstance(text, str) else None


def _is_supported_opaque_route_suffix(suffix_items: Sequence[Any], field: str) -> bool:
    """Validate that suffix items on an opaque-prefix route have known shapes."""
    if not suffix_items or _contains_media_or_file(suffix_items):
        return False
    for item in suffix_items:
        if not isinstance(item, dict):
            return False
        kind = item.get("type")
        if kind == "item_reference":
            return False
        if field == "input":
            if kind == "reasoning":
                continue
            if kind in _RESPONSES_TOOL_TYPES:
                continue
            if kind in (None, "message") and item.get("role") in (
                "user",
                "assistant",
                "developer",
                "system",
            ):
                continue
            return False
        if field == "messages":
            if item.get("role") not in ("user", "assistant", "tool", "function"):
                return False
            content = item.get("content")
            if content is None or isinstance(content, str):
                continue
            if not isinstance(content, list):
                return False
            for blk in content:
                if not isinstance(blk, dict):
                    return False
                btype = blk.get("type")
                if btype not in (
                    "text",
                    "thinking",
                    "redacted_thinking",
                    "tool_use",
                    "server_tool_use",
                    "tool_result",
                ):
                    return False
            continue
        if field == "contents":
            if item.get("role") not in ("user", "model", "function"):
                return False
            parts = item.get("parts")
            if not isinstance(parts, list):
                return False
            for part in parts:
                if not isinstance(part, dict):
                    return False
                if not any(
                    k in part
                    for k in (
                        "text",
                        "functionCall",
                        "function_call",
                        "functionResponse",
                        "function_response",
                    )
                ):
                    return False
            continue
        return False
    return True


def _is_low_density_ascii(text: str) -> bool:
    """True only for plain ASCII prose with no digits or code symbols.

    Requires at least 85% ASCII letters/spaces and permits only basic sentence
    punctuation (``. , ? ! ' -``). Mixed alphanumeric tokens (e.g. ``"a1"*64``),
    code symbols, and non-ASCII text return False so they keep an unclamped
    byte-level upper bound.
    """
    if not text or not text.isascii():
        return False
    prose_chars = 0
    for ch in text:
        if ch.isalpha() or ch == " ":
            prose_chars += 1
        elif ch not in _BASIC_PROSE_PUNCTUATION:
            return False
    return prose_chars * 100 >= len(text) * 85


def _visible_suffix_is_low_density_ascii(
    visible_items: Sequence[Any], field: str, *, provider: str = ""
) -> bool:
    """True when all visible string content in ``visible_items`` is low-density ASCII prose."""
    texts: list[str] = []
    for item in visible_items:
        if not isinstance(item, dict):
            return False
        if item.get("type") == "reasoning":
            # Only skip pure cleared opaque reasoning items with no visible summary/extra text.
            extra_keys = set(item) - {"type", "encrypted_content", "id", "status", "summary"}
            if extra_keys:
                return False
            enc = item.get("encrypted_content")
            if enc is not None and enc != "":
                return False
            summary = item.get("summary")
            if not summary:
                continue
            if not isinstance(summary, list):
                return False
            for part in summary:
                if (
                    isinstance(part, dict)
                    and set(part) <= {"type", "text"}
                    and isinstance(part.get("text"), str)
                ):
                    texts.append(part["text"])
                else:
                    return False
            continue
        if field == "input":
            if item.get("type") in _RESPONSES_TOOL_TYPES:
                return False
            content = item.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        texts.append(blk["text"])
                    else:
                        return False
            else:
                return False
        elif field == "messages":
            if item.get("role") in ("tool", "function") or item.get("tool_calls"):
                return False
            content = item.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        return False
                    if (
                        provider == "anthropic"
                        and item.get("role") == "assistant"
                        and blk.get("type") == "redacted_thinking"
                        and set(blk) <= {"type", "data", "cache_control"}
                        and blk.get("data") == ""
                    ):
                        continue
                    if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                        texts.append(blk["text"])
                    else:
                        return False
            else:
                return False
        else:
            return False
    return bool(texts) and all(_is_low_density_ascii(t) for t in texts)


def _is_named(route: ShadowRouteSpec) -> bool:
    """True when the route says whose request it is. Only the window can be unknown."""
    model = (route.name, route.provider, route.model, route.field)
    names = (*model, route.client, route.profile, route.session)
    return all(isinstance(name, str) and name.strip() for name in names)


def _complete_counts(counts: object) -> bool:
    """True only for the input, its cached part (or ``None``) and the output of one answer."""
    if type(counts) is not tuple or len(counts) != 3:
        return False
    total, cached, output = counts
    if not type(total) is type(output) is int or type(cached) not in (int, type(None)):
        return False
    return 0 <= (cached or 0) <= total and total > 0 and output >= 0


def project_shadow(
    *,
    body: bytes,
    route: ShadowRouteSpec,
    baseline: int,
    projection: Projection | None,
    previous: bytes | None = None,
    previous_route: ShadowRouteSpec | None = None,
    prior_counts: tuple[int, int | None, int] | None = None,
    linked: bool = False,
    cache: str = "unknown",
    prefix_continuity: str = "unknown",
    disabled_routes: AbstractSet[str] = frozenset(),
    max_plain_suffix_chars: int = _MAX_PLAIN_SUFFIX_CHARS,
    max_plain_suffix_bytes: int = _MAX_PLAIN_SUFFIX_UTF8_BYTES,
    max_opaque_route_suffix_bytes: int = _MAX_OPAQUE_ROUTE_SUFFIX_BYTES,
    plain_framing_tokens: int = _PLAIN_FRAMING_TOKENS,
) -> ShadowProjection:
    """Compute the conservative, safety-first route-calibrated shadow projection.

    Safety invariants:
    - Per-route rollback (``route.name in disabled_routes``) restores exact
      ``baseline`` immediately.
    - ``prefix_continuity`` defaults to ``"unknown"`` (fail-safe): anchoring
      activates only when the caller explicitly passes ``"verified"`` AND byte-
      exact prefix verification succeeds.
    - Never guesses a context window; unknown-window routes keep their
      fallback thresholds while still allowing calibrated input estimation.
    - Anchors unchanged prefix opaque items to verified prior provider usage
      ONLY when prefix bytes, route (with its client, profile and session), model,
      complete usage, and warm cache are verified, restricting opaque detection
      strictly to provider-validated reasoning structures (top-level Responses
      reasoning items and direct Anthropic assistant ``redacted_thinking`` blocks
      with string ``data`` and no ``text`` key).
    - Bounds every new visible suffix by its UTF-8 byte length plus framing
      overhead (an upper bound for byte-level BPE tokenizers; SentencePiece
      NFKC expansion of compatibility codepoints such as U+FDFA is a known
      documented caveat). Low-density ASCII prose caps against ``baseline``;
      high-density punctuation, digits, code, and non-ASCII suffixes remain
      unclamped in both branches so dense suffixes do not inherit baseline
      hard-limit misses (which can exceed ``baseline`` by design).
    - Malformed JSON, lone surrogates, or excessive nesting fall back cleanly
      to ``baseline`` without raising; ``try/except`` is narrowed strictly to
      JSON parsing and encoding so programming errors are never masked.
    """
    if route.name in disabled_routes:
        return ShadowProjection(baseline, "rolled_back")
    if previous is None:
        return ShadowProjection(baseline, "cold")
    if previous_route is None or not (_is_named(previous_route) and _is_named(route)):
        return ShadowProjection(baseline, "route_unknown")
    if previous_route != route:
        reason = "model_changed" if previous_route.model != route.model else "route_changed"
        return ShadowProjection(baseline, reason)
    if prefix_continuity != "verified":
        return ShadowProjection(baseline, "prefix_continuity_unknown")
    if linked is not True or not prior_counts or not _complete_counts(prior_counts):
        return ShadowProjection(baseline, "unmatched_usage")
    if cache != "warm" or not prior_counts[1]:
        return ShadowProjection(baseline, "cache_uncertain")

    try:
        reference = json.loads(previous)
        parsed = json.loads(body)
    except RecursionError:
        return ShadowProjection(baseline, "invalid_payload")
    except (ValueError, TypeError):
        return ShadowProjection(baseline, "invalid_json")

    if not isinstance(reference, dict) or not isinstance(parsed, dict):
        return ShadowProjection(baseline, "invalid_json")
    if reference.get("model") != route.model or parsed.get("model") != route.model:
        return ShadowProjection(baseline, "model_changed")
    if _has_stored_history(reference, route.field) or _has_stored_history(parsed, route.field):
        return ShadowProjection(baseline, "stored_history")

    field = route.field
    old, new = reference.get(field), parsed.get(field)
    if not isinstance(old, list) or not isinstance(new, list) or not old or len(new) <= len(old):
        return ShadowProjection(baseline, "history_shape")

    # Byte-exact prefix verification preserves tool order, key order, system
    # prompts, and unchanged prefix opaque payloads.
    prefix_body = {**parsed, field: new[: len(old)]}
    try:
        encoded_prefix = canonical_encode(prefix_body)
        encoded_body = canonical_encode(parsed)
    except (ValueError, TypeError, RecursionError):
        return ShadowProjection(baseline, "invalid_payload")
    if encoded_prefix != previous or encoded_body != body:
        return ShadowProjection(baseline, "prefix_changed")

    prior_total = prior_counts[0]
    suffix_items = new[len(old) :]
    prefix_opaque = opaque_tokens_in_items(old, field, provider=route.provider)
    new_opaque = opaque_tokens_in_items(suffix_items, field, provider=route.provider)

    # Branch A: plain continuation without unchanged prefix opaque items.
    if prefix_opaque == 0:
        if new_opaque > 0 or len(suffix_items) != 1 or _contains_media_or_file(suffix_items):
            return ShadowProjection(baseline, "unsupported_suffix", new_opaque_tokens=new_opaque)
        text = _extract_plain_turn_text(suffix_items[0], field)
        growth = len(body) - len(previous)
        try:
            text_bytes = len(text.encode("utf-8")) if isinstance(text, str) else 0
        except UnicodeEncodeError:
            return ShadowProjection(baseline, "invalid_payload")
        if not (
            isinstance(text, str)
            and text.isprintable()
            and 0 < len(text) <= max_plain_suffix_chars
            and 0 < text_bytes <= max_plain_suffix_bytes
            and 0 < growth <= max_plain_suffix_bytes + 128
        ):
            return ShadowProjection(baseline, "unsupported_suffix")
        if not projection or projection.counted_tokens != prior_total:
            return ShadowProjection(baseline, "anchor_mismatch")
        suffix_est = projection.input_tokens - prior_total
        if (
            not 0 < suffix_est <= growth
            or projection.unreadable_tokens
            or projection.new_file_tokens
        ):
            return ShadowProjection(baseline, "unbounded_suffix", suffix_est_tokens=suffix_est)

        suffix_upper = max(suffix_est, text_bytes + plain_framing_tokens)
        anchored_total = prior_total + suffix_upper
        if _is_low_density_ascii(text):
            candidate = min(baseline, anchored_total)
            capped = anchored_total > baseline
        else:
            candidate = anchored_total
            capped = False
        return ShadowProjection(
            projected_input_tokens=candidate,
            reason="paired",
            anchored=True,
            prefix_opaque_tokens=0,
            new_opaque_tokens=0,
            suffix_est_tokens=suffix_est,
            suffix_upper_tokens=suffix_upper,
            capped_by_baseline=capped,
        )

    # Branch B: verified continuation with unchanged prefix opaque items.
    if not _is_supported_opaque_route_suffix(suffix_items, field):
        return ShadowProjection(
            baseline,
            "unsupported_suffix",
            prefix_opaque_tokens=prefix_opaque,
            new_opaque_tokens=new_opaque,
        )
    if not projection or projection.counted_tokens != prior_total:
        return ShadowProjection(
            baseline,
            "anchor_mismatch",
            prefix_opaque_tokens=prefix_opaque,
            new_opaque_tokens=new_opaque,
        )
    if projection.unreadable_tokens or projection.new_file_tokens:
        return ShadowProjection(
            baseline,
            "unbounded_suffix",
            prefix_opaque_tokens=prefix_opaque,
            new_opaque_tokens=new_opaque,
        )

    suffix_est = projection.input_tokens - prior_total
    if suffix_est < 0:
        return ShadowProjection(
            baseline,
            "unbounded_suffix",
            prefix_opaque_tokens=prefix_opaque,
            new_opaque_tokens=new_opaque,
        )

    try:
        visible_suffix_copy = copy.deepcopy(list(suffix_items))
    except RecursionError:
        return ShadowProjection(baseline, "invalid_payload")
    _clear_opaque_items_in_place(visible_suffix_copy, field, provider=route.provider)
    try:
        visible_suffix_bytes = len(canonical_encode(visible_suffix_copy))
    except (ValueError, TypeError, RecursionError):
        return ShadowProjection(baseline, "invalid_payload")
    if visible_suffix_bytes > max_opaque_route_suffix_bytes:
        return ShadowProjection(
            baseline,
            "suffix_over_bound",
            prefix_opaque_tokens=prefix_opaque,
            new_opaque_tokens=new_opaque,
            suffix_est_tokens=suffix_est,
            suffix_upper_tokens=visible_suffix_bytes + new_opaque,
        )

    suffix_est_non_opaque = max(0, suffix_est - new_opaque)
    visible_suffix_upper = max(suffix_est_non_opaque, visible_suffix_bytes)
    suffix_upper = visible_suffix_upper + new_opaque
    anchored_total = prior_total + suffix_upper
    if _visible_suffix_is_low_density_ascii(visible_suffix_copy, field, provider=route.provider):
        candidate = min(baseline, anchored_total)
        capped = anchored_total > baseline
    else:
        candidate = anchored_total
        capped = False
    reason = "paired_with_new_opaque" if new_opaque > 0 else "paired"
    return ShadowProjection(
        projected_input_tokens=candidate,
        reason=reason,
        anchored=True,
        prefix_opaque_tokens=prefix_opaque,
        new_opaque_tokens=new_opaque,
        suffix_est_tokens=suffix_est,
        suffix_upper_tokens=suffix_upper,
        capped_by_baseline=capped,
    )
