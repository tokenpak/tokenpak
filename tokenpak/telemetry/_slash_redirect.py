# SPDX-License-Identifier: Apache-2.0
"""No secret in the redirect that the router sends for a missing or an extra slash.

The router answers ``/dashboard/audit/?model=...`` with the address of ``/dashboard/audit``
and the complete query. The browser keeps it, and so does each log of the headers.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qsl, unquote_plus

from tokenpak.security.retention_policy import _redact_export_text

_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]
_App = Callable[[MutableMapping[str, Any], _Receive, _Send], Awaitable[None]]


#: The slashes at the end of a path that is still encoded.
_LAST_SLASHES = re.compile(rb"(?:/|%2[Ff])+\Z")


def _has_secret(scope: MutableMapping[str, Any]) -> bool:
    """Whether a page would show the address of this request in another form."""
    query = scope.get("query_string", b"").decode("latin-1")
    texts = [scope["path"], unquote_plus(query)]  # The server decoded the path already.
    for pair in parse_qsl(query, keep_blank_values=True):
        texts += pair
    return any(_redact_export_text(text) != text for text in texts)


class _NoSecretInSlashRedirect:
    """ASGI middleware. Such an address gets the answer of the right one, without a redirect.

    A page then cleans its address itself. An address without a secret still gets the redirect.
    """

    def __init__(self, app: _App) -> None:
        self.app = app

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: _Receive, send: _Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        seen = dict(scope)
        dropped = False

        async def check(message: _Message) -> None:
            nonlocal dropped
            if message["type"] == "http.response.start" and message["status"] == 307:
                # Without an endpoint, the answer is from the router itself: nothing ran yet.
                dropped = "endpoint" not in seen and _has_secret(scope)
            if not dropped:
                await send(message)

        await self.app(seen, receive, check)
        if dropped:
            # As the router does it: without the slashes at the end, or with one more.
            path, raw = scope["path"], scope.get("raw_path")
            right = {**scope, "path": path.rstrip("/") if path.endswith("/") else path + "/"}
            if raw is not None:
                right["raw_path"] = (
                    _LAST_SLASHES.sub(b"", raw) if path.endswith("/") else raw + b"/"
                )
            await self.app(right, receive, send)
