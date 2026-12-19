# SPDX-License-Identifier: Apache-2.0
"""Bounded, offline media estimates. Never tokenize an encoded image payload.

Every size is a pair: the tokens that the request shows, and an allowance for
what it does not show. The guard may ask for approval because of an allowance,
but it never refuses a request because of one.

Formulas and limits (retrieved 2026-12-18):
https://platform.claude.com/docs/en/build-with-claude/vision
https://platform.claude.com/docs/en/build-with-claude/vision-coordinates
https://developers.openai.com/api/docs/guides/images-vision
https://developers.openai.com/api/docs/guides/file-inputs
https://platform.claude.com/docs/en/build-with-claude/pdf-support

An image of unknown size gets the cost of a large one, 2048 x 2048 pixels. URLs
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
from collections.abc import Iterator
from itertools import islice, pairwise
from typing import Any

__all__: list[str] = []

_HEADER_BYTES = 1_048_576
_PDF_BYTES = 32 * 1024 * 1024
# Limits for the object streams of one file: decompressed bytes in total, how
# much larger than the file they can be, and the bytes of their offset tables.
_PDF_OBJECT_BYTES = 64 * 1024 * 1024
_PDF_OBJECT_RATIO = 32
_PDF_TABLE_BYTES = 1024 * 1024
UNKNOWN_PDF_PAGES = 600
# "Each page typically uses 1,500-3,000 tokens", plus its image.
PDF_TEXT_TOKENS_PER_PAGE = 3000
_PDF_LEAST_TOKENS_PER_PAGE = 1500
_CLAUDE_PDF_IMAGE_TOKENS = 1568
# Audio costs 10 to 32 tokens per second. Speech is rarely stored in less than
# 4 KB per second, and uncompressed stereo at 48 kHz takes 192 KB.
_AUDIO_BYTES_PER_TOKEN = 125
_AUDIO_MOST_BYTES_PER_TOKEN = 19_200
_UNKNOWN_AUDIO_TOKENS = 25_000_000 // _AUDIO_BYTES_PER_TOKEN  # a file of 25 MB
_OFFICE_FILE_PARTS = 10_000
_UNKNOWN_IMAGE = 4240, 2832  # a photo of 12 megapixels
_PDF_IMAGE = 2048, 2048
_SHEET_ROWS = 1_000  # OpenAI reads no more of each sheet
# Text up to the end of a row (with the blank lines behind it), to the end of a
# quoted cell, or to the end of the sheet. A quote opens a cell only at its start;
# any other one belongs to its cell. Two zero bytes stand for a doubled quote.
_SHEET_PARTS = {
    separator: re.compile(
        rb"""[^\r\n"\0]*(?:([\r\n][ \r\n]*)|(?<![^\r\n%b])\0*"[^"]*"?|["\0][^\r\n%b]*|\Z)"""
        % (re.escape(separator), re.escape(separator))
    )
    for separator in (b",", b";", b"\t", b"|")
}
# A quoted cell behind a separator. In front of a separator or a line end, the
# quote is more likely the end of a cell whose text ends with that character.
_SHEET_CELLS = {
    separator: re.compile(re.escape(separator) + rb"""\0*"(?![,;\t|\r\n]|\Z)""")
    for separator in _SHEET_PARTS
}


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
        w, h = size or _UNKNOWN_IMAGE
        scale = min(1.0, 2048 / max(w, h), 768 / min(w, h))
        w, h = max(1, math.floor(w * scale)), max(1, math.floor(h * scale))
        return edge + math.ceil(w / 512) * math.ceil(h / 512) * int(budget or 0)
    cap = min(budget or 30000, math.ceil(edge / 32) ** 2, 30000)
    w, h = size or _UNKNOWN_IMAGE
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
    """Tokens of an OpenAI ``input_audio`` part as (known, allowance).

    The length in seconds depends on the encoding, so most of it is allowance.
    """
    audio = block.get("input_audio")
    data = (audio.get("data") or audio.get("url")) if isinstance(audio, dict) else audio
    if not isinstance(data, str) or not data or "://" in data[:16]:
        return 0, _UNKNOWN_AUDIO_TOKENS
    size = len(data) * 3 // 4
    known = size // _AUDIO_MOST_BYTES_PER_TOKEN
    return known, size // _AUDIO_BYTES_PER_TOKEN - known


def _pdf_name(name: str) -> bytes:
    """Pattern for a PDF name. Each character can be written as ``#`` and its code."""
    return b"/" + b"".join(b"(?:%c|#(?i:%02x))" % (ord(c), ord(c)) for c in name) + rb"(?![\w#.+-])"


_PDF_NUMBER = rb"\s*\+?(\d{1,9})\b(?!\s+\d+\s+R\b)"
_PDF_TYPE = _pdf_name("Type") + rb"\s*"
_PDF_COMMENT = re.compile(_PDF_TYPE + b"%")  # can hide the type
_PDF_OBJECT = re.compile(rb"(?<!\d)\d{1,10}\s+\d{1,5}\s+obj\b")
_PDF_STREAM = re.compile(_PDF_TYPE + _pdf_name("ObjStm"))
_PDF_TREE = re.compile(_PDF_TYPE + _pdf_name("Pages"))
_PDF_LEAF = re.compile(_PDF_TYPE + _pdf_name("Page"))
_PDF_PARENT = re.compile(_pdf_name("Parent"))
_PDF_COUNT = re.compile(_pdf_name("Count") + _PDF_NUMBER)
_PDF_N = re.compile(_pdf_name("N") + _PDF_NUMBER)
_PDF_FIRST = re.compile(_pdf_name("First") + _PDF_NUMBER)
_PDF_TABLE = re.compile(rb"[\d\s]*")


def _pdf_sections(raw: bytes) -> Iterator[tuple[int, bytes]]:
    """Number and content of each object, in one pass also when ends are missing."""
    position = 0
    while match := _PDF_OBJECT.search(raw, position):
        end = raw.find(b"endobj", match.end())
        if end < 0:
            return
        yield int(match[0].split()[0]), raw[match.end() : end]
        position = end + len(b"endobj")


def _pdf_trees(raw: bytes) -> tuple[list[bytes], int] | None:
    """The page tree dictionaries of a PDF, and the number of page objects.

    Saving a comment or a signature adds a new version of the page, with the
    same object number. It does not add a page.

    Files since PDF 1.5 keep most objects inside compressed object streams.
    None when a part is unreadable: it can hold a newer page tree than the one
    that the file shows.
    """
    if _PDF_COMMENT.search(raw):
        return None
    trees: list[bytes] = []
    pages: set[int] = set()
    leaves = sum(1 for _ in _PDF_LEAF.finditer(raw))
    streams = shown = 0
    budget = min(_PDF_OBJECT_BYTES, _PDF_TABLE_BYTES + _PDF_OBJECT_RATIO * len(raw))
    tables = _PDF_TABLE_BYTES
    for number, section in _pdf_sections(raw):
        dictionary, marker, data = section.partition(b"stream")
        if not _PDF_STREAM.search(dictionary):
            if _PDF_TREE.search(dictionary):
                trees.append(dictionary)
                shown += 1
            if _PDF_LEAF.search(dictionary):
                leaves -= number in pages
                pages.add(number)
            continue
        streams += 1
        count = _PDF_N.search(dictionary)
        first = _PDF_FIRST.search(dictionary)
        filters = re.findall(rb"/([\w#]+Decode)\b", dictionary)
        predictor = re.search(rb"/Predictor\s+(?!1\b)", dictionary)
        if not (marker and count and first) or predictor or filters not in ([], [b"FlateDecode"]):
            return None
        data = data[2:] if data.startswith(b"\r\n") else data[1:]
        if filters:
            inflate = zlib.decompressobj()
            try:
                data = inflate.decompress(data, budget)
            except zlib.error:  # damaged or encrypted
                return None
            if not inflate.eof:
                return None
            budget = max(1, budget - len(data))
        if not _PDF_TABLE.fullmatch(data, 0, int(first[1])) or _PDF_COMMENT.search(data):
            return None  # for example encoded in a way that the dictionary hides
        expected = sum(1 for _ in _PDF_TREE.finditer(data))
        found_leaves = sum(1 for _ in _PDF_LEAF.finditer(data))
        if filters:
            leaves += found_leaves
        else:
            shown += expected
        if not expected and not found_leaves:
            continue
        tables -= int(first[1])
        if tables < 0:
            if not expected:  # count each version as a page
                continue
            return None
        header = data[: int(first[1])].split()[: 2 * int(count[1])]
        try:
            numbers = {int(first[1]) + int(b): int(a) for a, b in zip(header[::2], header[1::2])}
        except ValueError:
            return None
        found = []
        for start, end in pairwise([*sorted(numbers), len(data)]):
            if _PDF_TREE.search(data, start, end):
                found.append(data[start:end])
            elif _PDF_LEAF.search(data, start, end):
                leaves -= numbers[start] in pages
                pages.add(numbers[start])
        if len(found) != expected:
            return None
        trees += found
    # An object without its end is not in a section.
    if streams != sum(1 for _ in _PDF_STREAM.finditer(raw)):
        return None
    if shown != sum(1 for _ in _PDF_TREE.finditer(raw)):
        return None
    return trees, leaves


def _pdf_pages(raw: bytes) -> tuple[int, int]:
    """Least and most pages by the root of the page tree, 0 when it is unknown.

    An old revision or an attached file gives a second root.
    """
    if len(raw) > _PDF_BYTES or b"%%EOF" not in raw[-1024:]:
        return 0, 0
    found = _pdf_trees(raw)
    if found is None:
        return 0, 0
    trees, leaves = found
    roots = []
    for tree in trees:
        count = _PDF_COUNT.search(tree)
        if not count:  # stored elsewhere
            return 0, 0
        if not _PDF_PARENT.search(tree):
            roots.append(int(count[1]))
    return (min(roots), max(*roots, leaves)) if roots else (0, 0)


def _named(names: list[object], *endings: str) -> bool:
    """Whether a file name or media type ends with one of these."""
    return any(isinstance(name, str) and name.lower().endswith(endings) for name in names)


def _is_pdf(raw: bytes, names: list[object]) -> bool:
    """Whether a file is a PDF. Readers accept other bytes in front of its header."""
    return b"%PDF-" in raw[:1024] or _named(names, "pdf")


def _first_rows(raw: bytes) -> tuple[int, int]:
    """Least and most bytes of the header and the rows of a sheet that OpenAI reads.

    A quoted cell can hold line ends. Where one starts depends on the separator:
    a comma, or another one that the header or a quoted cell shows.
    """
    # Without a byte order mark and the blank lines in front.
    text = re.sub(rb"\A(?:\xef\xbb\xbf)?(?:[ \r\n]*[\r\n])?", b"", raw).replace(b'""', b"\0\0")
    header = re.split(rb"[\r\n]", text, maxsplit=1)[0]
    sizes = []
    for separator, part in _SHEET_PARTS.items():
        shown = separator in header or _SHEET_CELLS[separator].search(text)
        if separator == b"," or shown:
            ends = (found.end() for found in part.finditer(text) if found[1])
            sizes.append(next(islice(ends, _SHEET_ROWS, None), len(text)))
    return min(sizes), max(sizes)


def _office_bytes(raw: bytes) -> int | None:
    """Decompressed size of an office file without its media, None when unknown.

    Reads only the directory at the end of the archive.
    """
    end = raw.rfind(b"PK\x05\x06")
    if end < 0:
        return None
    total = 0
    at = int.from_bytes(raw[end + 16 : end + 20], "little")
    for _ in range(_OFFICE_FILE_PARTS):
        if raw[at : at + 4] != b"PK\x01\x02":
            return total if at == end else None
        length, extra, comment = struct.unpack("<HHH", raw[at + 28 : at + 34].ljust(6, b"\0"))
        if not re.search(rb"(?:^|/)(?:media|Pictures)/", raw[at + 46 : at + 46 + length]):
            total += int.from_bytes(raw[at + 24 : at + 28], "little")
        at += 46 + length + extra + comment
    return None


def binary_allowance(raw: bytes, most: int) -> int:
    """Allowance for a file that is no text and no PDF."""
    if not raw.startswith(b"PK"):
        return min(len(raw), most)
    size = _office_bytes(raw)
    return most if size is None else min(size // 4, most)


def _pdf_page(model: str, detail: object, *, anthropic: bool) -> tuple[int, int]:
    """Least and expected tokens of one PDF page: its text and one image."""
    if anthropic:
        image = min(_claude_limits(model)[1], _CLAUDE_PDF_IMAGE_TOKENS)
        return _PDF_LEAST_TOKENS_PER_PAGE, PDF_TEXT_TOKENS_PER_PAGE + image
    if detail not in ("low", "high"):
        newer = _openai_version(model.lower().rsplit("/", 1)[-1]) >= (5, 6)
        detail = "high" if newer else "low"
    image = _openai_image_tokens(_PDF_IMAGE, model, detail)
    if _openai_rules(model, detail)[0] == "unknown":
        return 0, PDF_TEXT_TOKENS_PER_PAGE + image
    # The guide gives no text size, and a page can have none.
    return _openai_image_tokens((512, 512), model, detail), PDF_TEXT_TOKENS_PER_PAGE + image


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
    least, page = _pdf_page(model, block.get("detail"), anthropic=anthropic)
    prefix = data[:64].partition(";")[0] if isinstance(data, str) else ""
    names = [source.get("media_type"), source.get("filename"), block.get("filename"), prefix]
    if raw and not _is_pdf(raw, names):
        # OpenAI reads only the text of other files.
        if b"\0" not in raw:
            if is_openai_model(model) and _named(names, "csv", "tsv", "tab-separated-values"):
                least, most = _first_rows(raw)
                return least // 4, most // 4 - least // 4
            return len(raw) // 4, 0
        return 0, binary_allowance(raw, UNKNOWN_PDF_PAGES * page)
    fewest, most_pages = _pdf_pages(raw) if raw else (0, 0)
    if not most_pages:
        return 0, UNKNOWN_PDF_PAGES * page
    return fewest * least, most_pages * page - fewest * least


def document_tokens(block: dict[str, Any], model: str, *, anthropic: bool) -> int:
    return sum(document_size(block, model, anthropic=anthropic))
