# SPDX-License-Identifier: Apache-2.0
"""Bounded, offline media estimates. Never tokenize an encoded image payload.

Every size is a pair: the tokens that the request shows, and an allowance for
what it does not show. The guard may ask for approval because of an allowance,
but it never refuses a request because of one.

Formulas and limits (retrieved 2026-12-18):
https://platform.claude.com/docs/en/build-with-claude/vision
https://platform.claude.com/docs/en/build-with-claude/vision-coordinates
https://developers.openai.com/api/docs/guides/images-vision
https://platform.claude.com/docs/en/build-with-claude/pdf-support

Unknown dimensions use the selected model/detail's maximum image cost. URLs
and file IDs are never fetched. Only image headers are decoded, not pixels,
and only the page tree of a PDF, not its pages.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
import struct
import zlib
from typing import Any

__all__: list[str] = []

_HEADER_BYTES = 1_048_576
_PDF_BYTES = 32 * 1024 * 1024
_PDF_OBJECT_BYTES = 64 * 1024 * 1024  # decompressed object streams of one file
UNKNOWN_PDF_PAGES = 600
# "Each page typically uses 1,500-3,000 tokens", plus its image.
PDF_TEXT_TOKENS_PER_PAGE = 3000
_PDF_LEAST_TOKENS_PER_PAGE = 1500
_CLAUDE_PDF_IMAGE_TOKENS = 1568
# Audio costs 10 to 32 tokens per second, and speech is rarely stored in less
# than 4 KB per second.
_AUDIO_BYTES_PER_TOKEN = 125


def _decode(data: object, limit: int) -> bytes:
    if not isinstance(data, str):
        return b""
    if data.startswith("data:"):
        header, sep, data = data.partition(",")
        if not sep or ";base64" not in header:
            return b""
    try:
        # Bound decoding independently of the supplied encoded size.
        return base64.b64decode(data[: ((limit + 2) // 3) * 4], validate=True)[:limit]
    except (ValueError, binascii.Error):
        return b""


def image_dimensions(data: object) -> tuple[int, int] | None:
    """Read PNG, JPEG, GIF or WebP dimensions from a bounded header prefix."""
    raw = _decode(data, _HEADER_BYTES)
    size = None
    try:
        if raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR":
            size = struct.unpack(">II", raw[16:24])
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            size = struct.unpack("<HH", raw[6:10])
        elif raw[:2] == b"\xff\xd8":
            offset = 2
            while offset + 4 <= len(raw):
                if raw[offset] != 0xFF:
                    break
                while offset < len(raw) and raw[offset] == 0xFF:
                    offset += 1
                marker = raw[offset]
                offset += 1
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                if marker in (0xD9, 0xDA):
                    break
                length = int.from_bytes(raw[offset : offset + 2], "big")
                if length < 2 or offset + length > len(raw):
                    break
                if marker in (
                    0xC0,
                    0xC1,
                    0xC2,
                    0xC3,
                    0xC5,
                    0xC6,
                    0xC7,
                    0xC9,
                    0xCA,
                    0xCB,
                    0xCD,
                    0xCE,
                    0xCF,
                ):
                    height, width = struct.unpack(">HH", raw[offset + 3 : offset + 7])
                    size = width, height
                    break
                offset += length
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            if raw[12:16] == b"VP8X" and len(raw) >= 30:
                size = (
                    1 + int.from_bytes(raw[24:27], "little"),
                    1 + int.from_bytes(raw[27:30], "little"),
                )
            elif raw[12:16] == b"VP8L" and len(raw) >= 25 and raw[20:21] == b"\x2f":
                bits = int.from_bytes(raw[21:25], "little")
                size = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            elif raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
                width, height = struct.unpack("<HH", raw[26:30])
                size = width & 0x3FFF, height & 0x3FFF
    except (IndexError, struct.error):
        return None
    return size if size and all(0 < n <= 1_000_000 for n in size) else None


def _claude_limits(model: str) -> tuple[int, int]:
    version = re.search(r"claude-(?:opus-|sonnet-|haiku-)?(\d+)[.-](\d+)", model)
    if version and tuple(map(int, version.groups())) < (4, 7):
        return 1568, 1568
    # Unknown Claude versions use the conservative high-resolution tier.
    return 2576, 4784


def _claude_tokens(width: int, height: int, edge: int, cap: int) -> int:
    def patches(w: int, h: int) -> int:
        return math.ceil(w / 28) * math.ceil(h / 28)

    def fits(w: int, h: int) -> bool:
        return (
            math.ceil(w / 28) * 28 <= edge
            and math.ceil(h / 28) * 28 <= edge
            and patches(w, h) <= cap
        )

    if fits(width, height):
        return patches(width, height)
    width, height = max(width, height), min(width, height)
    aspect = width / height
    lo, hi = 1, width
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return min(cap, patches(lo, max(round(lo / aspect), 1)))


def is_openai_model(model: str) -> bool:
    name = model.lower().rsplit("/", 1)[-1]
    return name.startswith(("gpt-", "chatgpt-", "codex-")) or re.match(r"o\d", name) is not None


def _openai_version(model: str) -> tuple[int, int]:
    version = re.match(r"gpt-(\d{1,3})(?:\.(\d{1,3}))?(?![\da-z])", model)
    return (int(version[1]), int(version[2] or 0)) if version else (0, 0)


def _openai_rules(model: str, detail: str) -> tuple[str, int, int | None, float]:
    # Return (method, edge/base, patch budget/tile cost, multiplier).
    model = model.lower().rsplit("/", 1)[-1]
    version = _openai_version(model)
    if version >= (5, 6):
        # Every listed model from 5.6 on has these rules. The guide gives none
        # for models that it does not list, so newer ones get them too.
        if detail == "low":
            return "patches", 512, None, 1.2
        if detail == "high":
            return "patches", 2048 if version == (5, 6) else 65535, 2500, 1.2
        return "patches", 65535, None, 1.2
    if model.startswith("gpt-4o-mini"):
        return "tiles", 2833, 5667, 1.0
    if model.startswith(("gpt-4o", "gpt-4.1")) and not model.startswith(
        ("gpt-4.1-mini", "gpt-4.1-nano")
    ):
        return "tiles", 85, 170, 1.0
    if model == "gpt-5" or model.startswith("gpt-5.1"):
        return "tiles", 70, 140, 1.0
    if model.startswith(("o1", "o3")):
        return "tiles", 75, 150, 1.0
    multiplier = 1.2
    for prefix, factor in (
        ("gpt-4.1-mini", 1.62),
        ("gpt-4.1-nano", 2.46),
        ("gpt-5-nano", 1.5),
        ("o4-mini", 1.72),
    ):
        if model.startswith(prefix):
            multiplier = factor
            break
    if model.startswith(("gpt-5.5", "gpt-5.4")):
        if detail == "original" or (detail == "auto" and model.startswith("gpt-5.5")):
            return "patches", 6000, 10000, multiplier
        if detail == "low":
            return "patches", 512 if model.startswith("gpt-5.5") else 2048, 6144, multiplier
        return "patches", 2048, 2500, multiplier
    if model.startswith(("gpt-5.2", "gpt-4.1-mini")):
        return "patches", 2048, 6144, multiplier
    if model.startswith(("gpt-5-mini", "gpt-5-nano", "gpt-4.1-nano", "o4-mini")):
        return "patches", 2048, 1536, multiplier
    # Unlisted model: do not pretend a smaller known-model budget applies.
    return "unknown", 0, None, 1.0


def image_size(block: dict[str, Any], model: str, *, anthropic: bool) -> tuple[int, int]:
    """Tokens of an image as (known, allowance)."""
    source = block.get("source") or {}
    data = source.get("data") if isinstance(source, dict) else None
    data = data or block.get("image_url")
    detail = block.get("detail")
    if isinstance(data, dict):  # OpenAI Chat
        detail = detail or data.get("detail")
        data = data.get("url")
    size = image_dimensions(data)
    if anthropic:
        edge, cap = _claude_limits(model)
        return (_claude_tokens(*size, edge, cap), 0) if size else (0, cap)
    detail = str(detail or "auto")
    tokens = _openai_image_tokens(size, model, detail)
    method = _openai_rules(model, detail)[0]
    known = method != "unknown" and (size is not None or (method == "tiles" and detail == "low"))
    return (tokens, 0) if known else (0, tokens)


def image_tokens(block: dict[str, Any], model: str, *, anthropic: bool) -> int:
    return sum(image_size(block, model, anthropic=anthropic))


def _openai_image_tokens(size: tuple[int, int] | None, model: str, detail: str) -> int:
    method, edge, budget, multiplier = _openai_rules(model, detail)
    if method == "unknown":
        return 48169  # largest supported tile cap: 2833 + 8 * 5667
    if method == "tiles":
        if detail == "low":
            return edge
        if size is None:
            return edge + 8 * int(budget or 0)
        w, h = size
        scale = min(1.0, 2048 / max(w, h), 768 / min(w, h))
        w, h = max(1, math.floor(w * scale)), max(1, math.floor(h * scale))
        return edge + math.ceil(w / 512) * math.ceil(h / 512) * int(budget or 0)
    cap = min(budget or 30000, math.ceil(edge / 32) ** 2, 30000)
    if size is None:
        return math.ceil(cap * multiplier)
    w, h = size
    scale = min(1.0, edge / max(w, h))
    w, h = max(1, round(w * scale)), max(1, round(h * scale))
    if budget and math.ceil(w / 32) * math.ceil(h / 32) > budget:
        scale = math.sqrt(1024 * budget / (w * h))
        x, y = w * scale / 32, h * scale / 32
        if min(x, y) < 1:
            # The published rounding formula degenerates to zero for a
            # sub-patch side. Use the selected cap instead of undercounting.
            return math.ceil(cap * multiplier)
        scale *= min(math.floor(x) / x, math.floor(y) / y)
        w, h = max(1, math.floor(w * scale)), max(1, math.floor(h * scale))
    return math.ceil(min(cap, math.ceil(w / 32) * math.ceil(h / 32)) * multiplier)


def audio_size(block: dict[str, Any]) -> tuple[int, int]:
    """Tokens of an OpenAI ``input_audio`` part as (known, allowance)."""
    audio = block.get("input_audio")
    data = audio.get("data") if isinstance(audio, dict) else None
    encoded = len(data) if isinstance(data, str) else 0
    return encoded * 3 // 4 // _AUDIO_BYTES_PER_TOKEN, 0


def _pdf_objects(raw: bytes) -> tuple[list[bytes], bool]:
    """Dictionaries of a PDF's objects, and whether all of them were readable.

    Files since PDF 1.5 keep most objects inside compressed object streams.
    """
    objects: list[bytes] = []
    complete = True
    streams = 0
    budget = _PDF_OBJECT_BYTES
    for obj in re.finditer(rb"\b\d{1,10}\s+\d{1,5}\s+obj\b(.*?)endobj", raw, re.S):
        dictionary, marker, data = obj[1].partition(b"stream")
        if not re.search(rb"/Type\s*/ObjStm\b", dictionary):
            objects.append(dictionary)
            continue
        streams += 1
        count = re.search(rb"/N\s+(\d{1,9})\b(?!\s+\d+\s+R)", dictionary)
        first = re.search(rb"/First\s+(\d{1,9})\b(?!\s+\d+\s+R)", dictionary)
        filters = re.findall(rb"/(\w+Decode)\b", dictionary)
        predictor = re.search(rb"/Predictor\s+(?!1\b)", dictionary)
        if not (marker and count and first) or predictor or filters not in ([], [b"FlateDecode"]):
            complete = False
            continue
        data = data[2:] if data.startswith(b"\r\n") else data[1:]
        if filters:
            inflate = zlib.decompressobj()
            try:
                data = inflate.decompress(data, budget)
            except zlib.error:  # damaged or encrypted
                complete = False
                continue
            complete = complete and inflate.eof
            budget = max(1, budget - len(data))
        header = data[: int(first[1])].split()[: 2 * int(count[1])]
        try:
            starts = sorted({int(first[1]) + int(value) for value in header[1::2]})
        except ValueError:
            complete = False
            continue
        objects.extend(
            data[start:end] for start, end in zip(starts, [*starts[1:], len(data)], strict=True)
        )
    # A file that is cut off can hold a stream without its end.
    return objects, complete and streams == len(re.findall(rb"/Type\s*/ObjStm\b", raw))


def _pdf_pages(raw: bytes) -> int:
    """Page count from the root of the page tree, 0 when it cannot be read."""
    if len(raw) > _PDF_BYTES or b"%%EOF" not in raw[-1024:]:
        return 0
    objects, complete = _pdf_objects(raw)
    roots, others = [0], [0]
    for dictionary in objects:
        if re.search(rb"/Type\s*/Pages\b", dictionary):
            count = re.search(rb"/Count\s+(\d{1,9})\b(?!\s+\d+\s+R)", dictionary)
            if count:
                is_root = not re.search(rb"/Parent\b", dictionary)
                (roots if is_root else others).append(int(count[1]))
    # A branch of the tree says only how many pages there are at least.
    return max(roots) or (max(others) if complete else 0)


def document_size(block: dict[str, Any], model: str, *, anthropic: bool) -> tuple[int, int]:
    """Tokens of a document as (known, allowance).

    Each PDF page costs its text and one image. The page count comes from the
    page tree; never infer it from the size. A file that is not in the request
    (URL, file ID), or that cannot be read, gets the allowance for the
    documented maximum of 600 pages.
    """
    source = block.get("source") or block.get("file")
    if not isinstance(source, dict):
        source = {}
    data = source.get("data") or source.get("file_data") or block.get("file_data")
    raw = _decode(data, _PDF_BYTES + 1)
    image = (
        min(_claude_limits(model)[1], _CLAUDE_PDF_IMAGE_TOKENS)
        if anthropic
        else _openai_image_tokens(None, model, "high")
    )
    page = PDF_TEXT_TOKENS_PER_PAGE + image
    if raw and not raw.startswith(b"%PDF-"):
        # OpenAI reads only the text of other files.
        if b"\0" not in raw:
            return len(raw) // 4, 0
        # A compressed office file holds at most about one token per byte.
        return 0, min(len(raw), UNKNOWN_PDF_PAGES * page)
    pages = _pdf_pages(raw) if raw else 0
    if not pages:
        return 0, UNKNOWN_PDF_PAGES * page
    least = _PDF_LEAST_TOKENS_PER_PAGE
    return pages * least, pages * (page - least)


def document_tokens(block: dict[str, Any], model: str, *, anthropic: bool) -> int:
    return sum(document_size(block, model, anthropic=anthropic))
