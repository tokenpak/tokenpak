# SPDX-License-Identifier: Apache-2.0
"""Guard answers that are no refusal, in the format of the provider.

A cancelled request and an estimate are complete answers. Clients read only what
their provider sends: with another format, Claude Code sent the request again and
merged each later message into it. As a normal answer, the conversation goes on.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from ._gemini import answer as gemini_answer
from ._gemini import streams

__all__: list[str] = []

_JSON = "application/json"
_SSE = "text/event-stream"


def render(request: bytes, target_url: str, notice: bytes) -> tuple[int, str, bytes]:
    """Status, content type and body for the text of a guard notice.

    A request of an unknown format gets the notice as an error, because clients
    show the message of an error.
    """
    from tokenpak.proxy.router import normal_path, request_model

    details = json.loads(notice)["spend_guard"]
    text = details["message"]
    try:
        parsed = json.loads(request)
        path = normal_path(urlsplit(target_url).path)
        kind = next(kind for kind in _FORMATS if path.endswith(kind))
        model = request_model(target_url, str(parsed.get("model") or "")) or "unknown"
        stream, events_wanted = streams(target_url)
        stream = stream or parsed.get("stream") is True
    except (ValueError, AttributeError, StopIteration):
        error = {"type": details["type"], "message": text, "retryable": False}
        return 402, _JSON, json.dumps({"error": error, "spend_guard": details}).encode()
    answer, events = _FORMATS[kind](text, model, uuid.uuid4().hex, parsed)
    if path.endswith(":streamGenerateContent") and not events_wanted:
        return 200, _JSON, json.dumps([{**answer, "spend_guard": details}]).encode()
    if not stream:
        return 200, _JSON, json.dumps({**answer, "spend_guard": details}).encode()
    return 200, _SSE, b"".join(events)


def _event(data: dict[str, Any], name: str = "") -> bytes:
    head = f"event: {name}\n" if name else ""
    return f"{head}data: {json.dumps(data)}\n\n".encode()


def _messages(text: str, model: str, key: str, _: dict[str, Any]) -> tuple[dict, list[bytes]]:
    usage = dict.fromkeys(
        (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        ),
        0,
    )
    answer = {
        "id": f"msg_tokenpak_{key}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": usage,
    }
    stop = {"stop_reason": "end_turn", "stop_sequence": None}
    events = [
        {"type": "message_start", "message": {**answer, "content": [], "stop_reason": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 0}},
        {"type": "message_stop"},
    ]
    return answer, [_event(event, event["type"]) for event in events]


def _chat(text: str, model: str, key: str, request: dict[str, Any]) -> tuple[dict, list[bytes]]:
    head = {"id": f"chatcmpl-tokenpak-{key}", "created": int(time.time()), "model": model}
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    message = {"role": "assistant", "content": text}
    answer = {
        **head,
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage,
    }
    chunk = {**head, "object": "chat.completion.chunk"}
    events = [
        {**chunk, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    options = request.get("stream_options")
    if isinstance(options, dict) and options.get("include_usage"):
        events.append({**chunk, "choices": [], "usage": usage})
    return answer, [*(_event(event) for event in events), b"data: [DONE]\n\n"]


def _responses(
    text: str, model: str, key: str, request: dict[str, Any]
) -> tuple[dict, list[bytes]]:
    part = {"type": "output_text", "text": text, "annotations": []}
    item = {
        "id": f"msg_tokenpak_{key}",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [part],
    }
    answer = {
        "id": f"resp_tokenpak_{key}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": [item],
        "parallel_tool_calls": request.get("parallel_tool_calls") is not False,
        "tool_choice": request.get("tool_choice") or "auto",
        "tools": request.get("tools") or [],
        "usage": {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        },
    }
    started = {**answer, "status": "in_progress", "output": [], "usage": None}
    place = {"item_id": item["id"], "output_index": 0, "content_index": 0}
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"response": started}),
        (
            "response.output_item.added",
            {"output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
        ),
        ("response.content_part.added", {**place, "part": {**part, "text": ""}}),
        ("response.output_text.delta", {**place, "delta": text}),
        ("response.output_text.done", {**place, "text": text}),
        ("response.content_part.done", {**place, "part": part}),
        ("response.output_item.done", {"output_index": 0, "item": item}),
        ("response.completed", {"response": answer}),
    ]
    return answer, [
        _event({"type": name, "sequence_number": number, **data}, name)
        for number, (name, data) in enumerate(events)
    ]


def _gemini(text: str, model: str, key: str, _: dict[str, Any]) -> tuple[dict, list[bytes]]:
    answer = gemini_answer(text, model, key)
    return answer, [_event(answer)]


_FORMATS = {
    "/messages": _messages,
    "/chat/completions": _chat,
    "/responses": _responses,
    ":generateContent": _gemini,
    ":streamGenerateContent": _gemini,
}
