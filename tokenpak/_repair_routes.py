# SPDX-License-Identifier: Apache-2.0
"""Offline Aider and Continue edits for a verified installation record."""

from __future__ import annotations

import json
import math
import re
from typing import NamedTuple
from urllib.parse import urlsplit

import yaml

__all__: list[str] = []

_OPENAI = "openai-api-base"
# Releases before 1.40.0 wrote this name. Aider has no such setting and does not
# start with it (tested with 0.82.3, 0.86.1 and 0.86.2).
_ANTHROPIC = "anthropic-api-base"
# Aider hands these variables to its provider library, which reads this one.
_SET_ENV = "set-env"
_ENV = "ANTHROPIC_API_BASE="
_ENV_LINE = re.compile(r'(?:set-env: \[|[ ]*- )(?P<item>"' + _ENV + r'.*")\]?')
_CURSOR_KEYS = ("cursor.general.openaiBaseUrl", "cursor.general.anthropicBaseUrl")
_MODELS = {
    "tokenpak-sonnet": ("anthropic", "claude-sonnet-4-6"),
    "tokenpak-opus": ("anthropic", "claude-opus-4-7"),
    "tokenpak-gpt4o": ("openai", "gpt-4o"),
}
#: What an installation writes, by the version in its record. The last one is current.
#: Continue: the first form had no ``/v1`` in the address of the Anthropic models.
FORMS: dict[str, tuple[int, ...]] = {"aider": (1, 2), "continue": (1, 2)}
MAX_MANAGED_ITEMS: dict[str, int] = {
    "aider": len((_OPENAI, _ANTHROPIC)),
    "continue": len(_MODELS),
    "cursor": len(_CURSOR_KEYS),
}


# Releases 1.5.1 to 1.38.0 wrote Aider and Continue routes without a record.
# Without another choice they wrote this address. The installer always wrote
# both Aider lines with one address, and these exact Continue entries.
_DEFAULT_ADDRESS = "http://localhost:8766"
_LOOPBACK = re.compile(
    r"https?://(?:localhost|127(?:\.[0-9]{1,3}){3}|\[::1\]|0\.0\.0\.0)(?::([0-9]{1,5}))?(?![\w.:-])",
    re.I,
)
_ADDRESS = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})", re.I)


class LocalRoute(NamedTuple):
    """An entry that names a local address. Its form does not prove who wrote it."""

    key: str  #: The Aider setting, or the title of the Continue model.
    text: str  #: The entry as it is in the file.
    written: bool  #: Whether it has exactly the form that a release wrote.
    place: int  #: The line, or the position in the list of models.


def _text(raw: bytes) -> str:
    if type(raw) is not bytes:
        raise ValueError("Expected configuration bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid configuration encoding") from None


def _aider(raw: bytes, env: bool = True) -> tuple[list[str], dict[str, int]]:
    """The lines, and where each address stands. Refuse an address that is not a plain line.

    Without *env*, ``set-env`` is not looked at: the first form never wrote it.
    """
    text = _text(raw)
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029]|\r(?!\n)", text):
        raise ValueError("Unsupported Aider line break or control character")
    lines = text.splitlines(keepends=True)
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        raise ValueError("Invalid Aider YAML") from None
    keys: dict[str, int] = {}
    if root is None:
        settings = []
    elif isinstance(root, yaml.MappingNode) and not root.flow_style and not root.start_mark.column:
        settings = root.value
    else:
        raise ValueError("Unsupported Aider settings")
    if any(line.startswith(("...", "%")) for line in lines):
        raise ValueError("Unsupported Aider document marker")
    if any(name.tag == "tag:yaml.org,2002:merge" for name, _ in settings):
        raise ValueError("Unsupported Aider merge key")  # It can bring an address in.
    for name, node in settings:
        if not isinstance(name, yaml.ScalarNode) or name.value not in (_OPENAI, _ANTHROPIC):
            continue
        index = name.start_mark.line
        match = re.fullmatch(
            re.escape(name.value) + r":(?:[ \t]+(.*))?", lines[index].rstrip("\r\n")
        )
        if not match or name.value in keys:
            raise ValueError("Unsupported or duplicate Aider setting")
        value = (match[1] or "").strip()
        if (
            not isinstance(node, yaml.ScalarNode)
            or value.startswith(("|", ">", "&", "*", "!"))
            or node.end_mark.line != index
        ):
            raise ValueError("Unsupported structured Aider value")
        keys[name.value] = index
    items = [
        item
        for name, node in settings
        if env and name.value == _SET_ENV
        for item in (node.value if isinstance(node, yaml.SequenceNode) else [node])
        if isinstance(item, yaml.ScalarNode) and item.value.lstrip().startswith(_ENV)
    ]
    if items:
        if len(items) > 1 or items[0].start_mark.line != items[0].end_mark.line:
            raise ValueError("Unsupported or duplicate Aider variable")
        keys[_SET_ENV] = items[0].start_mark.line
    return lines, keys


