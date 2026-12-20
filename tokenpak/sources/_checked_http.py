# SPDX-License-Identifier: Apache-2.0
"""HTTP requests that reach only public addresses.

The URL can come from a prompt or from another web page. It must not lead to
this computer, its network or the metadata service of a cloud. So each request
and each redirect goes through :func:`_urlopen_checked`. It checks the address
to which the connection really goes, because a name can have another address a
moment after a first check.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import threading
import urllib.parse
import urllib.request
from functools import partial
from http.client import HTTPMessage, HTTPResponse
from types import TracebackType
from typing import IO, Any, cast

from .base_source import SourceFetchError

_MAX_BODY_BYTES = 10 * 1024 * 1024
_MAX_SECONDS = 60.0  # For one page, with its redirects
_MAX_REDIRECTS = 10
_CHUNK_BYTES = 64 * 1024
# Addresses of cloud providers for their own computers. Python calls them public,
# the first one only in some versions.
_CLOUD_NETWORKS = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "168.63.129.16/32")))


class _BlockedURLError(SourceFetchError):
    """The URL leads to a place that no adapter may reach."""


def _is_public(address: str) -> bool:
    """Whether *address* is an IP address on the public internet."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    inner: list[ipaddress.IPv4Address | None] = []
    if isinstance(ip, ipaddress.IPv6Address):
        # These forms carry an IPv4 address, and a gateway sends the packets there.
        inner = [ip.ipv4_mapped, ip.sixtofour, *(ip.teredo or ())]
    return all(
        # is_global is False for private, loopback, link-local and shared
        # (100.64.0.0/10) addresses, but True for multicast and for fec0::/10.
        each.is_global
        and not each.is_multicast
        and not each.is_reserved
        and not getattr(each, "is_site_local", False)
        and not any(each in network for network in _CLOUD_NETWORKS)
        for each in [ip, *inner]
        if each is not None
    )


def _is_blocked_address(address: str) -> bool:
    """Whether *address* is an IP address that is not public. False for a name."""
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return not _is_public(address)


def _public_addresses(host: str, port: int | None) -> list[str]:
    """The addresses of *host*. Refuses a host that has one that is not public."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise SourceFetchError(f"Cannot resolve the URL host {host}: {exc}") from exc
    addresses = list(dict.fromkeys(str(info[4][0]) for info in found))
    if not addresses:
        raise SourceFetchError(f"Cannot resolve the URL host {host}")
    if not all(map(_is_public, addresses)):
        raise _BlockedURLError(f"Blocked local or private URL host: {host}")
    return addresses


def _validate_url_safe(url: str) -> None:
    """Refuse a URL that is not http(s), or whose host is unknown or not public."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname
    except ValueError as exc:
        raise _BlockedURLError(f"Invalid URL: {exc}") from exc
    if parsed.scheme not in {"http", "https"}:
        raise _BlockedURLError(f"Unsupported URL scheme: {parsed.scheme or '<missing>'}")
    if not host:
        raise _BlockedURLError("URL host is required")
    sent = url.strip().split("#", 1)[0]  # What comes after it stays on this computer.
    if (
        set(parsed.netloc) & set("@\\%")
        or re.search(r"[\x00-\x20\x7f]", sent)
        or ("[" in parsed.netloc and not re.fullmatch(r"\[[^][]*\](:\d*)?", parsed.netloc))
    ):
        # urllib decodes `%5B` and keeps a tab, which urlparse removes. Other programs
        # end the host at a backslash. So a proxy could get another host than the one
        # that this function looks at.
        raise _BlockedURLError(f"Blocked URL with a user name, an escape or a space: {host}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise _BlockedURLError("Invalid URL port") from exc
    if host.lower() == "localhost" or _is_blocked_address(host):
        raise _BlockedURLError(f"Blocked local or private URL host: {host}")
    _public_addresses(host, port)


def _connect_public(
    address: tuple[str, int],
    timeout: float | None = None,
    source_address: tuple[str, int] | None = None,
    *,
    deadline: _Deadline,
) -> socket.socket:
    """``socket.create_connection`` for a public host only."""
    host, port = address
    error: OSError | None = None
    for public in _public_addresses(host, port):
        deadline.check()  # A name can have hundreds of addresses that do not answer.
        try:
            return socket.create_connection((public, port), timeout, source_address)
        except OSError as exc:
            error = exc
    raise error or OSError(f"No address for {host}")


class _Deadline:
    """Ends the connections of one page when its time is over.

    The timeout of a socket is for one wait. A server that sends one byte from
    time to time could hold a request for days, also in a header line.
    """

    def __init__(self) -> None:
        self.over = False
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(_MAX_SECONDS, self._end)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, sock: socket.socket) -> None:
        self._sockets.append(sock)
        if self.over:
            self._end()

    def _end(self) -> None:
        self.over = True
        for sock in self._sockets:
            try:
                # Not the method of an SSL socket, which another thread is reading.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass  # It is closed.

    def check(self) -> None:
        if self.over:
            raise SourceFetchError(f"The answer took longer than {_MAX_SECONDS:.0f} s")

    def cancel(self) -> None:
        self._timer.cancel()


