# SPDX-License-Identifier: Apache-2.0
"""Checks that the HTTP servers outside the proxy make before they answer.

These servers show and change the data of one user. A web page can send requests to
this computer, also under a name of its own (DNS rebinding), and other computers can
send requests when a server listens on more than loopback. The rules follow those of
the proxy:

- ``Host`` must be an IP address, ``localhost``, a name of this computer or a name in
  ``TOKENPAK_ALLOWED_HOSTS``.
- ``Origin`` must be the server itself or be listed in ``TOKENPAK_PROXY_CORS_ORIGINS``.
- A client on another computer must send ``TOKENPAK_PROXY_AUTH_TOKEN`` as a Bearer
  token. ``TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST`` refuses such clients altogether.
- A body has at most 32 MiB.
"""

from __future__ import annotations

import asyncio
import functools
import hmac
import ipaddress
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from tokenpak.core import _machine_name

_MAX_BODY_BYTES = 32 * 1024 * 1024
_MAX_DROPPED_BYTES = 2 * _MAX_BODY_BYTES
_DROP_SECONDS = 5.0

_TOKEN_ENV = "TOKENPAK_PROXY_AUTH_TOKEN"
_LOCAL_ONLY_ENV = "TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST"
_HOSTS_ENV = "TOKENPAK_ALLOWED_HOSTS"
_ORIGINS_ENV = "TOKENPAK_PROXY_CORS_ORIGINS"
_OFF = frozenset({"", "0", "false", "no", "off"})

_Scope = MutableMapping[str, Any]
_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]
_App = Callable[[_Scope, _Receive, _Send], Awaitable[None]]


class _Refusal(NamedTuple):
    status: int
    code: str
    message: str

    def body(self) -> bytes:
        return json.dumps({"error": {"type": self.code, "message": self.message}}).encode()


_TOO_LARGE = _Refusal(413, "request_too_large", "the request body is larger than 32 MiB")


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_loopback(client: str) -> bool:
    address = _address(client)
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    return address is not None and address.is_loopback


def _host_name(value: str) -> str:
    """The lower-case name of ``name[:port]``, or "" when the value is not of that form."""
    try:
        parts = urlsplit(f"//{value}")
        _ = parts.port  # It must be a number.
        if parts.netloc != value or "@" in value or any(map(str.isspace, value)):
            return ""
        return (parts.hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_name_of_this_computer(name: str, wait: bool) -> bool:
    """Only a name that is not the host name asks the resolver."""
    names = _machine_name._names
    return name == names.short().lower().rstrip(".") or (
        name == names.full(wait=wait, asked=name).lower().rstrip(".")
    )


def _is_trusted_host(value: str, own_name: str, wait: bool) -> bool:
    name = _host_name(value)
    if not name:
        return False
    if _address(name) is not None or name == "localhost" or name.endswith(".localhost"):
        return True
    if name == own_name:
        return True
    for entry in os.environ.get(_HOSTS_ENV, "").lower().replace(",", " ").split():
        allowed = _host_name(entry.partition("://")[2].partition("/")[0] or entry.lstrip("."))
        if name == allowed or (allowed and entry.startswith(".") and name.endswith(f".{allowed}")):
            return True
    return _is_name_of_this_computer(name, wait)


def _is_trusted_origin(origin: str, host: str) -> bool:
    if origin.lower() in (f"http://{host.lower()}", f"https://{host.lower()}"):
        return True
    allowed = os.environ.get(_ORIGINS_ENV, "").split(",")
    return origin not in ("", "null", "*") and origin in map(str.strip, allowed)


def _refusal(
    headers: Iterable[tuple[bytes, bytes]],
    client: str,
    *,
    own_name: str = "",
    in_process: bool = False,
    wait: bool = True,
) -> _Refusal | None:
    """Return why a request must be refused, or None.

    ``own_name`` is the name of the server in a request that came through no socket.
    With ``wait``, an unknown ``Host`` can wait for the full name of this computer.
    """
    found: dict[bytes, list[str]] = {}
    for name, text in headers:
        found.setdefault(name.lower(), []).append(text.decode("latin-1").strip())

    hosts = found.get(b"host", [])
    if len(hosts) != 1 or not _is_trusted_host(hosts[0], own_name, wait):
        return _Refusal(
            403,
            "forbidden_host",
            f"Host must be an IP address, localhost or a name in {_HOSTS_ENV}",
        )
    origins = found.get(b"origin", [])
    if origins and not (len(origins) == 1 and _is_trusted_origin(origins[0], hosts[0])):
        return _Refusal(403, "forbidden_origin", "cross-origin requests are refused")

    if in_process or _is_loopback(client):
        return None
    if os.environ.get(_LOCAL_ONLY_ENV, "").strip().lower() not in _OFF:
        return _Refusal(403, "forbidden", f"non-localhost access is disabled by {_LOCAL_ONLY_ENV}")
    token = os.environ.get(_TOKEN_ENV, "").strip()
    if not token:
        return _Refusal(403, "forbidden", f"non-localhost access requires {_TOKEN_ENV}")
    given = found.get(b"authorization", [])
    scheme, _, value = given[0].partition(" ") if len(given) == 1 else ("", "", "")
    expected = token.encode("utf-8", "surrogateescape")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        value.strip().encode("latin-1"), expected
    ):
        return _Refusal(401, "unauthorized", "invalid or missing proxy auth token")
    return None


