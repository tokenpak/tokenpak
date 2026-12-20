# SPDX-License-Identifier: Apache-2.0
"""The URL adapter reaches only public addresses, in each step of a request.

The tests use the real HTTP client. Names and addresses are made up: a small
name table stands for the name server, and the "public" addresses lead to a
server in this process. A connection to any other address fails the test.
"""

from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tokenpak.sources import _checked_http as transport
from tokenpak.sources.base_source import SourceFetchError
from tokenpak.sources.url_adapter import URLAdapter, _check_robots, _urlopen_checked

PUBLIC = "93.184.216.34"
NAMES = {
    "site.test": [PUBLIC],
    "other.test": ["2606:2800:220:1::1"],
    "two.test": ["93.184.216.35", PUBLIC],
    "mixed.test": [PUBLIC, "10.0.0.5"],
    "shared.test": ["100.64.0.1"],
    "loop.test": ["127.0.0.1"],
    "down.test": ["93.184.216.35"],
}
BLOCKED = ["127.0.0.1", "100.64.0.1", "10.0.0.5", "loop.test", "shared.test", "mixed.test"]


class Site:
    """The answers of the server by path, and what it was asked."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.asked: list[tuple[str, str]] = []
        self.slow = 0.0
        self.endless: dict[str, tuple[bytes, bytes]] = {}

    def redirect(self, path: str, to: str) -> None:
        self.pages[path] = (302, {"Location": to}, b"")

    def page(self, path: str, body: bytes = b"hello", **headers: str) -> None:
        self.pages[path] = (200, {"Content-Type": "text/plain", **headers}, body)


@pytest.fixture
def site(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    state = Site()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.asked.append((self.headers["Host"], self.path))
            if self.path in state.endless:
                start, again = state.endless[self.path]
                self.close_connection = True
                try:
                    self.wfile.write(start)
                    while True:
                        self.wfile.write(again)
                        time.sleep(0.01)
                except OSError:
                    return
            status, headers, body = state.pages.get(self.path, (404, {}, b""))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                for start in range(0, len(body), 65536 if not state.slow else 1):
                    self.wfile.write(body[start : start + (65536 if not state.slow else 1)])
                    time.sleep(state.slow)
            except OSError:
                pass  # The client has seen enough.

        do_HEAD = do_GET

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    state.connected = []
    state.names = dict(NAMES)

    def resolve(host, port, *_args, **_kwargs):
        addresses = state.names.get(host)
        if addresses is None:
            raise socket.gaierror(11001, "getaddrinfo failed")
        return [(0, socket.SOCK_STREAM, 6, "", (address, port or 0)) for address in addresses]

    def connect(address, timeout=None, source_address=None):
        state.connected.append(address[0])
        if address[0] == "93.184.216.35":
            raise ConnectionRefusedError("down")
        assert address[0] in (PUBLIC, "2606:2800:220:1::1"), address
        connection = socket.socket()
        connection.settimeout(timeout)
        connection.connect(server.server_address)
        return connection

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    yield state
    server.shutdown()
    server.server_close()


def get(url: str) -> bytes:
    with _urlopen_checked(urllib.request.Request(url), timeout=5) as answer:
        return answer.read()


def test_a_public_page_is_read(site):
    site.page("/page", b"hello there", ETag='"v1"')
    content, provenance = URLAdapter().ingest("http://site.test/page")
    assert content == "hello there" and provenance.source_version == "v1"
    assert site.asked == [("site.test", "/robots.txt"), ("site.test", "/page")]
    assert URLAdapter().has_changed("http://site.test/page", "v1") is False
    assert URLAdapter().has_changed("http://site.test/page", "v0") is True


def test_a_redirect_between_public_hosts_is_followed(site):
    site.redirect("/old", "http://other.test/new")
    site.page("/new")
    assert get("http://site.test/old") == b"hello"
    assert site.asked[-1] == ("other.test", "/new")


@pytest.mark.parametrize("host", ["münchen.test", "m%C3%BCnchen.test:80", "MÜNCHEN。test"])
def test_a_redirect_to_an_international_host_is_followed(site, host):
    site.names["xn--mnchen-3ya.test"] = [PUBLIC]
    site.redirect("/old", f"http://{host}/new".encode().decode("latin-1"))
    site.page("/new")
    assert get("http://site.test/old") == b"hello"
    assert site.asked[-1][0].startswith("xn--mnchen-3ya.test")


@pytest.mark.parametrize(
    "host",
    [
        "１２７.0.0.1",
        "１２７。０。０。１",
        "ü＠loop.test",
        "ü％41.test",
        "ü..test",
        "%FF.test",
        "[ü]",
    ],
)
def test_a_redirect_to_a_strange_international_host_is_refused(site, host):
    site.redirect("/old", f"http://{host}/new".encode().decode("latin-1"))
    with pytest.raises(SourceFetchError):
        URLAdapter().ingest("http://site.test/old")
    assert set(site.connected) == {PUBLIC}


def test_the_next_address_is_tried_when_one_is_down(site):
    site.page("/page")
    assert get("http://two.test/page") == b"hello"
    assert site.connected == ["93.184.216.35", PUBLIC]
    with pytest.raises(urllib.error.URLError, match="down"):
        get("http://down.test/page")


@pytest.mark.parametrize("host", BLOCKED)
@pytest.mark.parametrize("step", ["first", "redirect", "robots", "head"])
def test_no_step_reaches_an_address_that_is_not_public(site, host, step):
    site.page("/page")
    target = f"http://{host}/private"
    if step == "first":
        with pytest.raises(SourceFetchError, match="Blocked local or private"):
            get(target)
        with pytest.raises(SourceFetchError, match="Blocked local or private"):
            URLAdapter().ingest(target)
        assert site.asked == []
    elif step == "redirect":
        site.redirect("/page", target)
        with pytest.raises(SourceFetchError, match="Blocked local or private"):
            URLAdapter().ingest("http://site.test/page")
    elif step == "robots":
        site.redirect("/robots.txt", target)
        with pytest.raises(SourceFetchError, match="Blocked local or private"):
            URLAdapter().ingest("http://site.test/page")
        assert ("site.test", "/page") not in site.asked
    else:
        site.redirect("/page", target)
        assert URLAdapter().has_changed("http://site.test/page", "v1") is False
    assert set(site.connected) <= {PUBLIC}


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_name_that_gets_another_address_later_is_refused(site, monkeypatch, scheme):
    """The address of the connection counts, not only the one of the first check."""
    answers = iter([[PUBLIC], ["127.0.0.1"]])
    real = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        site.names["turn.test"] = next(answers)
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(SourceFetchError, match="Blocked local or private"):
        get(f"{scheme}://turn.test/page")
    assert site.connected == []


def test_a_host_without_an_address_is_refused(site):
    with pytest.raises(SourceFetchError, match="Cannot resolve the URL host gone.test"):
        URLAdapter().ingest("http://gone.test/page")
    site.redirect("/page", "http://gone.test/")
    with pytest.raises(SourceFetchError, match="Cannot resolve the URL host gone.test"):
        URLAdapter().ingest("http://site.test/page")
    site.names["empty.test"] = []
    with pytest.raises(SourceFetchError, match="Cannot resolve"):
        get("http://empty.test/")


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://site.test/a", "gopher://a/"])
def test_a_redirect_to_another_scheme_is_refused(site, target):
    site.redirect("/page", target)
    with pytest.raises(SourceFetchError):
        URLAdapter().ingest("http://site.test/page")
    with pytest.raises(SourceFetchError, match="Unsupported URL scheme"):
        get(target)


def test_the_number_of_redirects_has_a_limit(site):
    for number in range(30):
        site.redirect(f"/{number}", f"http://site.test/{number + 1}")
    with pytest.raises(urllib.error.HTTPError, match="redirect"):
        get("http://site.test/0")
    assert len(site.asked) == transport._MAX_REDIRECTS + 1


def test_pages_that_lead_to_each_other_are_asked_once_more_at_most(site):
    for number in range(5):
        site.redirect(f"/{number}", f"http://site.test/{(number + 1) % 5}")
    with pytest.raises(urllib.error.HTTPError, match="redirect"):
        get("http://site.test/0")
    assert len(site.asked) == 6


ODD_HOSTS = [
    "%5B::1%5D%3A80%20HTTP%2F1.1%0D%0A%20@site.test",
    "127.0.0.1%3A443@site.test",
    "127.0.0.1\\@site.test",
    "site.test\\.other.test",
    "user:word@site.test",
    "site%2Etest",
]


@pytest.mark.parametrize("host", ODD_HOSTS)
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("proxy", [False, True])
def test_a_host_that_a_proxy_can_read_in_another_way_is_refused(
    site, monkeypatch, host, scheme, proxy
):
    """urllib sends `%5B::1%5D…@site.test` as `[::1]…` to a proxy."""
    if proxy:
        proxies = {name: f"http://{PUBLIC}:80" for name in ("http", "https")}
        monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    with pytest.raises(SourceFetchError, match="user name, an escape"):
        get(f"{scheme}://{host}/page")
    assert site.connected == []
    for path in ("/page", "http://site.test/page"):
        site.redirect(path, f"{scheme}://{host}/page")
    with pytest.raises(SourceFetchError, match="user name, an escape"):
        get("http://site.test/page")
    assert len(site.connected) == 1


@pytest.mark.parametrize("space", ["\t", "\r\n\t", " ", "\x7f"])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_space_in_the_host_does_not_reach_a_proxy(site, monkeypatch, space, scheme):
    """urlparse removes a tab and a line end, but urllib sends them in ``CONNECT``."""
    proxies = {name: f"http://{PUBLIC}:80" for name in ("http", "https")}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)
    site.names["127.0.0.1.site.test"] = [PUBLIC]
    with pytest.raises(SourceFetchError):
        get(f"{scheme}://127.0.0.1{space}.site.test/page")
    assert site.connected == []


@pytest.mark.parametrize("proxy", [False, True])
def test_a_host_before_brackets_is_refused(site, monkeypatch, proxy):
    """Python 3.10 calls the part in the brackets the host, and sends both to a proxy."""
    if proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": f"http://{PUBLIC}:80"})
    address = "2606:2800:220:1::1"
    site.names[address] = [address]
    with pytest.raises(SourceFetchError):
        URLAdapter().ingest(f"https://127.0.0.1[{address}]/page")
    assert site.connected == []


@pytest.mark.parametrize("mark", ["#a b", "#a\tb\n"])
def test_a_space_after_the_mark_is_allowed(site, mark):
    site.page("/page")
    assert get("http://site.test/page" + mark) == b"hello"


def test_a_space_around_the_url_is_allowed(site):
    site.page("/page")
    assert get("  http://site.test/page\n") == b"hello"


@pytest.mark.parametrize("charset", ["idna", "a\x00b", "no-such", "utf-16", ""])
def test_a_page_with_a_strange_charset_is_read(site, charset):
    site.page("/page", b"hello", **{"Content-Type": f"text/plain; charset={charset}"})
    assert URLAdapter().ingest("http://site.test/page")[0]


@pytest.mark.parametrize("declared", [True, False])
def test_a_body_that_is_too_long_is_refused(site, monkeypatch, declared):
    monkeypatch.setattr(transport, "_MAX_BODY_BYTES", 200_000)
    site.page("/fits", b"a" * 200_000)
    assert len(get("http://site.test/fits")) == 200_000
    site.page("/long", b"a" * 5_000_000)
    if not declared:  # The end of the connection is the end of the body.
        site.pages["/long"][1]["Content-Length"] = "unknown"
    with pytest.raises(SourceFetchError, match="longer than 200000 bytes"):
        URLAdapter().ingest("http://site.test/long")


def test_a_body_that_comes_too_slowly_is_refused(site, monkeypatch):
    monkeypatch.setattr(transport, "_MAX_SECONDS", 0.5)
    site.page("/slow", b"a" * 10_000)
    site.slow = 0.05
    start = time.monotonic()
    with pytest.raises(SourceFetchError, match="took longer"):
        get("http://site.test/slow")
    assert time.monotonic() - start < 4


ENDLESS = {
    "header": (b"HTTP/1.1 200 OK\r\nX: ", b"a"),
    "chunk size": (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;", b"a"),
    "trailer": (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n", b"X: a\r\n"),
    "body": (b"HTTP/1.1 200 OK\r\n\r\n", b"a"),
    "status": (b"HTTP/1.1 200 ", b"a"),
}


@pytest.mark.parametrize("name", ENDLESS)
@pytest.mark.parametrize("proxy", [False, True])
def test_no_part_of_an_answer_can_hold_the_request(site, monkeypatch, name, proxy):
    """Each byte comes in time, so the timeout of the socket never ends."""
    monkeypatch.setattr(transport, "_MAX_SECONDS", 0.2)
    if proxy:
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": f"http://{PUBLIC}:80"})
    path = "http://site.test/page" if proxy else "/page"
    site.endless[path] = ENDLESS[name]
    start = time.monotonic()
    with pytest.raises(SourceFetchError, match="took longer"):
        get("http://site.test/page")
    site.redirect("http://site.test/old" if proxy else "/old", "http://site.test/page")
    with pytest.raises(SourceFetchError, match="took longer"):
        get("http://site.test/old")
    assert time.monotonic() - start < 4


def test_the_time_is_over_between_two_steps(site, monkeypatch):
    """A connection that opens too late ends at once."""
    monkeypatch.setattr(transport, "_MAX_SECONDS", 0.2)
    site.endless["/page"] = ENDLESS["body"]
    real = transport._connect_public

    def connect(*args, **kwargs):
        sock = real(*args, **kwargs)
        time.sleep(0.5)
        return sock

    monkeypatch.setattr(transport, "_connect_public", connect)
    with pytest.raises(SourceFetchError, match="took longer"):
        get("http://site.test/page")


def test_a_name_with_many_dead_addresses_cannot_hold_the_request(site, monkeypatch):
    monkeypatch.setattr(transport, "_MAX_SECONDS", 0.3)
    site.names["site.test"] = [f"93.184.215.{last}" for last in range(1, 101)]
    tried = []

    def connect(address, timeout=None, source_address=None):
        tried.append(address)
        time.sleep(0.05)
        raise TimeoutError("no answer")

    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(SourceFetchError, match="took longer"):
        get("http://site.test/page")
    assert 0 < len(tried) < 30


def test_a_body_that_the_deadline_cut_is_not_taken_for_a_whole_one(monkeypatch):
    """On some systems the end of the connection is no error."""
    monkeypatch.setattr(transport, "_MAX_SECONDS", 0.0)
    deadline = transport._Deadline()
    deadline._timer.join()
    cut = SimpleNamespace(read1=lambda size: b"", length=None, headers={})
    with pytest.raises(SourceFetchError, match="took longer"):
        transport._CheckedResponse(cut, deadline).read()


def test_a_request_leaves_no_timer(site):
    site.page("/page")
    site.redirect("/bad", "http://loop.test/")
    get("http://site.test/page")
    for path in ("missing", "bad"):
        with pytest.raises((SourceFetchError, urllib.error.HTTPError)):
            get(f"http://site.test/{path}")
    time.sleep(0.05)
    timers = [each for each in threading.enumerate() if isinstance(each, threading.Timer)]
    assert not [each for each in timers if each.function.__module__ == transport.__name__]


def test_the_body_of_a_redirect_is_not_read(site):
    site.page("/page")
    start = b"HTTP/1.1 302 Found\r\nLocation: /page\r\n\r\n"
    site.endless["/old"] = (start, b"a" * 65536)
    start_time = time.monotonic()
    assert get("http://site.test/old") == b"hello"
    assert time.monotonic() - start_time < 2


def test_a_body_that_stops_early_is_refused(site):
    site.pages["/cut"] = (200, {"Content-Length": "500", "Connection": "close"}, b"half")
    site.page("/robots.txt", b"")
    with pytest.raises(http.client.IncompleteRead) as error:
        get("http://site.test/cut")
    assert error.value.partial == b"half"


@pytest.mark.parametrize(
    "status, allowed", [(404, True), (410, True), (401, False), (403, False), (503, False)]
)
def test_robots_that_is_not_there_allows_the_page(site, status, allowed):
    site.pages["/robots.txt"] = (status, {}, b"")
    assert _check_robots("http://site.test/page") is allowed


@pytest.mark.parametrize(
    "rule", ["Disallow: //[", "Disallow: //[a-z]/x", "Disallow: http://[site]/x", "Crawl-delay: ²"]
)
def test_robots_with_a_rule_that_python_cannot_read_allows_the_page(site, rule):
    site.page("/page")
    for agent in ("*", "other"):
        site.page("/robots.txt", f"User-agent: {agent}\n{rule}\n".encode())
        assert URLAdapter().ingest("http://site.test/page")[0] == "hello"
        assert URLAdapter().has_changed("http://site.test/page", "v1") is True


@pytest.mark.parametrize("start", [b"# gr\xfcn\n", b"\xef\xbb\xbf"])
@pytest.mark.parametrize("agent, allowed", [("*", False), ("TokenPak", False), ("other", True)])
def test_robots_rules_for_this_program(site, start, agent, allowed):
    body = start + f"User-agent: {agent}\nDisallow: /page\n".encode()
    site.page("/robots.txt", body)
    assert _check_robots("http://site.test/page") is allowed


def test_the_limits():
    assert (transport._MAX_BODY_BYTES, transport._MAX_SECONDS) == (10 * 1024 * 1024, 60)
    assert transport._MAX_REDIRECTS == 10


def test_one_wait_has_a_limit(site):
    site.slow = 1.0
    site.page("/page", b"ab")
    request = urllib.request.Request("http://site.test/page")
    with pytest.raises(TimeoutError), _urlopen_checked(request, timeout=0.2) as answer:
        answer.read()


def test_robots_rules_count_after_a_redirect(site):
    site.redirect("/robots.txt", "http://other.test/rules")
    site.page("/rules", b"User-agent: *\nDisallow: /page\n")
    assert _check_robots("http://site.test/page") is False
    assert _check_robots("http://site.test/else") is True
    with pytest.raises(SourceFetchError, match="robots.txt disallows"):
        URLAdapter().ingest("http://site.test/page")


def test_robots_behind_a_host_that_is_down_allows_the_page(site):
    assert _check_robots("http://down.test/page") is True
    assert _check_robots("http://gone.test/page") is True


def test_a_proxy_of_the_user_can_be_in_the_private_network(site, monkeypatch):
    """With HTTP_PROXY the connection goes to that proxy, which looks up the host."""
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": "http://10.0.0.5:3128"})
    reached = []

    def connect(address, *_args, **_kwargs):
        reached.append(address)
        raise ConnectionRefusedError("the proxy")

    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(urllib.error.URLError, match="the proxy"):
        get("http://site.test/page")
    assert reached == [("10.0.0.5", 3128)]
    with pytest.raises(SourceFetchError, match="Blocked local or private"):
        get("http://loop.test/page")


def test_tls_checks_the_name_of_the_url_and_not_the_address(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [(2, 1, 6, "", (PUBLIC, 443))])
    asked = []

    class Connection:
        def setsockopt(self, *_args):
            pass

        def close(self):
            pass

    def wrap(self, sock, server_hostname=None, **_kwargs):
        asked.append((server_hostname, self.check_hostname, self.verify_mode))
        raise ssl.SSLCertVerificationError("self-signed certificate")

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: Connection())
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    with pytest.raises(urllib.error.URLError, match="self-signed"):
        get("https://site.test/page")
    assert asked == [("site.test", True, ssl.CERT_REQUIRED)]


ADDRESSES = {
    "127.0.0.1 127.8.8.8 10.1.2.3 172.16.0.1 192.168.1.1 169.254.169.254 0.0.0.0": False,
    "100.64.0.1 100.127.255.254 224.0.0.1 239.1.1.1 240.0.0.1 255.255.255.255 192.0.2.1": False,
    "::1 :: fe80::1 fe80::1%eth0 fc00::1 fd00::1 ff02::1 ::ffff:127.0.0.1 2002:7f00:1::": False,
    "fec0::2 168.63.129.16 192.0.0.192 ::ffff:168.63.129.16": False,
    "2002:6440:1:: 2001:0:4136:e378:8000:63bf:3fff:fdd2 64:ff9b::7f00:1 2001:db8::1": False,
    "8.8.8.8 93.184.216.34 100.63.255.255 100.128.0.1 172.32.0.1 2606:4700::1111": True,
}


@pytest.mark.parametrize("addresses, public", ADDRESSES.items())
def test_public_addresses(addresses, public):
    assert {address: transport._is_public(address) for address in addresses.split()} == {
        address: public for address in addresses.split()
    }


def test_text_that_is_no_address_is_not_public():
    assert not transport._is_public("example.com") and not transport._is_public("")
    assert not transport._is_blocked_address("example.com")
    assert transport._is_blocked_address("100.64.0.1")
