# SPDX-License-Identifier: Apache-2.0
"""Token + cost projection for spend guard preflight.

Single source of truth for pricing is :mod:`tokenpak.models` — we never
duplicate the rate map (``feedback_always_dynamic``).

Text retains a cheap character heuristic. Media uses bounded header decoding
and provider sizing rules; provider usage can supply a higher input floor.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from tokenpak.core import shared_json

from .contracts import RiskEstimate, _cost, _micros, _usd

if TYPE_CHECKING:
    from .usage_anchor import Projection

__all__ = ["RiskEstimate", "estimate"]

# Whether the request creates an Anthropic batch. Its path says so, and not its body.
_CREATES_BATCH: ContextVar[bool] = ContextVar("tokenpak_guard_creates_batch", default=False)

# Raise this with each change of a number that :func:`measure`, :func:`estimate` or
# ``usage_anchor.project`` gives, so that stored estimates of two rules are never mixed.
ESTIMATOR_VERSION = 1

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
    and images whose size the request does not show. ``encrypted`` is the share of
    ``cached + fresh`` that stands for encrypted reasoning.
    """

    cached: int = 0
    fresh: int = 0
    files: int = 0
    unreadable: int = 0
    encrypted: int = 0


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


def encrypted_reasoning(body_json: dict[str, Any], model: str) -> int:
    """Estimated tokens of the encrypted reasoning in an OpenAI Responses request.

    Only the reasoning items of the input itself count. The same shape inside the
    result of a tool is text for the model.
    """
    from .media import is_openai_model

    items = body_json.get("input")
    if "messages" in body_json or not isinstance(items, list) or not is_openai_model(model):
        return 0
    return sum(
        _count_text_tokens(item["encrypted_content"])
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "reasoning"
        and isinstance(item.get("encrypted_content"), str)
    )


def measure(body_json: dict[str, Any], model: str) -> InputSize:
    """Estimate the input of a request, excluding transport and output controls."""
    from ._gemini import guard_view

    size = InputSize()
    body_json = guard_view(body_json)
    if "messages" in body_json:
        _walk_messages_body(body_json, model, size)
        return size
    size.cached = _content_tokens(body_json.get("instructions"), model, size, anthropic=False)
    if body_json.get("tools"):
        size.cached += _count_text_tokens(
            json.dumps(body_json["tools"], ensure_ascii=False, default=str)
        )
    field = "input" if "input" in body_json else "prompt"
    size.fresh = _content_tokens(body_json.get(field), model, size, anthropic=False)
    size.encrypted = encrypted_reasoning(body_json, model)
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

    body_json: dict[str, Any] = {}
    try:
        body_json = shared_json.read(body, "replace")
        body_json = guard_view(body_json) if isinstance(body_json, dict) else {}
    except Exception:
        body_json = {}

    if body_json:
        size = measure(body_json, model)
    else:
        # Unknown shape — fall back to whole-body fresh.
        text = (
            body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else ""
        )
        size = InputSize(fresh=_count_text_tokens(text))

    whole = _priced(
        body_json,
        model,
        size,
        fallback_session_tokens=fallback_session_tokens,
        projection=projection,
    )
    requests = body_json.get("requests")
    if _CREATES_BATCH.get() and isinstance(requests, list) and requests:
        return _batch(requests, whole)
    return whole


def _batch(requests: list[Any], whole: RiskEstimate) -> RiskEstimate:
    """The sum of all requests in an Anthropic batch, each at the rates of its own model.

    No request counts on a cache hit: they run at the same time, and no answer will
    correct the estimate.
    """
    from ._context_window import get_model_max_context, keeps_fixed_limits

    total = replace(whole, current_context_tokens=0, request_tokens=0, projected_input_tokens=0)
    total.projected_output_tokens = total.unreadable_input_tokens = 0
    total.encrypted_reasoning_tokens = 0
    total.cache_hit_ratio = 0.0
    allowance_cost = input_cost = output_cost = Decimal()
    windows: dict[str, int | None] = {}
    largest: dict[tuple[str, bool, bool], tuple[int, RiskEstimate]] = {}
    for request in requests:
        params = request.get("params") if isinstance(request, dict) else None
        params = params if isinstance(params, dict) else {}
        named = params.get("model")
        model = named.strip() if isinstance(named, str) else ""
        size = measure(params, model)
        size.fresh, size.cached = size.fresh + size.cached, 0
        one = _priced(params, model, size)
        total.request_tokens += one.request_tokens
        total.projected_input_tokens += one.projected_input_tokens
        total.projected_output_tokens += one.projected_output_tokens
        total.unreadable_input_tokens += one.unreadable_input_tokens
        total.encrypted_reasoning_tokens += one.encrypted_reasoning_tokens
        allowance_cost += _cost((one.unreadable_input_tokens, one.rates["input"]))
        input_cost += _cost((one.projected_input_tokens, one.rates["input"]))
        output_cost += _cost((one.projected_output_tokens, one.rates["output"]))
        if model not in windows:
            windows[model] = get_model_max_context(model)
        uncertain = one.unreadable_input_tokens + one.encrypted_reasoning_tokens
        # A window limits the input. A fixed limit counts the output too.
        fixed = (True,) if windows[model] is None else (False,)
        if keeps_fixed_limits(model):
            fixed = (False, True)
        for with_output in fixed:
            tokens = one.projected_input_tokens
            if with_output:
                tokens += one.projected_output_tokens
            for readable in (False, True):
                if readable:
                    tokens -= uncertain
                key = model, with_output, readable
                if tokens > largest.get(key, (-1, one))[0]:
                    largest[key] = (tokens, one)
    # The average rates, for each million tokens.
    if total.unreadable_input_tokens:
        input_rate = allowance_cost * 1_000_000 / total.unreadable_input_tokens
    else:
        input_rate = input_cost * 1_000_000 / max(1, total.projected_input_tokens)
    total.rates = {
        "input": float(input_rate),
        "output": float(output_cost * 1_000_000 / max(1, total.projected_output_tokens)),
        "cached": whole.rates["cached"],
    }
    # The whole batch is one amount, rounded once.
    cost = input_cost + output_cost
    total.projected_cost_usd = _usd(_micros(cost))
    total._readable_cost_usd = _usd(_micros(cost - allowance_cost))
    total._largest = tuple({id(one): one for _, one in largest.values()}.values())
    total._whole = whole
    return total