def _env_nodes(raw: bytes) -> list[yaml.Node]:
    """The values of ``set-env`` in settings that ``_aider`` accepts."""
    root = yaml.compose(_text(raw), Loader=yaml.SafeLoader)
    return [node for name, node in root.value if name.value == _SET_ENV] if root else []


def env_selects(raw: bytes, name: str) -> bool:
    """Whether ``set-env`` gives a value to the variable *name*."""
    return any(
        item.value.strip().startswith(name + "=")
        for node in _env_nodes(raw)
        for item in (node.value if isinstance(node, yaml.SequenceNode) else [node])
        if isinstance(item, yaml.ScalarNode)
    )


def _env_address(line: str) -> str | None:
    """The address in a line that the installer could have written."""
    match = _ENV_LINE.fullmatch(line)
    if not match or line.startswith(_SET_ENV) != line.endswith("]"):
        return None
    try:
        return json.loads(match["item"]).removeprefix(_ENV)
    except ValueError:
        return None


def _is_plain_env(raw: bytes) -> bool:
    """Whether the value of ``set-env`` stands there itself, without anchor, alias or tag."""
    text = _text(raw)
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    return all(
        node.start_mark.index > name.start_mark.index  # An alias names an earlier node.
        and text[node.start_mark.index : node.start_mark.index + 1] not in ("&", "*", "!")
        for name, node in (root.value if root else [])
        if name.value == _SET_ENV
    )


def _same(one: yaml.Node, other: yaml.Node, seen: set[tuple[int, int]]) -> bool:
    if (id(one), id(other)) in seen:
        return True  # Compared before, or an alias to a node around it.
    seen.add((id(one), id(other)))
    if type(one) is not type(other) or one.tag != other.tag:
        return False
    if isinstance(one, yaml.ScalarNode):
        return one.value == other.value
    if len(one.value) != len(other.value):
        return False
    pairs = zip(one.value, other.value)
    if isinstance(one, yaml.MappingNode):
        return all(_same(a, c, seen) and _same(b, d, seen) for (a, b), (c, d) in pairs)
    return all(_same(a, b, seen) for a, b in pairs)


def _only_ours(before: bytes, after: bytes) -> bytes:
    """Read the new Aider settings again. Refuse them if another setting differs.

    A ``set-env`` that lost its last variable is no list any more, so it differs too.
    """
    kept = []
    try:
        for raw in (before, after):
            root = yaml.compose(_text(raw), Loader=yaml.SafeLoader)
            others: list[tuple[yaml.Node, yaml.Node]] = []
            variables: list[yaml.Node] = []
            for name, node in root.value if root else []:
                if name.value == _SET_ENV and isinstance(node, yaml.SequenceNode):
                    variables += [i for i in node.value if not str(i.value).startswith(_ENV)]
                elif name.value not in (_OPENAI, _ANTHROPIC):
                    others.append((name, node))
            kept.append((others, variables))
        (old, old_env), (new, new_env) = kept
        seen: set[tuple[int, int]] = set()
        same = (
            len(old) == len(new)
            and len(old_env) == len(new_env)
            and all(_same(a, c, seen) and _same(b, d, seen) for (a, b), (c, d) in zip(old, new))
            and all(_same(a, b, seen) for a, b in zip(old_env, new_env))
        )
    except (yaml.YAMLError, RecursionError):
        same = False
    if not same:
        raise ValueError(
            "The new Aider settings would change more than the TokenPak addresses. "
            "Nothing was changed."
        )
    return after


