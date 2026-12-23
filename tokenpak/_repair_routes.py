# SPDX-License-Identifier: Apache-2.0
"""Offline Aider and Continue edits for a verified installation record."""

from __future__ import annotations

import json
import math
import re
from urllib.parse import urlsplit

__all__: list[str] = []

_OPENAI = "openai-api-base"
_ANTHROPIC = "anthropic-api-base"
_MODELS = {
    "tokenpak-sonnet": ("anthropic", "claude-sonnet-4-6"),
    "tokenpak-opus": ("anthropic", "claude-opus-4-7"),
    "tokenpak-gpt4o": ("openai", "gpt-4o"),
}


def _text(raw: bytes) -> str:
    if type(raw) is not bytes:
        raise ValueError("Expected configuration bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid configuration encoding") from None


def _aider(raw: bytes) -> tuple[list[str], dict[str, int]]:
    """Recognize the installer's flat YAML subset. Refuse ambiguous syntax."""
    text = _text(raw)
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]|\r(?!\n)", text):
        raise ValueError("Unsupported Aider line break or control character")
    lines = text.splitlines(keepends=True)
    keys: dict[str, int] = {}
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+):(?:[ \t]+(.*))?", line.rstrip("\r\n"))
        if not match or match[1] in keys:
            raise ValueError("Unsupported or duplicate Aider setting")
        value = (match[2] or "").strip()
        if value.startswith(("|", ">", "&", "*", "!", "%", "{", "[")):
            raise ValueError("Unsupported structured Aider value")
        if value.startswith(("'", '"')):
            if not re.fullmatch(r"""(?:'(?:[^']|'')*'|"(?:[^"\\]|\\.)*")(?:[ \t]+#.*)?""", value):
                raise ValueError("Ambiguous Aider quoting")
        elif ": " in value.split(" #", 1)[0]:
            raise ValueError("Ambiguous Aider scalar")
        keys[match[1]] = i
    return lines, keys


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Invalid JSON number")
    return number


_DECODER = json.JSONDecoder(object_pairs_hook=_pairs, parse_constant=_finite, parse_float=_finite)


def _continue(raw: bytes) -> tuple[dict, dict[str, int]]:
    text = _text(raw)
    try:
        data = _DECODER.decode(text) if text else {}
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError("Invalid or ambiguous Continue JSON") from None
    if type(data) is not dict or type(data.get("models", [])) is not list:
        raise ValueError("Expected a Continue object with an optional models list")
    titles: dict[str, int] = {}
    for i, entry in enumerate(data.get("models", [])):
        if type(entry) is not dict:
            raise ValueError("Invalid Continue model")
        if "title" in entry:
            title = entry["title"]
            if type(title) is not str or not title.strip() or title in titles:
                raise ValueError("Invalid or duplicate Continue model title")
            titles[title] = i
    return data, titles


def has_managed_route(client: str, raw: bytes) -> bool:
    """Recognize possible routes without inferring who installed them."""
    if client == "aider":
        return bool({_OPENAI, _ANTHROPIC}.intersection(_aider(raw)[1]))
    if client != "continue":
        raise ValueError("Unknown route client")
    return bool(_MODELS.keys() & _continue(raw)[1].keys())


def installed(client: str, prior: bytes, proxy_url: str) -> bytes:
    """Predict the existing installer's output without reading client files."""
    try:
        if type(proxy_url) is not str or re.search(r"[\s\x00-\x1f\x7f?#]", proxy_url):
            raise ValueError
        url = urlsplit(proxy_url)
        proxy_url.encode("utf-8")
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.port == 0
        ):
            raise ValueError
    except ValueError:
        raise ValueError("Invalid proxy URL") from None
    openai = proxy_url.rstrip("/") + "/v1"
    if client == "aider":
        lines, keys = _aider(prior)
        original = [line.rstrip("\r\n") for line in lines]
        after = original.copy()
        for key, value in ((_OPENAI, openai), (_ANTHROPIC, proxy_url)):
            item = f"{key}: {value}"
            if key in keys:
                after[keys[key]] = item
            else:
                after.append(item)
        if after == original:
            return prior
        newline = "\r\n" if b"\r\n" in prior else "\n"
        return (newline.join(after) + newline).encode()
    if client != "continue":
        raise ValueError("Unknown route client")
    data, titles = _continue(prior)
    models = data.setdefault("models", [])
    changed = False
    for title, (provider, model) in _MODELS.items():
        item = {
            "title": title,
            "provider": provider,
            "model": model,
            "apiBase": openai if provider == "openai" else proxy_url,
        }
        if title not in titles:
            models.append(item)
        elif models[titles[title]] != item:
            models[titles[title]] = item
        else:
            continue
        changed = True
    return (json.dumps(data, indent=2) + "\n").encode() if changed else prior


