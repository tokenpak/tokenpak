# SPDX-License-Identifier: Apache-2.0
"""One parsed copy of a request body for all the code that reads one request.

The router, the checks of the request, Spend Guard, the cache watch and the
ledger each need a few fields of the body. For a long conversation one parse
takes several milliseconds, and the proxy used to parse the same body about 19
times before it sent the request.

Between the start and the end of :func:`shared`, :func:`read` parses a body once
for each thread and gives every caller the same object. **A caller must not change
that object.** Code that changes it uses ``json.loads``. Outside :func:`shared`,
:func:`read` parses the body each time, like ``json.loads``.
"""

from __future__ import annotations

__all__: list[str] = []

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

# The body of the client, the body without a directive, and one more change.
_MOST = 3


class _Kept(threading.local):
    # (body, value, the body is UTF-8 without a byte order mark), or None outside shared().
    bodies: list[tuple[bytes, Any, bool]] | None = None


_kept = _Kept()


@contextmanager
def shared() -> Iterator[None]:
    """Parse each body once in this thread until the end of the block."""
    before, _kept.bodies = _kept.bodies, []
    try:
        yield
    finally:
        forget()
        _kept.bodies = before


def forget() -> None:
    """Free the parsed bodies. The next reader parses its body again."""
    if _kept.bodies:
        _kept.bodies.clear()


def read(body: bytes, errors: str | None = None) -> Any:
    """``json.loads(body)``, or ``json.loads(body.decode("utf-8", errors))`` with ``errors``.

    The value is shared: do not change it. A body that cannot be parsed raises
    the same errors as ``json.loads``, each time.
    """
    bodies = _kept.bodies
    if bodies is None or type(body) is not bytes:
        return json.loads(body if errors is None else body.decode("utf-8", errors))
    for known, value, plain in bodies:
        if known == body and (plain or errors is None):
            return value
    if errors is not None and not _is_plain(body):
        # The two ways to decode give different texts here.
        return json.loads(body.decode("utf-8", errors))
    value = json.loads(body)
    bodies.append((body, value, errors is not None or _is_plain(body)))
    del bodies[:-_MOST]
    return value


def encoding(body: bytes) -> str:
    """How to decode the body to the text that ``json.loads`` reads.

    UTF-16 or UTF-32 when ``json.loads`` reads an object or a list as that, else UTF-8. With
    a byte order mark at the start it is ``utf-8-sig``: the text of a body with the mark in
    it is not JSON.
    """
    found = json.detect_encoding(body)
    if not found.startswith("utf-8"):
        try:
            if not isinstance(json.loads(body), (dict, list)):
                return "utf-8"
        except (ValueError, RecursionError):
            return "utf-8"
    return found


def _is_plain(body: bytes) -> bool:
    """Whether each way to decode the body gives the same text."""
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return json.detect_encoding(body) == "utf-8"
