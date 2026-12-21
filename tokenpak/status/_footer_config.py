# SPDX-License-Identifier: Apache-2.0
"""Which widgets the companion footer shows: presets, ``footer.json`` and variables.

``footer.json`` is in the TokenPak home. Each key is optional::

    {
      "schema_version": 1,
      "preset": "balanced",
      "items": ["context", "cache-ttl", "session-cost"],
      "modes": {"rate-limits": "always"},
      "clients": {"claude": {"preset": "minimal", "rows": [["context"], ["@default"]]}}
    }

The first of these that has a usable value decides which widgets are on, and in which
order: the variable ``TOKENPAK_FOOTER_ITEMS``, the variable ``TOKENPAK_FOOTER_PRESET``,
the ``items`` of the client, its ``preset``, the ``items`` of the file, its ``preset``,
and then the preset ``balanced``.

A redraw never fails and never writes because of this file: what it cannot use, it
ignores. A change through :func:`edit_config` refuses a file that it does not understand.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from tokenpak import _paths
from tokenpak.status._footer_engine import ALERT, ALWAYS, WIDGET_REGISTRY, FooterLayout

__all__: list[str] = []

FILE_NAME = "footer.json"
SCHEMA_VERSION = 1
ITEMS_ENV = "TOKENPAK_FOOTER_ITEMS"
PRESET_ENV = "TOKENPAK_FOOTER_PRESET"
DEFAULT_PRESET = "balanced"
#: In ``rows``, the place for every widget that no row names.
REST = "@default"

_MAX_BYTES = 64 * 1024
_LOCK_SECONDS = 2.0

PRESETS: dict[str, tuple[str, ...]] = {
    "minimal": ("context", "cache-ttl", "session-cost", "guard", "proxy-status"),
    "balanced": (
        "brand",
        "session-id",
        "context",
        "cache-hit",
        "cache-ttl",
        "session-cost",
        "guard",
        "daily-budget",
        "advisory",
        "rate-5h",
        "proxy-status",
    ),
    "economics": (
        "brand",
        "session-cost",
        "proxy-cost",
        "burn-rate",
        "runway",
        "forecast",
        "cache-hit",
        "cache-ttl",
        "cache-saved",
        "guard",
        "daily-budget",
        "advisory",
        "rate-5h",
        "rate-7d",
        "rate-other",
        "request-health",
        "proxy-status",
    ),
    # The badge changes how the cache and the money show. It comes into the presets
    # together with that change.
    "all": tuple(widget for widget in WIDGET_REGISTRY if widget != "connection"),
}

#: One name for several widgets.
GROUPS: dict[str, tuple[str, ...]] = {"rate-limits": ("rate-5h", "rate-7d", "rate-other")}

#: The names of a client in ``clients``, the usual one first. `tokenpak gemini` starts
#: Antigravity, and that is the program with this footer.
_CLIENT_NAMES: dict[str, tuple[str, ...]] = {"antigravity": ("antigravity", "gemini", "agy")}


class FooterConfigError(ValueError):
    """``footer.json`` cannot be changed. The message has no content of the file."""


def canonical_client(name: str) -> str:
    """``antigravity`` for each of its names, any other name in lower case."""
    name = name.strip().lower()
    return next((known for known, names in _CLIENT_NAMES.items() if name in names), name)


def config_path() -> Path | None:
    """The file that counts now, or ``None``."""
    return _paths.resolve_existing(FILE_NAME)


# -- Reading ------------------------------------------------------------------


def _load(path: Path) -> bytes:
    # Opening a pipe would wait for its other end.
    if not stat.S_ISREG(path.stat().st_mode):
        raise FooterConfigError(f"{FILE_NAME} is not a regular file")
    with path.open("rb") as handle:
        return handle.read(_MAX_BYTES + 1)


def _parse(raw: bytes) -> dict[str, Any]:
    """The document, or an error that says what is wrong with it."""
    if len(raw) > _MAX_BYTES:
        raise FooterConfigError(f"{FILE_NAME} is larger than {_MAX_BYTES // 1024} KiB")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise FooterConfigError(f"{FILE_NAME} is not valid JSON") from None
    if not isinstance(data, dict):
        raise FooterConfigError(f"{FILE_NAME} must contain a JSON object")
    version = data.get("schema_version", SCHEMA_VERSION)
    if type(version) is not int or version != SCHEMA_VERSION:
        raise FooterConfigError(f"{FILE_NAME} has a schema_version that this TokenPak cannot read")
    return data


_cache: tuple[tuple[str, int, int], dict[str, Any]] | None = None


def read_config() -> dict[str, Any]:
    """The document for a redraw, ``{}`` when there is none to use. Do not change it."""
    global _cache
    try:
        path = config_path()
        if path is None:
            return {}
        info = path.stat()
    except (OSError, RuntimeError):  # RuntimeError: this user has no home folder.
        return {}
    key = (str(path), info.st_mtime_ns, info.st_size)
    if _cache is not None and _cache[0] == key:
        return _cache[1]
    try:
        data = _parse(_load(path))
    except OSError:
        return {}  # Perhaps only now. The next redraw tries again.
    except FooterConfigError:
        data = {}
    _cache = (key, data)
    return data


def _widget_ids(value: object) -> tuple[str, ...] | None:
    """The known IDs of a list, each once. ``None`` for a list that says nothing usable."""
    if not isinstance(value, list):
        return None
    found: dict[str, None] = {}
    for entry in value:
        name = entry.strip().lower() if isinstance(entry, str) else ""
        found.update(dict.fromkeys(i for i in GROUPS.get(name, (name,)) if i in WIDGET_REGISTRY))
    return tuple(found) if found or not value else None


def _preset(value: object) -> tuple[str, ...] | None:
    return PRESETS.get(value.strip().lower()) if isinstance(value, str) else None


def _modes(value: object) -> dict[str, str]:
    found: dict[str, str] = {}
    for name, mode in value.items() if isinstance(value, Mapping) else ():
        for item in GROUPS.get(name, (name,)):
            widget = WIDGET_REGISTRY.get(item)
            if widget and (mode == ALWAYS or (mode == ALERT and widget.can_alert)):
                found[item] = mode
    return found


def _project(items: tuple[str, ...], rows: object) -> tuple[tuple[str, ...], ...]:
    """Put the widgets that are on into rows. A row cannot switch a widget on.

    Widgets that no row names go to the first ``@default``, or into a last row.
    """
    if not isinstance(rows, list):
        return (items,)
    open_items = dict.fromkeys(items)
    result: list[list[str]] = []
    rest: tuple[int, int] | None = None
    for row in rows:
        names: list[str] = []
        for entry in row if isinstance(row, list) else ():
            if entry == REST and rest is None:
                rest = (len(result), len(names))
            for item in _widget_ids([entry]) or ():
                if item in open_items:
                    del open_items[item]
                    names.append(item)
        result.append(names)
    if rest is None:
        rest = (len(result), 0)
        result.append([])
    result[rest[0]][rest[1] : rest[1]] = open_items
    return tuple(tuple(row) for row in result if row)


def resolve_layout(client: str, environ: Mapping[str, str] | None = None) -> FooterLayout:
    """The widgets for one client. Variables count at once, the file after each change."""
    env = os.environ if environ is None else environ
    client = canonical_client(client)
    data = read_config()
    clients = data.get("clients")
    tables = [("", data)]
    for name in reversed(_CLIENT_NAMES.get(client, (client,))):
        table = clients.get(name) if isinstance(clients, Mapping) else None
        if isinstance(table, Mapping):
            tables.insert(0, (f"clients.{name}.", dict(table)))

    names = [name.strip() for name in env.get(ITEMS_ENV, "").split(",") if name.strip()]
    nothing = [name.lower() for name in names] == ["none"]
    choices = [
        (ITEMS_ENV, _widget_ids([] if nothing else names) if names else None),
        (PRESET_ENV, _preset(env.get(PRESET_ENV))),
    ]
    for where, table in tables:
        choices.append((f"{where}items", _widget_ids(table.get("items"))))
        choices.append((f"{where}preset", _preset(table.get("preset"))))
    choices.append(("default", PRESETS[DEFAULT_PRESET]))
    source, items = next((where, found) for where, found in choices if found is not None)

    modes: dict[str, str] = {}
    rows: object = None
    for _, table in reversed(tables):
        modes.update(_modes(table.get("modes")))
        rows = table.get("rows", rows)
    return FooterLayout(_project(items or (), rows), modes, source)


# -- Writing ------------------------------------------------------------------


def replace_text(path: Path, text: str, *, wait: float = 0.0, sync: bool = False) -> None:
    """Replace a small file at once, so that a reader finds the old or the new one.

    *wait* is for Windows, where nobody can replace a file that a reader has open.
    """
    temp = path.with_name(f".{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        # Not `tempfile`: on Windows it tries for ever in a folder that refuses new files.
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(text.encode("utf-8"))
            if sync:
                handle.flush()
                os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(temp, stat.S_IMODE(path.stat().st_mode))
        deadline = time.monotonic() + wait
        while True:
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        with contextlib.suppress(OSError):
            os.chmod(temp, 0o600)  # Windows does not delete a read-only file.
            temp.unlink()


@contextlib.contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """One change at a time. The lock ends with the process that has it."""
    with (folder / f".{FILE_NAME}.lock").open("a+b") as lock:
        deadline = time.monotonic() + _LOCK_SECONDS
        while True:
            try:
                if os.name == "nt":
                    windows = importlib.import_module("msvcrt")
                    lock.seek(0)
                    windows.locking(lock.fileno(), windows.LK_NBLCK, 1)
                else:
                    posix = importlib.import_module("fcntl")
                    posix.flock(lock, posix.LOCK_EX | posix.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise FooterConfigError(f"{FILE_NAME} is busy. Try again.") from None
                time.sleep(0.025)
        yield


def _check(data: Mapping[str, Any]) -> None:
    """Refuse a document of which a redraw would ignore a part."""

    def fail(where: str, problem: str) -> None:
        raise FooterConfigError(f"{FILE_NAME}: {where} {problem}")

    def ids(where: str, value: object, extra: tuple[str, ...] = ()) -> None:
        if not isinstance(value, list):
            fail(where, "must be a list")
        for name in value if isinstance(value, list) else ():
            if not isinstance(name, str) or not (
                name in WIDGET_REGISTRY or name in GROUPS or name in extra
            ):
                fail(where, "has an unknown widget")

    clients = data.get("clients", {})
    if not isinstance(clients, Mapping):
        fail("clients", "must be an object")
    if any(name != name.strip().lower() for name in clients):
        fail("clients", "must have names in lower case")
    tables = {"": data, **{f"clients.{name}.": table for name, table in clients.items()}}
    for where, table in tables.items():
        if not isinstance(table, Mapping):
            fail(where.rstrip("."), "must be an object")
        if "items" in table:
            ids(f"{where}items", table["items"])
        if "preset" in table and table["preset"] not in tuple(PRESETS):
            fail(f"{where}preset", f"must be one of {', '.join(PRESETS)}")
        modes = table.get("modes", {})
        if not isinstance(modes, Mapping):
            fail(f"{where}modes", "must be an object")
        for name, mode in modes.items():
            ids(f"{where}modes", [name])
            if set(_modes({name: mode})) != set(GROUPS.get(name, (name,))):
                fail(f"{where}modes.{name}", "cannot have this mode")
        rows = table.get("rows", [])
        if not isinstance(rows, list):
            fail(f"{where}rows", "must be a list of rows")
        for row in rows:
            ids(f"{where}rows", row, (REST,))
        if sum(row.count(REST) for row in rows) > 1:
            fail(f"{where}rows", f"can have only one {REST}")


def edit_config(change: Callable[[dict[str, Any]], None]) -> Path:
    """Let *change* edit the document, check it, and write it. Return its path.

    The file stays as it was when it cannot be read, when the new document is not
    valid, and when it cannot be written; each gives a :class:`FooterConfigError`.
    """
    global _cache
    try:
        home = _paths.ensure_home()
        with _locked(home):
            found = config_path()
            try:
                data = _parse(_load(found)) if found is not None else {}
            except OSError as exc:
                raise FooterConfigError(
                    f"{FILE_NAME} cannot be read ({type(exc).__name__})"
                ) from None
            data.setdefault("schema_version", SCHEMA_VERSION)
            change(data)
            _check(data)
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            _parse(text.encode("utf-8", "surrogatepass"))
            # A redraw takes the file of the first home, so an old one there must not stay.
            homes = {home, found.parent} if found is not None else {home}
            folder = next(folder for folder in _paths.read_candidates() if folder in homes)
            # A link, for example into a folder with the user's settings, stays a link.
            target = (folder / FILE_NAME).resolve()
            replace_text(target, text, wait=1.0, sync=True)
            _cache = None
            return target
    except (OSError, RuntimeError) as exc:
        raise FooterConfigError(f"{FILE_NAME} cannot be written ({type(exc).__name__})") from None
