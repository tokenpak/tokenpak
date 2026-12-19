# SPDX-License-Identifier: Apache-2.0
"""A Gemini ``generateContent`` request in the form that Spend Guard reads.

Token counts (retrieved 2026-12-19):
https://ai.google.dev/gemini-api/docs/tokens
https://ai.google.dev/gemini-api/docs/media-resolution
https://ai.google.dev/gemini-api/docs/document-processing
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .media import _UNKNOWN_IMAGE, _decode, _pdf_pages, audio_size, image_dimensions

__all__: list[str] = []

#: Type of a file block in :func:`guard_view`.
FILE = "gemini_file"

_INLINE_BYTES = 100 * 1024 * 1024
_MOST_PAGES = 1_000
#: One hour of sound, or of a video with one frame for each second.
_UNKNOWN_SECONDS = 3_600
_IMAGE_TOKENS = {"LOW": 280, "MEDIUM": 560, "ULTRA_HIGH": 2_240}
_PAGE_TOKENS = {"LOW": 280, "HIGH": 1_120}


def streams(url: str) -> tuple[bool, bool]:
    """Whether the answer of a URL is a stream, and whether it is one of SSE events."""
    parts = urlsplit(url)
    stream = parts.path.endswith(":streamGenerateContent")
    return stream, stream and parse_qs(parts.query).get("alt") == ["sse"]


def _get(value: dict[str, Any], name: str) -> Any:
    """A field in camelCase or in snake_case. Google accepts both."""
    return value.get(name, value.get(re.sub("[A-Z]", lambda c: "_" + c[0].lower(), name)))


def _items(value: object) -> list[Any]:
    """Google also accepts one object where the API has a list."""
    return value if isinstance(value, list) else [] if value is None else [value]


def _level(*settings: object) -> str:
    """The first resolution that a file or the request sets."""
    levels = (re.search(r"_(LOW|MEDIUM|HIGH|ULTRA_HIGH)\b", str(value)) for value in settings)
    return next((found[1] for found in levels if found), "")


def _block(part: object, level: object = None) -> object:
    if not isinstance(part, dict) or ("text" in part and not part.get("thought")):
        return part
    if "text" in part:
        return {"type": "thinking", "thinking": part["text"]}
    if call := _get(part, "functionCall"):
        return {"type": "tool_use", "call": call}
    if result := _get(part, "functionResponse"):
        files = result.get("parts") if isinstance(result, dict) else None
        if files:
            result = {key: value for key, value in result.items() if key != "parts"}
        return {
            "type": "tool_result",
            "content": [result, *(_block(p, level) for p in _items(files))],
        }
    for name in ("inlineData", "fileData"):
        if isinstance(file := _get(part, name), dict):
            return {
                **file,
                "type": FILE,
                "mime": str(_get(file, "mimeType") or ""),
                "level": _level(_get(part, "mediaResolution"), level),
            }
    return {"type": "other", "part": part}


def guard_view(request: dict[str, Any]) -> dict[str, Any]:
    """The request as Anthropic messages. A request of another provider comes back unchanged.

    The text parts are the objects of the request, so a change of a text also
    changes the request.
    """
    if "contents" not in request or "messages" in request or "input" in request:
        return request
    options = _get(request, "generationConfig")
    options = options if isinstance(options, dict) else {}
    view = {key: value for key, value in request.items() if key != "contents"}
    view["messages"] = [
        {
            "role": "assistant" if content.get("role") == "model" else "user",
            "content": [
                _block(part, _get(options, "mediaResolution"))
                for part in _items(content.get("parts"))
            ],
        }
        for content in _items(request["contents"])
        if isinstance(content, dict)
    ]
    system = _get(request, "systemInstruction")
    view["system"] = _items(system.get("parts") if isinstance(system, dict) else system)
    limit = _get(options, "maxOutputTokens")
    if type(limit) is int and limit > 0:
        view["max_tokens"] = limit
    return view


def file_size(block: dict[str, Any], model: str) -> tuple[int, int]:
    """Tokens of a file as (known, allowance), see :mod:`.media`.

    Google has a table for each resolution of a file from Gemini 3 on. Older
    models count each tile of 768 x 768 pixels.
    """
    kind = block["mime"].lower().partition("/")[0]
    data = block.get("data")
    if isinstance(data, str):
        # Google accepts both alphabets, also without the padding.
        data = data.replace("-", "+").replace("_", "/") + "=" * (-len(data) % 4)
    elif not kind:
        kind = "video"  # only the address of a video needs no type
    found = re.search(r"gemini-(\d{1,3})", model)
    older = found is not None and int(found[1]) < 3
    level = block["level"]
    if kind == "image":
        if not older:
            return _IMAGE_TOKENS.get(level, 1_120), 0
        size = image_dimensions(data)
        width, height = size or _UNKNOWN_IMAGE
        tokens = 258 * math.ceil(width / 768) * math.ceil(height / 768)
        return (tokens, 0) if size else (0, tokens)
    if kind in ("audio", "video"):
        if data:
            known, rest = audio_size({"input_audio": {"data": data}})
            return (known, rest) if kind == "audio" else (0, known + rest)
        frame = 258 if older else 280 if level == "HIGH" else 70
        return 0, _UNKNOWN_SECONDS * (32 + (frame if kind == "video" else 0))
    raw = _decode(data, _INLINE_BYTES)
    page = 258 if older else _PAGE_TOKENS.get(level, 560)
    if raw and b"%PDF-" not in raw[:1024] and b"\0" not in raw:
        return len(raw) // 4, 0
    fewest, most = _pdf_pages(raw) if b"%PDF-" in raw[:1024] else (0, 0)
    if not most:
        return 0, _MOST_PAGES * page
    return fewest * page, (most - fewest) * page


def answer(text: str, model: str, key: str) -> dict[str, Any]:
    """A complete answer of the API with one text."""
    content = {"role": "model", "parts": [{"text": text}]}
    return {
        "candidates": [{"content": content, "finishReason": "STOP", "index": 0}],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0, "totalTokenCount": 0},
        "modelVersion": model,
        "responseId": f"tokenpak-{key}",
    }