class _WatchedHTTPConnection(http.client.HTTPConnection):
    """A connection that the deadline can end, to a public host or to a proxy."""

    def __init__(self, *args: Any, deadline: _Deadline, checked: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        if checked:
            # The connection asks this for its socket. The host name of the URL
            # stays the one that TLS and the Host header use.
            self._create_connection = partial(_connect_public, deadline=deadline)

    def connect(self) -> None:
        super().connect()
        self._deadline.watch(self.sock)


class _WatchedHTTPSConnection(_WatchedHTTPConnection, http.client.HTTPSConnection):
    pass


class _CheckedHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Opens each connection of one page."""

    def __init__(self, deadline: _Deadline) -> None:
        super().__init__()
        self._deadline = deadline

    def _open(
        self, kind: type[_WatchedHTTPConnection], req: urllib.request.Request, **more: Any
    ) -> HTTPResponse:
        # The proxy that the user has set (``HTTPS_PROXY``) can be in the private
        # network. It looks up the host on its own.
        proxy = req.has_proxy() or bool(getattr(req, "_tunnel_host", None))
        connection = partial(kind, deadline=self._deadline, checked=not proxy, **more)
        return self.do_open(cast(Any, connection), req)

    def http_open(self, req: urllib.request.Request) -> HTTPResponse:
        return self._open(_WatchedHTTPConnection, req)

    def https_open(self, req: urllib.request.Request) -> HTTPResponse:
        # One context for all connections. Without it, each connection makes its own.
        return self._open(_WatchedHTTPSConnection, req, context=getattr(self, "_context", None))


def _with_ascii_host(url: str) -> str:
    """*url* of a redirect with a host such as `münchen.example` in its `xn--` form.

    urllib gives the host as `m%C3%BCnchen.example`, which no name server knows.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        netloc = urllib.parse.unquote(parts.netloc)
        if netloc.isascii():
            return url
        return parts._replace(netloc=netloc.encode("idna").decode("ascii")).geturl()
    except ValueError as exc:
        raise _BlockedURLError(f"Invalid URL: {exc}") from exc


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate redirect targets before urllib follows them."""

    max_redirections = _MAX_REDIRECTS
    max_repeats = 1  # A page that leads to itself again does so each time.

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        newurl = _with_ascii_host(newurl)
        _validate_url_safe(newurl)
        following = super().redirect_request(req, fp, code, msg, headers, newurl)
        fp.close()  # urllib would read the whole body, of any length, before it goes on.
        return following


class _CheckedResponse:
    """An answer whose body has a limit in size and in time."""

    def __init__(self, response: HTTPResponse, deadline: _Deadline) -> None:
        self._response = response
        self._deadline = deadline
        self.headers = response.headers

    def read(self) -> bytes:
        """The whole body. Refuses one that is too long, cut or too slow."""
        parts: list[bytes] = []
        size = 0
        try:
            while part := self._response.read1(_CHUNK_BYTES):
                parts.append(part)
                size += len(part)
                if size > _MAX_BODY_BYTES:
                    raise SourceFetchError(f"The answer is longer than {_MAX_BODY_BYTES} bytes")
        except (OSError, http.client.HTTPException, ValueError):
            self._deadline.check()
            raise
        self._deadline.check()  # The end of the connection can look like the end of the body.
        if self._response.length:  # read1() does not report a body that stops early.
            raise http.client.IncompleteRead(b"".join(parts), self._response.length)
        return b"".join(parts)

    def getcode(self) -> int:
        return self._response.status

    def __enter__(self) -> _CheckedResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._deadline.cancel()
        self._response.close()


def _urlopen_checked(req: urllib.request.Request, timeout: int) -> _CheckedResponse:
    """``urllib.request.urlopen`` for public hosts, with a limit for the body."""
    _validate_url_safe(req.full_url)
    deadline = _Deadline()
    opener = urllib.request.build_opener(_SafeRedirectHandler, _CheckedHandler(deadline))
    try:
        response = cast(HTTPResponse, opener.open(req, timeout=timeout))
        deadline.check()  # The end of the connection can look like the end of the headers.
    except BaseException as exc:
        deadline.cancel()
        if isinstance(exc, (OSError, http.client.HTTPException)):
            deadline.check()
        raise
    return _CheckedResponse(response, deadline)