def _with_env(prior: bytes, lines: list[str], index: int | None, address: str) -> list[str]:
    """Set the Anthropic address in ``set-env`` and keep the other variables."""
    item = json.dumps(_ENV + address, ensure_ascii=False)
    if not _is_plain_env(prior):
        raise ValueError(
            "set-env in Aider settings uses a YAML anchor, alias or tag. Nothing was changed. "
            "Write it as a plain list with one item on each line and run this command again."
        )
    if index is not None:
        match = _ENV_LINE.fullmatch(lines[index])
        if not match or _env_address(lines[index]) is None:
            raise ValueError("Unsupported Aider variable")
        start, end = match.span("item")
        changed = lines[index][:start] + item + lines[index][end:]
        return [*lines[:index], changed, *lines[index + 1 :]]
    nodes = _env_nodes(prior)
    if not nodes:
        return [*lines, f"{_SET_ENV}: [{item}]"]
    node = nodes[0]
    if len(nodes) > 1 or not isinstance(node, yaml.SequenceNode) or node.flow_style:
        raise ValueError(
            "set-env in Aider settings is not a list with one item on each line. "
            "Nothing was changed. Write it as such a list and run this command again."
        )
    first = node.start_mark
    return [*lines[: first.line], " " * first.column + "- " + item, *lines[first.line :]]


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


def _cursor(raw: bytes) -> dict:
    text = _text(raw)
    try:
        data = _DECODER.decode(text) if text else {}
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError("Invalid or ambiguous Cursor JSON") from None
    if type(data) is not dict:
        raise ValueError("Expected a Cursor JSON object")
    return data


def has_managed_route(client: str, raw: bytes) -> bool:
    """Recognize possible routes without inferring who installed them."""
    if client == "aider":
        return bool(_aider(raw, env=False)[1] or _aider(raw)[1])
    if client == "cursor":
        return bool(set(_CURSOR_KEYS).intersection(_cursor(raw)))
    if client != "continue":
        raise ValueError("Unknown route client")
    return bool(_MODELS.keys() & _continue(raw)[1].keys())


def managed_addresses(client: str, raw: bytes, form: int | None = None) -> list[str]:
    """Each proxy address that an installation could have used to write this file."""
    if client == "aider":
        lines, keys = _aider(raw, env=form != 1)
        values = [
            lines[keys[key]].rstrip("\r\n").removeprefix(key + ": ") if key in keys else None
            for key in (_ANTHROPIC, _OPENAI)
        ]
        if _SET_ENV in keys:
            values.append(_env_address(lines[keys[_SET_ENV]].rstrip("\r\n")))
    elif client == "cursor":
        data = _cursor(raw)
        values = [data.get(key) for key in reversed(_CURSOR_KEYS)]
    elif client == "continue":
        data, titles = _continue(raw)
        values = [
            data["models"][titles[title]].get("apiBase") if title in titles else None
            for title in _MODELS
        ]
    else:
        raise ValueError("Unknown route client")
    found: list[str] = []
    for value in values:
        if type(value) is str:
            base = value.removesuffix("/v1")
            found.extend(url for url in (value, base, base + "/") if url not in found)
    return found


def names_local_address(raw: bytes) -> bool:
    """Whether a local address is in a file, also in one that cannot be parsed."""
    return bool(_LOOPBACK.search(raw.replace(b"\0", b"").decode("latin-1")))


def _written_base(value: object, *, openai: bool) -> str | None:
    """The address without its ending, if the installer could have written *value*."""
    if type(value) is not str:
        return None
    if openai:
        if not value.endswith("/v1"):
            return None
        value = value.removesuffix("/v1")
    else:
        value = value.removesuffix("/")
    match = _ADDRESS.fullmatch(value)
    return value if match and 0 < int(match[1]) <= 65535 else None