def _priced(
    body_json: dict[str, Any],
    model: str,
    size: InputSize,
    *,
    fallback_session_tokens: int = 0,
    projection: Projection | None = None,
) -> RiskEstimate:
    """The estimate of one request with this input."""
    readable = size.cached + size.fresh
    without_encrypted = readable - size.encrypted
    most_cached = size.cached
    unreadable = size.unreadable
    if projection is not None:
        unreadable = projection.unreadable_tokens
        if projection.new_file_tokens is not None:
            readable += projection.new_file_tokens - size.files
            without_encrypted += projection.new_file_tokens - size.files
        if projection.counted_tokens is not None:
            # The rest is new to the provider, also when a file in front of it
            # has an estimate far above its count.
            most_cached = min(most_cached, projection.counted_tokens)
        readable = max(readable, projection.input_tokens)
        # The provider's count of earlier input has its reasoning at the real size.
        without_encrypted = max(
            without_encrypted, projection.input_tokens - projection.encrypted_tokens
        )
    if unreadable:
        from ._context_window import _reservation_window

        # The provider refuses input beyond the window, so it cannot cost more.
        unreadable = min(unreadable, _reservation_window(model) or _LARGEST_WINDOW)
    projected_input = max(readable + unreadable, fallback_session_tokens)
    encrypted = projected_input - max(without_encrypted + unreadable, fallback_session_tokens)
    cached = min(most_cached, projected_input)
    fresh = projected_input - cached
    hit_ratio = cached / projected_input if projected_input else 0.0
    projected_output = int(
        body_json.get("max_tokens")
        or body_json.get("max_output_tokens")
        or body_json.get("max_completion_tokens")
        or _DEFAULT_OUTPUT_TOKENS
    )
    projected_output = max(0, projected_output) * answer_count(body_json)

    # Pricing — always dynamic (per ``feedback_always_dynamic``). Some
    # models cost more per token above a prompt size.
    try:
        from tokenpak.models import get_rates

        rates = get_rates(model, input_tokens=projected_input)
    except Exception:
        # Most-expensive frontier-class default if the registry is wedged.
        # Better to over-estimate and warn than silently under-block.
        rates = {"input": 15.0, "output": 75.0, "cached": 1.50}

    # Cost components: cached input gets the ``cached`` rate (~10% of input),
    # fresh input gets full input rate, output gets output rate.
    in_per_mtok = float(rates.get("input", 3.0))
    out_per_mtok = float(rates.get("output", 15.0))
    cached_per_mtok = float(rates.get("cached", in_per_mtok * 0.1))

    cost = _cost((cached, cached_per_mtok), (fresh, in_per_mtok), (projected_output, out_per_mtok))

    return RiskEstimate(
        model=model,
        current_context_tokens=cached,
        request_tokens=fresh,
        projected_input_tokens=projected_input,
        projected_output_tokens=projected_output,
        projected_cost_usd=_usd(_micros(cost)),
        cache_hit_ratio=round(hit_ratio, 4),
        rates={
            "input": in_per_mtok,
            "output": out_per_mtok,
            "cached": cached_per_mtok,
        },
        unreadable_input_tokens=unreadable,
        _readable_cost_usd=_usd(_micros(cost - _cost((unreadable, in_per_mtok)))),
        encrypted_reasoning_tokens=encrypted,
    )
