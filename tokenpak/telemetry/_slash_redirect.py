# SPDX-License-Identifier: Apache-2.0
"""No secret in the redirect that the router sends for a missing or an extra slash.

The router answers ``/dashboard/audit/?model=...`` with the address of ``/dashboard/audit``
and the complete query. The browser keeps it, and so does each log of the headers.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

from tokenpak.security.retention_policy import _redact_export_text

_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]
_App = Callable[[MutableMapping[str, Any], _Receive, _Send], Awaitable[None]]


def _has_secret(address: str) -> bool:
    texts = [unquote_plus(address)]
    for pair in parse_qsl(urlsplit(address).query, keep_blank_values=True):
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
        path = ""

        async def check(message: _Message) -> None:
            nonlocal path
            if message["type"] == "http.response.start" and message["status"] == 307:
                address = dict(message["headers"]).get(b"location", b"").decode("latin-1")
                target = unquote(urlsplit(address).path)
                same = target != scope["path"] and target.rstrip("/") == scope["path"].rstrip("/")
                if same and _has_secret(address):
                    path = target
            if not path:
                await send(message)

        await self.app(dict(scope), receive, check)
        if path:
            right = {**scope, "path": path, "raw_path": path.encode("utf-8")}
            await self.app(right, receive, send)