def local_routes(client: str, raw: bytes) -> list[LocalRoute]:
    """The entries that can lead to TokenPak, and whether a release wrote this form."""
    if client == "aider":
        lines, keys = _aider(raw)
        texts = {key: lines[index].rstrip("\r\n") for key, index in keys.items()}
        bases = {
            key: _written_base(text.removeprefix(key + ": "), openai=key == _OPENAI)
            for key, text in texts.items()
            if key != _SET_ENV
        }
        # Other local programs use one of these settings too. The installer
        # always wrote both lines, with one address.
        base = bases.get(_ANTHROPIC)
        pair = base is not None and base == bases.get(_OPENAI)
        return [
            LocalRoute(
                key,
                text,
                pair and key in bases,
                keys[key],
            )
            for key, text in texts.items()
            if _LOOPBACK.search(text)
        ]
    if client != "continue":
        raise ValueError("Unknown route client")
    data, titles = _continue(raw)
    if not titles and not data.get("models"):
        return []
    text = _text(raw)
    spans = _spans(text, _array_start(text, data))
    ports = {"8766"}
    found = []
    for index, entry in enumerate(data["models"]):
        address = entry.get("apiBase")
        match = _LOOPBACK.match(address) if type(address) is str else None
        if not match:
            continue
        title = entry.get("title")
        written = False
        if title in _MODELS:
            provider, model = _MODELS[title]
            written = _written_base(address, openai=provider == "openai") is not None and list(
                entry.items()
            ) == [
                ("title", title),
                ("provider", provider),
                ("model", model),
                ("apiBase", address),
            ]
            if written and match[1]:
                ports.add(match[1])
        start, _, end = spans[index]
        found.append((match[1], LocalRoute(title or "", text[start:end], written, index)))
    return [route for port, route in found if route.key in _MODELS or port in ports]


def local_port(route: LocalRoute) -> str | None:
    """The port of a Continue model."""
    match = _LOOPBACK.match(json.loads(route.text)["apiBase"])
    return match[1] if match else None


def without_route(client: str, raw: bytes, route: LocalRoute) -> bytes:
    """Remove one entry. All other bytes stay. Refuse if the entry is not the same."""
    if client == "aider":
        lines, keys = _aider(raw)
        index = keys.get(route.key)
        if index is None or lines[index].rstrip("\r\n") != route.text:
            raise ValueError("The entry changed")
        result = "".join(lines[:index] + lines[index + 1 :]).encode()
        if _aider(result)[1].keys() != keys.keys() - {route.key}:
            raise ValueError("The entry cannot be removed without loss")
        return _only_ours(raw, result)
    if client != "continue":
        raise ValueError("Unknown route client")
    data, titles = _continue(raw)
    index = titles.get(route.key)
    text = _text(raw)
    start = _array_start(text, data) if index is not None else 0
    if index is None or text[slice(*_spans(text, start)[index][::2])] != route.text:
        raise ValueError("The entry changed")
    result = _splice(text, start, {index: None}).encode()
    del data["models"][index]
    if _continue(result)[0] != data:
        raise ValueError("The entry cannot be removed without loss")
    return result