def _restore_aider(prior: bytes, applied: bytes, current: bytes) -> tuple[bytes, int, int]:
    before, original = _aider(prior)
    wrote, managed = _aider(applied)
    lines, present = _aider(current)
    if _ANTHROPIC not in managed:
        raise ValueError("Missing Aider installation record")
    url = wrote[managed[_ANTHROPIC]].rstrip("\r\n").removeprefix(_ANTHROPIC + ": ")
    if installed("aider", prior, url) != applied:
        raise ValueError("Inconsistent Aider installation record")
    restored = unresolved = 0
    for key in (_OPENAI, _ANTHROPIC):
        old = before[original[key]].rstrip("\r\n") if key in original else None
        new = wrote[managed[key]].rstrip("\r\n")
        now = lines[present[key]].rstrip("\r\n") if key in present else None
        if old == new or now == old:
            continue
        if now != new:
            unresolved += 1
            continue
        index = present[key]
        lines[index] = old + lines[index][len(new) :] if old is not None else ""
        restored += 1
    return prior if current == applied else "".join(lines).encode(), restored, unresolved


def _spans(text: str, start: int) -> list[tuple[int, int, int]]:
    """Member start, value start and value end in an already validated container."""
    fields = text[start] == "{"
    cursor = start + 1
    spans = []
    while True:
        while text[cursor] in " \r\n\t,":
            cursor += 1
        if text[cursor] in "]}":
            return spans
        begin = cursor
        if fields:
            _, cursor = _DECODER.raw_decode(text, cursor)
            while text[cursor] in " \r\n\t:":
                cursor += 1
        _, end = _DECODER.raw_decode(text, cursor)
        spans.append((begin, cursor, end))
        cursor = end


def _splice(text: str, start: int, edits: dict[int, str | None]) -> str:
    """Preserve surviving members and their whitespace on both sides of commas."""
    last = start + 1
    output = [text[:last]]
    spans = _spans(text, start)
    for index, (begin, _, end) in enumerate(spans):
        replacement = edits.get(index, text[begin:end])
        if replacement is not None:
            if len(output) > 1:
                output.append(",")
            output.extend((text[last:begin].rpartition(",")[2], replacement))
            if index + 1 < len(spans):
                output.append(text[end : spans[index + 1][0]].partition(",")[0])
        last = end
    return "".join(output) + text[last:]


def _array_start(text: str, data: dict) -> int:
    return _spans(text, text.index("{"))[list(data).index("models")][1]


def _restore_continue(prior: bytes, applied: bytes, current: bytes) -> tuple[bytes, int, int]:
    before, original = _continue(prior)
    wrote, managed = _continue(applied)
    data, present = _continue(current)
    if "tokenpak-sonnet" not in managed:
        raise ValueError("Missing Continue installation record")
    url = wrote["models"][managed["tokenpak-sonnet"]].get("apiBase")
    if installed("continue", prior, url) != applied:
        raise ValueError("Inconsistent Continue installation record")
    prior_text = _text(prior)
    spans = _spans(prior_text, _array_start(prior_text, before)) if original else []
    edits: dict[int, str | None] = {}
    unresolved = 0
    for name in _MODELS:
        old = before["models"][original[name]] if name in original else None
        new = wrote["models"][managed[name]]
        now = data["models"][present[name]] if name in present else None
        if old == new or now == old:
            continue
        if now != new:
            unresolved += 1
            continue
        replacement = None
        if old is not None:
            start, _, end = spans[original[name]]
            replacement = prior_text[start:end]
        edits[present[name]] = replacement
    if current == applied:
        return prior, len(edits), unresolved
    if not edits:
        return current, 0, unresolved
    text = _text(current)
    if "models" not in before and len(edits) == len(data["models"]):
        result = _splice(text, text.index("{"), {list(data).index("models"): None})
    else:
        result = _splice(text, _array_start(text, data), edits)
    return result.encode(), len(edits), unresolved


def restore(client: str, prior: bytes, applied: bytes, current: bytes) -> tuple[bytes, int, int]:
    """Return proposed bytes, restored item count and unresolved item count."""
    if client == "aider":
        return _restore_aider(prior, applied, current)
    if client == "continue":
        return _restore_continue(prior, applied, current)
    raise ValueError("Unknown route client")
