# SPDX-License-Identifier: Apache-2.0
"""A Gemini ``generateContent`` request in the form that TokenPakGuard reads.

Token counts (retrieved 2026-12-19):
https://ai.google.dev/gemini-api/docs/tokens
https://ai.google.dev/gemini-api/docs/media-resolution
https://ai.google.dev/gemini-api/docs/document-processing
https://ai.google.dev/gemini-api/docs/image-understanding
https://ai.google.dev/gemini-api/docs/video-understanding
https://ai.google.dev/api/generate-content
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .media import (
    _UNKNOWN_IMAGE,
    _decode,
    _pdf_pages,
    audio_size,
    binary_allowance,
    image_dimensions,
)

__all__: list[str] = []

#: Type of a file block in :func:`guard_view`.
FILE = "gemini_file"
#: The estimator counts a block of this type as JSON text, whatever the data in it says.
_JSON = "tool_use"
_SIGNATURE = "thought signature"

_INLINE_BYTES = 100 * 1024 * 1024
_MOST_PAGES = 1_000
#: One hour of sound, or of a video with one frame for each second.
_UNKNOWN_SECONDS = 3_600
_IMAGE_TOKENS = {"LOW": 280, "MEDIUM": 560, "ULTRA_HIGH": 2_240}
_OLDER_IMAGE_TOKENS = {"LOW": 64, "MEDIUM": 256}
_PAGE_TOKENS = {"LOW": 280, "HIGH": 1_120}


def streams(url: str) -> tuple[bool, bool]:
    """Whether the answer of a URL is a stream, and whether it is one of SSE events."""
    parts = urlsplit(url)
    stream = parts.path.endswith(":streamGenerateContent")
    return stream, stream and parse_qs(parts.query).get("alt") == ["sse"]


def _get(value: dict[str, Any], name: str) -> Any:
    """A field in camelCase or in snake_case. Google accepts both, and null for "not set"."""
    found = value.get(name)
    if found is None:
        found = value.get(re.sub("[A-Z]", lambda c: "_" + c[0].lower(), name))
    return found


def _items(value: object) -> list[Any]:
    """Google also accepts one object where the API has a list."""
    return value if isinstance(value, list) else [] if value is None else [value]


def _level(*settings: object) -> str:
    """The first resolution that a file or the request sets."""
    levels = (re.search(r"_(LOW|MEDIUM|HIGH|ULTRA_HIGH)\b", str(value)) for value in settings)
    return next((found[1] for found in levels if found), "")


def _number(value: object) -> float:
    """A positive number, or 0. Google also accepts ``"77"`` for 77."""
    try:
        number = float(value) if isinstance(value, (int, float, str)) else 0.0
    except (ValueError, OverflowError):
        return 0.0
    return min(number, 1e9) if number > 0 else 0.0


def _clip(part: dict[str, Any]) -> tuple[float, float]:
    """The seconds of a video that the model gets, and the frames of each second."""
    clip = _get(part, "videoMetadata")
    clip = clip if isinstance(clip, dict) else {}
    offsets = (str(_get(clip, name)).removesuffix("s") for name in ("startOffset", "endOffset"))
    start, end = map(_number, offsets)
    return (end - start if end > start else _UNKNOWN_SECONDS), _number(clip.get("fps")) or 1.0


def _block(part: object, level: object = None) -> object:
    if not isinstance(part, dict):
        return {"type": _JSON, "part": part}
    if part.get("text") is not None:
        return {"type": "thinking", "thinking": part["text"]} if part.get("thought") else part
    if isinstance(result := _get(part, "functionResponse"), dict):
        data = {key: value for key, value in result.items() if key != "parts"}
        files = [_block(file, level) for file in _items(result.get("parts"))]
        return {"type": "tool_result", "content": [{"type": _JSON, "result": data}, *files]}
    for name in ("inlineData", "fileData"):
        if isinstance(file := _get(part, name), dict):
            return {
                **file,
                "type": FILE,
                "mime": str(_get(file, "mimeType") or ""),
                "level": _level(_get(part, "mediaResolution"), level),
                "clip": _clip(part),
            }
    signature = ("thoughtSignature", "thought_signature")
    return {"type": _JSON, "part": {k: v for k, v in part.items() if k not in signature}}


def _message(content: object, level: object) -> dict[str, Any]:
    """One content. A signature that comes with a part is a block of its own."""
    if not isinstance(content, dict):
        content = {"parts": [content]}
    blocks: list[object] = []
    for part in _items(content.get("parts")):
        blocks.append(_block(part, level))
        if isinstance(part, dict) and (signature := _get(part, "thoughtSignature")):
            blocks.append({"type": FILE, "mime": _SIGNATURE, "data": signature})
    role = content.get("role") or "user"
    if role not in ("user", "model"):  # "function" has results, not words of the user
        blocks = [{"type": "tool_result", "content": blocks}]
    return {"role": "assistant" if role == "model" else "user", "content": blocks}


def guard_view(request: dict[str, Any]) -> dict[str, Any]:
    """The request as Anthropic messages. A request of another provider comes back unchanged.

    The text parts are the objects of the request, so a change of a text also
    changes the request.
    """
    if (
        "contents" not in request
        and "content" in request
        and "messages" not in request
        and "input" not in request
    ):
        view = {key: value for key, value in request.items() if key != "content"}
        view["messages"] = [_message(request["content"], None)]
        return view
    if "contents" not in request or "messages" in request or "input" in request:
        return request
    options = _get(request, "generationConfig")
    options = options if isinstance(options, dict) else {}
    view = {key: value for key, value in request.items() if key != "contents"}
    level = _get(options, "mediaResolution")
    view["messages"] = [_message(content, level) for content in _items(request["contents"])]
    system = _get(request, "systemInstruction")
    view["system"] = _items(system.get("parts") if isinstance(system, dict) else system)
    view["tools"] = _items(request.get("tools"))
    for name, option in (("max_tokens", "maxOutputTokens"), ("n", "candidateCount")):
        if number := int(_number(_get(options, option))):
            view[name] = number
    return view


def file_size(block: dict[str, Any], model: str) -> tuple[int, int]:
    """Tokens of a file as (known, allowance), see :mod:`.media`.

    Google has a table for each resolution of a file from Gemini 3 on.
    """
    data = block.get("data")
    if block["mime"] == _SIGNATURE:
        # It is a part of the input, and Google does not say how many tokens it has.
        return 0, len(str(data)) // 4
    kind = block["mime"].lower().partition("/")[0]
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
        if level in _OLDER_IMAGE_TOKENS:
            return _OLDER_IMAGE_TOKENS[level], 0
        # Google's pages do not agree: 258 tokens for an image, or 258 for each tile. A side of a tile has 768 pixels, or the short side of the image / 1.5.
        size = image_dimensions(data)
        width, height = size or _UNKNOWN_IMAGE
        side = min(max(256, int(min(width, height) / 1.5)), 768)
        small = max(width, height) <= 384
        tiles = 1 if small else math.ceil(width / side) * math.ceil(height / side)
        return (258, 258 * (tiles - 1)) if size else (0, 258 * tiles)
    if kind in ("audio", "video"):
        if data:
            known, rest = audio_size({"input_audio": {"data": data}})
            return (known, rest) if kind == "audio" else (0, known + rest)
        seconds, frames = block["clip"]
        frame = (66 if level == "LOW" else 258) if older else 280 if level == "HIGH" else 70
        return 0, math.ceil(seconds * (32 + (frames * frame if kind == "video" else 0)))
    raw = _decode(data, _INLINE_BYTES)
    page = 258 if older else _PAGE_TOKENS.get(level, 560)
    if raw and b"%PDF-" not in raw[:1024]:
        if b"\0" not in raw:
            return len(raw) // 4, 0
        return 0, binary_allowance(raw, _MOST_PAGES * page)
    fewest, most = _pdf_pages(raw) if raw else (0, 0)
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