def installed(client: str, prior: bytes, proxy_url: str, form: int | None = None) -> bytes:
    """Predict the installer's output without reading client files. *form* is in ``FORMS``."""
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
        old = form == 1
        lines, keys = _aider(prior, env=not old)
        original = [line.rstrip("\r\n") for line in lines]
        after = original.copy()
        for key, value in ((_OPENAI, openai), (_ANTHROPIC, proxy_url))[: 2 if old else 1]:
            item = f"{key}: {value}"
            if key in keys:
                after[keys[key]] = item
            else:
                after.append(item)
        if not old:
            after = _with_env(prior, after, keys.get(_SET_ENV), proxy_url)
            if _ANTHROPIC in keys:  # The caller has checked that it is a route of a release.
                after.remove(original[keys[_ANTHROPIC]])
        if after == original:
            return prior
        newline = "\r\n" if b"\r\n" in prior else "\n"
        result = (newline.join(after) + newline).encode()
        return result if old else _only_ours(prior, result)
    if client == "cursor":
        data = _cursor(prior)
        changed = False
        for key, value in (
            ("cursor.general.openaiBaseUrl", openai),
            ("cursor.general.anthropicBaseUrl", proxy_url),
        ):
            if data.get(key) != value:
                data[key] = value
                changed = True
        return (json.dumps(data, indent=2) + "\n").encode() if changed else prior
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
            "apiBase": proxy_url if form == 1 and provider == "anthropic" else openai,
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
    form = 1 if _ANTHROPIC in _aider(applied, env=False)[1] else 2
    before, original = _aider(prior, env=form != 1)
    wrote, managed = _aider(applied, env=form != 1)
    lines, present = _aider(current, env=form != 1)
    if not any(
        installed("aider", prior, url, form) == applied
        for url in managed_addresses("aider", applied, form)
    ):
        raise ValueError("Inconsistent Aider installation record")
    # The older route that the variable replaced. It comes back when the variable goes.
    older = before[original[_ANTHROPIC]] if form == 2 and _ANTHROPIC in original else None
    again = False
    restored = unresolved = 0
    for key in managed:
        old = before[original[key]].rstrip("\r\n") if key in original else None
        new = wrote[managed[key]].rstrip("\r\n")
        now = lines[present[key]].rstrip("\r\n") if key in present else None
        if old == new or now == old:
            continue
        if now != new or (key == _SET_ENV and older and _ANTHROPIC in present):
            unresolved += 1
            continue
        index = present[key]
        again = again or key == _SET_ENV
        lines[index] = old + lines[index][len(new) :] if old is not None else ""
        restored += 1
    if current == applied:
        return prior, restored, unresolved
    if older and again:
        newline = "\r\n" if b"\r\n" in current else "\n"
        beside = present.get(_OPENAI, len(lines) - 1)
        if _OPENAI in present and original[_ANTHROPIC] < original[_OPENAI]:
            beside -= 1
        if beside >= 0 and lines[beside]:
            lines[beside] = lines[beside].rstrip("\r\n") + newline
        lines.insert(beside + 1, older.rstrip("\r\n") + newline)
    return _only_ours(current, "".join(lines).encode()), restored, unresolved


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
    if not any(
        installed("continue", prior, url, form) == applied
        for form in FORMS["continue"]
        for url in managed_addresses("continue", applied)
    ):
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


def _restore_cursor(prior: bytes, applied: bytes, current: bytes) -> tuple[bytes, int, int]:
    before = _cursor(prior)
    wrote = _cursor(applied)
    data = _cursor(current)
    url = wrote.get("cursor.general.anthropicBaseUrl")
    if not isinstance(url, str):
        raise ValueError("Missing Cursor installation record")
    if installed("cursor", prior, url) != applied:
        raise ValueError("Inconsistent Cursor installation record")
    prior_text = _text(prior)
    prior_spans = _spans(prior_text, prior_text.index("{")) if before else []
    prior_keys = list(before)
    current_keys = list(data)
    edits: dict[int, str | None] = {}
    unresolved = 0
    for key in _CURSOR_KEYS:
        had_old = key in before
        old = before.get(key)
        new = wrote[key]
        has_now = key in data
        now = data.get(key)
        if (
            (had_old and old == new)
            or (had_old and has_now and now == old)
            or (not had_old and not has_now)
        ):
            continue
        if not has_now or now != new:
            unresolved += 1
            continue
        replacement = None
        if had_old:
            start, _, end = prior_spans[prior_keys.index(key)]
            replacement = prior_text[start:end]
        edits[current_keys.index(key)] = replacement
    if current == applied:
        return prior, len(edits), unresolved
    if not edits:
        return current, 0, unresolved
    text = _text(current)
    result = _splice(text, text.index("{"), edits)
    return result.encode(), len(edits), unresolved


def restore(client: str, prior: bytes, applied: bytes, current: bytes) -> tuple[bytes, int, int]:
    """Return proposed bytes, restored item count and unresolved item count."""
    if client == "aider":
        return _restore_aider(prior, applied, current)
    if client == "continue":
        return _restore_continue(prior, applied, current)
    if client == "cursor":
        return _restore_cursor(prior, applied, current)
    raise ValueError("Unknown route client")