def _client_headers(url: str) -> dict[str, str]:
    """The token for a request of TokenPak to one of these servers on another computer."""
    token = os.environ.get(_TOKEN_ENV, "").strip()
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return {}
    if not token or host == "localhost" or _is_loopback(host):
        return {}
    return {"Authorization": f"Bearer {token}"}


def _file_name_part(text: str) -> str:
    """*text* in a form that can stand in the file name of a ``Content-Disposition`` header."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:100]


def _declared_length(headers: Iterable[tuple[bytes, bytes]]) -> int:
    for name, value in headers:
        if name.lower() == b"content-length" and value.strip().isdigit():
            return int(value.strip()[:20])
    return 0


class _LocalHttpGuard:
    """ASGI middleware with the checks of this module, for all routes of an application.

    Add it with ``app.add_middleware(_LocalHttpGuard)``. Routers and folders that the
    application gets later are behind it too.
    """

    def __init__(self, app: _App) -> None:
        self.app = app

    async def __call__(self, scope: _Scope, receive: _Receive, send: _Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = str((scope.get("client") or ("",))[0])
        server = str((scope.get("server") or ("",))[0])
        # A test client calls the application without a socket. A server that listens on
        # a port has the address of its socket here, which no header can change.
        in_process = bool(server and client) and not (_address(server) or _address(client))
        check = functools.partial(
            _refusal,
            scope["headers"],
            client,
            own_name="" if _address(server) else server.lower(),
            in_process=in_process,
        )
        refused = check(wait=False)
        if refused is not None and refused.code == "forbidden_host":
            # The check can wait for the name of this computer. Here that would stop
            # all requests of the server.
            refused = await asyncio.to_thread(check)
        if scope["type"] == "websocket":
            if refused is None:
                await self.app(scope, receive, send)
            else:
                await receive()
                await send({"type": "websocket.close", "code": 1008})
            return
        if refused is None and _declared_length(scope["headers"]) > _MAX_BODY_BYTES:
            refused = _TOO_LARGE
        body = bytearray()
        message: _Message = {"more_body": True}
        while refused is None and message.get("more_body", False):
            message = await receive()
            body += message.get("body", b"")
            if len(body) > _MAX_BODY_BYTES:
                refused = _TOO_LARGE
        if refused is not None:
            await _answer(refused, scope, receive if message.get("more_body") else None, send)
            return
        # One message, because a body can come in millions of pieces.
        gone = message["type"] != "http.request"
        waiting = [{"type": "http.request", "body": bytes(body), "more_body": gone}]
        if gone:
            waiting.append(dict(message))

        async def replay() -> _Message:
            return waiting.pop(0) if waiting else await receive()

        await self.app(scope, replay, send)


async def _answer(refused: _Refusal, scope: _Scope, receive: _Receive | None, send: _Send) -> None:
    """Send the refusal. *receive* gives the rest of the body, if there is one."""
    body = refused.body()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"connection", b"close"),
    ]
    if refused.status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": refused.status, "headers": headers})
    if scope["method"] != "HEAD":
        await send({"type": "http.response.body", "body": body, "more_body": True})
    if receive is not None:
        await _drop_body(receive)
    await send({"type": "http.response.body", "body": b""})


async def _drop_body(receive: _Receive) -> None:
    """Read the rest of a refused body, up to a limit.

    Many clients send the whole body before they read the answer. They would lose the
    answer when the server closes a connection with unread data.
    """
    size = 0
    end = time.monotonic() + _DROP_SECONDS
    while size <= _MAX_DROPPED_BYTES and (left := end - time.monotonic()) > 0:
        try:
            message = await asyncio.wait_for(receive(), left)
        except asyncio.TimeoutError:
            return
        size += len(message.get("body", b""))
        if not message.get("more_body", False):
            return
