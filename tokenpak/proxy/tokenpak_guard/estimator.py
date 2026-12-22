# SPDX-License-Identifier: Apache-2.0
"""Token + cost projection for spend guard preflight.

Single source of truth for pricing is :mod:`tokenpak.models` — we never
duplicate the rate map (``feedback_always_dynamic``).

Text retains a cheap character heuristic. Media uses bounded header decoding
and provider sizing rules; provider usage can supply a higher input floor.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tokenpak.core import shared_json

from .contracts import RiskEstimate

if TYPE_CHECKING:
    from .usage_anchor import Projection

__all__ = ["RiskEstimate", "estimate"]

# char-per-token heuristic. Anthropic tokens are ~3.6 chars on average
# for English; using 4 keeps us conservative-on-the-low-side.
_CHARS_PER_TOKEN = 4

# Default max_tokens when caller didn't set one. Anthropic API requires
# max_tokens to be set, so this is mostly a safety net for malformed
# requests (output cost is bounded by what the model is allowed to produce).
_DEFAULT_OUTPUT_TOKENS = 4096

# Limit of an allowance when the context window of the model is unknown.
_LARGEST_WINDOW = 1_000_000

# Parts of an OpenAI Chat message, next to its content, that the model reads.
_CHAT_MESSAGE_PARTS = ("tool_calls", "function_call", "reasoning_content", "reasoning", "refusal")


@dataclass
class InputSize:
    """Estimated input of one request.

    ``files`` is the share of ``cached + fresh`` that stands for images, audio
    and documents. ``unreadable`` comes on top of both: an allowance for files
    and images whose size the request does not show.
    """

    cached: int = 0
    fresh: int = 0
    files: int = 0
    unreadable: int = 0


# Fields of a content block that are no text for the model. The signatures of Gemini
# have a block of their own.
_NO_INPUT = ("cache_control", "signature", "thoughtSignature", "thought_signature", "type")


def _count_text_tokens(text: str) -> int:
    """Cheap character-based token count.

    Returns 0 for empty/None inputs. Used both for the new request body and
    for prior cached context size estimation.
    """
    if not text:
        return 0
    return max(1, len(text) // _CHARS_PER_TOKEN)


def _content_tokens(value: Any, model: str, size: InputSize, *, anthropic: bool) -> int:
    """Tokens of one content value. Adds its files and allowances to ``size``."""
    from ._gemini import FILE, file_size
    from .media import audio_size, document_size, image_size

    total = 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            total += _count_text_tokens(item)
        elif isinstance(item, list):
            stack.extend(item)
        elif not isinstance(item, dict):
            total += _count_text_tokens(str(item)) if item is not None else 0
        else:
            kind = item.get("type")
            if kind in ("tool_use", "server_tool_use", "function_call", "custom_tool_call"):
                # Tool arguments are JSON text even when they describe media.
                total += _count_text_tokens(json.dumps(item, ensure_ascii=False, default=str))
            elif kind in ("image", "input_image", "image_url", "input_audio"):
                if kind == "input_audio":
                    known, unreadable = audio_size(item)
                else:
                    known, unreadable = image_size(item, model, anthropic=anthropic)
                total += known
                size.files += known
                size.unreadable += unreadable
            elif kind in ("document", "input_file", "file"):
                source = item.get("source") or {}
                if isinstance(source, dict) and source.get("type") == "text":
                    total += _count_text_tokens(source.get("data") or "")
                elif isinstance(source, dict) and source.get("type") == "content":
                    stack.append(source.get("content"))
                else:
                    known, unreadable = document_size(item, model, anthropic=anthropic)
                    total += known
                    size.files += known
                    size.unreadable += unreadable
            elif kind == FILE:
                known, unreadable = file_size(item, model)
                total += known
                size.files += known
                size.unreadable += unreadable
            elif kind in ("text", "input_text", "output_text", "summary_text"):
                total += _count_text_tokens(item.get("text") or "")
            elif kind == "thinking":
                total += _count_text_tokens(item.get("thinking") or item.get("text") or "")
            elif kind == "redacted_thinking":
                total += _count_text_tokens(item.get("data") or item.get("text") or "")
            else:
                for key, child in item.items():
                    if key not in _NO_INPUT:
                        total += _count_text_tokens(str(key))
                        stack.append(child)
    return total


def _walk_messages_body(body_json: dict[str, Any], model: str, size: InputSize) -> None:
    """Walk an Anthropic ``/v1/messages`` or OpenAI ``/chat/completions`` body.

    - cached: tokens in messages that look cached (any block with
      ``cache_control`` set, or the first system block)
    - fresh: tokens in messages that don't carry a cache marker — these are
      "new" content to be tokenized fresh.
    """
    from .media import is_openai_model

    model = model or str(body_json.get("model") or "")
    anthropic = not is_openai_model(model)
    cached = 0
    fresh = 0

    # System block(s)
    sys_block = body_json.get("system")
    if isinstance(sys_block, str):
        # String system prompt — Anthropic auto-caches large ones, so we
        # treat it as cached.
        cached += _count_text_tokens(sys_block)
    elif isinstance(sys_block, list):
        for blk in sys_block:
            if not isinstance(blk, dict):
                continue
            txt = blk.get("text", "") or ""
            if blk.get("cache_control"):
                cached += _count_text_tokens(txt)
            else:
                # Without explicit cache_control, system blocks tend to be
                # cached implicitly by Anthropic for repeat content.
                cached += _count_text_tokens(txt)

    # Messages
    for msg in body_json.get("messages", []) or []:
        if not isinstance(msg, dict):
            continue
        for part in _CHAT_MESSAGE_PARTS:
            value = msg.get(part)
            if value:
                fresh += _count_text_tokens(
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, default=str)
                )
        content = msg.get("content")
        if isinstance(content, str):
            fresh += _count_text_tokens(content)
            continue
        if not isinstance(content, list):
            continue
        for blk in content:
            if not isinstance(blk, dict):
                continue
            n = _content_tokens(blk, model, size, anthropic=anthropic)
            if blk.get("cache_control"):
                cached += n
            else:
                fresh += n

    # Tools schema (large in long agent loops)
    tools = body_json.get("tools") or []
    if isinstance(tools, list) and tools:
        # Tools are stable across a session — almost always cached.
        cached += _count_text_tokens(json.dumps(tools, ensure_ascii=False, default=str))

    size.cached += cached
    size.fresh += fresh


def is_embedding_endpoint(target_url: str) -> bool:
    """Return True when *target_url* names an embedding endpoint (zero generated output)."""
    if not target_url:
        return False
    path = target_url.partition("?")[0].lower().rstrip("/")
    return path.endswith("/embeddings") or ":embedcontent" in path or ":batchembedcontents" in path


def is_non_conversational_endpoint(target_url: str) -> bool:
    """Return True when *target_url* is a programmatic endpoint without chat turns.

    Non-conversational endpoints (embeddings, batches, legacy completions, images,
    audio) never parse input payloads as human ``Yes``/``No``/``[TPK:]`` replies
    and never create or consume interactive pending holds.
    """
    if not target_url:
        return False
    path = target_url.partition("?")[0].lower().rstrip("/")
    return (
        is_embedding_endpoint(path)
        or path.endswith("/messages/batches")
        or path.endswith("/batches")
        or (path.endswith("/completions") and not path.endswith("/chat/completions"))
        or path.endswith("/images/generations")
        or path.endswith("/audio/speech")
        or ":batchgeneratecontent" in path
        or ":predictlongrunning" in path
    )


def _positive_int_output(obj: dict[str, Any]) -> int:
    """Return a positive integer output limit from *obj*, falling back conservatively."""
    for key in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        val = obj.get(key)
        if type(val) is int and val > 0:
            return val
    return _DEFAULT_OUTPUT_TOKENS


def _has_top_level_content(body_json: dict[str, Any]) -> bool:
    """Return True when *body_json* carries normal single-request content fields."""
    return any(
        k in body_json
        for k in ("messages", "contents", "content", "input", "prompt", "instructions")
    )


def _extract_batch_items(raw_body: dict[str, Any]) -> list[Any] | None:
    """Return the batch item list from Anthropic or Google batch payloads, or None."""
    if not isinstance(raw_body, dict):
        return None
    top_reqs = raw_body.get("requests")
    if isinstance(top_reqs, list) and top_reqs:
        return top_reqs
    # Gemini :batchGenerateContent inline batch:
    # {"batch": {"input_config" | "inputConfig": {"requests": {"requests": [{"request": {...}}]}}}}
    batch_obj = raw_body.get("batch")
    if isinstance(batch_obj, dict):
        input_cfg = batch_obj.get("input_config")
        if not isinstance(input_cfg, dict):
            input_cfg = batch_obj.get("inputConfig")
        if isinstance(input_cfg, dict):
            reqs_wrap = input_cfg.get("requests")
            if isinstance(reqs_wrap, dict):
                nested = reqs_wrap.get("requests")
                if isinstance(nested, list) and nested:
                    return nested
            elif isinstance(reqs_wrap, list) and reqs_wrap:
                return reqs_wrap
    return None


def _batch_item_payload(item: Any) -> dict[str, Any] | None:
    """Extract the inner request dict from an Anthropic or Google batch item."""
    if not isinstance(item, dict):
        return None
    params = item.get("params")
    if isinstance(params, dict):
        return params
    req = item.get("request")
    if isinstance(req, dict):
        return req
    if "content" in item or "contents" in item:
        return item
    return None


def measure(body_json: dict[str, Any], model: str, *, _in_batch: bool = False) -> InputSize:
    """Estimate the input of a request, excluding transport and output controls."""
    from ._gemini import guard_view

    size = InputSize()
    body_json = guard_view(body_json)
    if "messages" in body_json:
        _walk_messages_body(body_json, model, size)
    else:
        size.cached = _content_tokens(body_json.get("instructions"), model, size, anthropic=False)
        if body_json.get("tools"):
            size.cached += _count_text_tokens(
                json.dumps(body_json["tools"], ensure_ascii=False, default=str)
            )
        field = "input" if "input" in body_json else "prompt"
        size.fresh = _content_tokens(body_json.get(field), model, size, anthropic=False)

    if not _in_batch:
        batch_list = _extract_batch_items(body_json)
        if batch_list:
            for item in batch_list:
                item_payload = _batch_item_payload(item)
                if item_payload is not None:
                    item_model = str(item_payload.get("model") or model or "")
                    sub = measure(item_payload, item_model, _in_batch=True)
                    size.cached += sub.cached
                    size.fresh += sub.fresh
                    size.unreadable += sub.unreadable
                    size.files += sub.files
                else:
                    size.fresh += _count_text_tokens(
                        json.dumps(item, ensure_ascii=False, default=str)
                    )
    return size


def answer_count(body_json: dict[str, Any]) -> int:
    """How many answers the request asks for. Each one has its own output limit."""
    answers = body_json.get("n")
    return answers if type(answers) is int and answers > 1 else 1


def structural_tokens(body_json: dict[str, Any], model: str) -> tuple[int, int, int]:
    """Return total/cached/fresh input. Allowances count as fresh input."""
    size = measure(body_json, model)
    fresh = size.fresh + size.unreadable
    return size.cached + fresh, size.cached, fresh


def estimate(
    body: bytes,
    model: str,
    *,
    fallback_session_tokens: int = 0,
    projection: Projection | None = None,
    target_url: str = "",
) -> RiskEstimate:
    """Project tokens + cost for a single provider-bound request.

    Parameters
    ----------
    body : bytes
        Raw request body. Decoded best-effort as UTF-8 JSON.
    model : str
        Resolved model id (e.g. ``claude-opus-4-7``).
    fallback_session_tokens : int
        Provider total input plus the structural appended suffix, bound by
        the caller to this session and model. Applies even to valid JSON.
    projection : Projection | None
        The same from :func:`.usage_anchor.project`. It also says which files
        are new. The provider's count replaces the estimate of all others.
    """
    # Parse body
    from ._gemini import guard_view

    raw_body_json: dict[str, Any] = {}
    body_json: dict[str, Any] = {}
    try:
        parsed_raw = shared_json.read(body, "replace")
        if isinstance(parsed_raw, dict):
            raw_body_json = parsed_raw
            body_json = guard_view(parsed_raw)
    except Exception:
        raw_body_json = {}
        body_json = {}

    if body_json:
        size = measure(body_json, model)
    else:
        # Unknown shape — fall back to whole-body fresh.
        text = (
            body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else ""
        )
        size = InputSize(fresh=_count_text_tokens(text))

    is_emb = is_embedding_endpoint(target_url)
    readable = size.cached + size.fresh
    most_cached = size.cached
    unreadable = size.unreadable
    if projection is not None:
        unreadable = projection.unreadable_tokens
        if projection.new_file_tokens is not None:
            readable += projection.new_file_tokens - size.files
        if projection.counted_tokens is not None:
            # The rest is new to the provider, also when a file in front of it
            # has an estimate far above its count.
            most_cached = min(most_cached, projection.counted_tokens)
        readable = max(readable, projection.input_tokens)
    batch_items = _extract_batch_items(raw_body_json)
    is_pure_batch = bool(batch_items) and not _has_top_level_content(raw_body_json)
    from ._context_window import get_model_max_context

    if unreadable:
        # The provider refuses input beyond the window, so it cannot cost more.
        batch_mult = max(1, len(batch_items)) if is_pure_batch and batch_items else 1
        unreadable = min(unreadable, (get_model_max_context(model) or _LARGEST_WINDOW) * batch_mult)
    projected_input = max(readable + unreadable, fallback_session_tokens)
    cached = min(most_cached, projected_input)
    fresh = projected_input - cached
    hit_ratio = cached / projected_input if projected_input else 0.0
    if is_emb:
        projected_output = 0
    elif is_pure_batch and batch_items:
        projected_output = 0
        for item in batch_items:
            params = _batch_item_payload(item)
            if params is not None:
                projected_output += _positive_int_output(params) * answer_count(params)
            else:
                projected_output += _DEFAULT_OUTPUT_TOKENS
    else:
        projected_output = _positive_int_output(body_json) * answer_count(body_json)

    # Pricing — always dynamic (per ``feedback_always_dynamic``). Some
    # models cost more per token above a prompt size.
    def _rates_for(target_model: str, target_input: int) -> tuple[float, float, float]:
        try:
            from tokenpak.models import get_rates

            r = get_rates(target_model, input_tokens=target_input)
        except Exception:
            # Most-expensive frontier-class default if the registry is wedged.
            # Better to over-estimate and warn than silently under-block.
            r = {"input": 15.0, "output": 75.0, "cached": 1.50}
        in_r = max(0.0, float(r.get("input", 3.0)))
        out_r = max(0.0, float(r.get("output", 15.0)))
        cached_r = max(0.0, float(r.get("cached", in_r * 0.1)))
        return in_r, out_r, cached_r

    in_per_mtok, out_per_mtok, cached_per_mtok = _rates_for(model, projected_input)

    per_item_context: list[tuple[str, int, int]] = []
    if is_pure_batch and batch_items:
        cost = 0.0
        for item in batch_items:
            params = _batch_item_payload(item)
            if params is not None:
                item_model = str(params.get("model") or model or "")
                sub = measure(params, item_model, _in_batch=True)
                item_unreadable = (
                    min(sub.unreadable, get_model_max_context(item_model) or _LARGEST_WINDOW)
                    if sub.unreadable
                    else 0
                )
                sub_in = sub.cached + sub.fresh + item_unreadable
                per_item_context.append((item_model, sub_in, item_unreadable))
                sub_out = 0 if is_emb else (_positive_int_output(params) * answer_count(params))
                i_in, i_out, i_cached = _rates_for(item_model, sub_in)
                item_cost = (
                    sub.cached * i_cached / 1_000_000
                    + (sub.fresh + item_unreadable) * i_in / 1_000_000
                    + sub_out * i_out / 1_000_000
                )
                cost += max(0.0, item_cost)
            else:
                item_tokens = _count_text_tokens(json.dumps(item, ensure_ascii=False, default=str))
                per_item_context.append((model, item_tokens, 0))
                item_out = 0 if is_emb else _DEFAULT_OUTPUT_TOKENS
                item_cost = (
                    item_tokens * in_per_mtok / 1_000_000 + item_out * out_per_mtok / 1_000_000
                )
                cost += max(0.0, item_cost)
    else:
        # Cost components: cached input gets the ``cached`` rate (~10% of input),
        # fresh input gets full input rate, output gets output rate.
        cost = max(
            0.0,
            cached * cached_per_mtok / 1_000_000
            + fresh * in_per_mtok / 1_000_000
            + projected_output * out_per_mtok / 1_000_000,
        )

    return RiskEstimate(
        model=model,
        current_context_tokens=cached,
        request_tokens=fresh,
        projected_input_tokens=projected_input,
        projected_output_tokens=projected_output,
        projected_cost_usd=round(cost, 6),
        cache_hit_ratio=round(hit_ratio, 4),
        rates={
            "input": in_per_mtok,
            "output": out_per_mtok,
            "cached": cached_per_mtok,
        },
        unreadable_input_tokens=unreadable,
        batch_items=tuple(per_item_context),
    )
