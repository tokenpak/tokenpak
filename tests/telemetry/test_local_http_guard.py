# SPDX-License-Identifier: Apache-2.0
"""The checks of the HTTP servers outside the proxy (tokenpak.core._local_http_guard)."""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")

import fastapi  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from tokenpak.core import _local_http_guard as guard  # noqa: E402
from tokenpak.core import _machine_name  # noqa: E402

REMOTE = "192.0.2.7"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in (guard._TOKEN_ENV, guard._LOCAL_ONLY_ENV, guard._HOSTS_ENV, guard._ORIGINS_ENV):
        monkeypatch.delenv(name, raising=False)
    names = SimpleNamespace(short=lambda: "desk", full=lambda **_: "desk.lan")
    monkeypatch.setattr(_machine_name, "_names", names)


@pytest.fixture(params=["asgi", "monitor"])
def status(request, monkeypatch):
    """A function that gives the status of a request with this ``Host``."""
    from tokenpak.telemetry.monitoring import server as monitor

    monkeypatch.setattr(_machine_name, "_names", _machine_name._MachineNames())
    monkeypatch.setattr(socket, "gethostname", lambda: "Desk")
    early = []
    monkeypatch.setattr(socket, "getfqdn", lambda *_: early.append(1) or "desk")
    if request.param == "asgi":
        protected = guard._LocalHttpGuard(echo())
        ends = {"client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}

        def of(host):
            return call(protected, headers=[(b"host", host.encode())], **ends).status

        assert of("desk:8767") == of("localhost") == of("127.0.0.1") == 200
        assert early == []  # Neither the start nor such a name asks the resolver.
        yield of
        return
    servers = []

    class Server(monitor.ThreadedHTTPServer):
        def __init__(self, address, handler) -> None:
            super().__init__((address[0], 0), handler)
            servers.append(self)
            ready.set()

    ready = threading.Event()
    monkeypatch.setattr(monitor, "ThreadedHTTPServer", Server)
    thread = threading.Thread(target=monitor.run, daemon=True)
    thread.start()
    assert ready.wait(10)

    def ask(host):
        connection = http.client.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=30)
        try:
            connection.request("GET", "/", headers={"Host": host})
            return connection.getresponse().status
        finally:
            connection.close()

    assert ask("desk:8767") == ask("localhost") == ask("127.0.0.1") == 200
    assert early == []
    yield ask
    servers[0].shutdown()
    thread.join(10)


def test_a_request_waits_a_short_time_for_the_name_of_this_computer(monkeypatch, status):
    """The lookup took 35 seconds on a Mac without name resolution."""
    asked, answer = [], threading.Event()

    def slow(*_):
        asked.append(1)
        answer.wait(30)
        return "Desk.Corp.example."

    monkeypatch.setattr(socket, "getfqdn", slow)
    try:
        started = time.monotonic()
        with ThreadPoolExecutor(1) as pool:
            own = pool.submit(status, "desk.corp.example")  # Waits as long as the resolver needs.
            assert [status(host) for host in ("evil.test", "adesk.test") * 5] == [403] * 10
            assert 1 < time.monotonic() - started < 10  # All others together wait once.
            assert not own.done()
            answer.set()
            assert own.result(10) == 200
        hosts = ("desk.corp.example", "evil.test", "desk.evil.test") * 3
        assert [status(host) for host in hosts] == [200, 403, 403] * 3
    finally:
        answer.set()
    assert asked == [1]


def test_the_request_that_asks_gets_a_quick_answer(monkeypatch, status):
    monkeypatch.setattr(socket, "getfqdn", lambda *_: time.sleep(0.2) or "desk.corp.example")
    assert [status(host) for host in ("desk.corp.example", "evil.test")] == [200, 403]


def test_the_wait_for_the_name_stops_no_other_request(monkeypatch):
    answer = threading.Event()
    names = _machine_name._MachineNames()
    monkeypatch.setattr(_machine_name, "_names", names)
    monkeypatch.setattr(socket, "getfqdn", lambda *_: str(answer.wait(30)))
    ended = []

    async def app(_scope, _receive, _send):
        ended.append("localhost")

    async def one(host):
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                ended.append((host, message["status"], names._answered.is_set()))

        scope = {"type": "http", "method": "GET", "headers": [(b"host", host.encode())]}
        ends = {"client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
        await guard._LocalHttpGuard(app)({**scope, **ends}, receive, send)

    async def both():
        first = asyncio.create_task(one("evil.test"))
        while names._deadline is None:  # The first request waits now.
            await asyncio.sleep(0)
        await one("localhost")
        await first

    try:
        asyncio.run(both())
    finally:
        answer.set()
    assert ended == ["localhost", ("evil.test", 403, False)]


def refusal(*headers, client="127.0.0.1"):
    pairs = [(name.encode(), value.encode("latin-1")) for name, value in headers]
    found = guard._refusal(pairs, client)
    return found and found.code


TRUSTED_HOSTS = [
    "127.0.0.1",
    "127.0.0.1:8767",
    "[::1]:8767",
    "192.0.2.9:80",
    "localhost",
    "LocalHost:1",
    "localhost.",
    "app.localhost:1",
    "desk:8767",
    "DESK.lan",
]
FOREIGN_HOSTS = [
    "evil.test",
    "evil.test:8767",
    "localhost.evil.test",
    "evil-localhost",
    "127.0.0.1.evil.test",
    "",
    ":8767",
    "localhost:x",
    "a@localhost",
    "localhost/",
    "localhost evil.test",
    "[::1",
]


@pytest.mark.parametrize("host", TRUSTED_HOSTS)
def test_a_host_of_this_computer_is_allowed(host):
    assert refusal(("host", host)) is None


@pytest.mark.parametrize("host", FOREIGN_HOSTS)
def test_another_host_is_refused(host):
    """A name of a web page can lead to 127.0.0.1 (DNS rebinding)."""
    assert refusal(("host", host)) == "forbidden_host"


def test_exactly_one_host_is_needed():
    assert refusal() == "forbidden_host"
    assert refusal(("host", "localhost"), ("host", "localhost")) == "forbidden_host"


def test_hosts_of_the_user(monkeypatch):
    monkeypatch.setenv(guard._HOSTS_ENV, "box.example, .corp.example https://web.example/x")
    for host in ("box.example:1", "a.corp.example", "corp.example", "web.example"):
        assert refusal(("host", host)) is None, host
    for host in ("a.box.example", "evilcorp.example", "example"):
        assert refusal(("host", host)) == "forbidden_host", host


def test_origins(monkeypatch):
    host = ("host", "localhost:8767")
    assert refusal(host, ("origin", "http://localhost:8767")) is None
    assert refusal(host, ("origin", "https://LOCALHOST:8767")) is None
    foreign = ["http://evil.test", "http://localhost", "http://localhost:1", "null", "", "*"]
    for origin in foreign:
        assert refusal(host, ("origin", origin)) == "forbidden_origin", origin
    monkeypatch.setenv(guard._ORIGINS_ENV, "http://evil.test, null, *")
    assert refusal(host, ("origin", "http://evil.test")) is None
    for origin in foreign[1:]:
        assert refusal(host, ("origin", origin)) == "forbidden_origin", origin
    twice = ("origin", "http://evil.test")
    assert refusal(host, twice, twice) == "forbidden_origin"


@pytest.mark.parametrize("client", ["127.0.0.1", "127.9.9.9", "::1", "::ffff:127.0.0.1"])
def test_a_local_client_needs_no_token(monkeypatch, client):
    monkeypatch.setenv(guard._TOKEN_ENV, "word")
    monkeypatch.setenv(guard._LOCAL_ONLY_ENV, "1")
    assert refusal(("host", "localhost"), client=client) is None


@pytest.mark.parametrize("client", [REMOTE, "::ffff:192.0.2.7", "2001:db8::1", "", "testclient"])
def test_another_client_needs_the_token(monkeypatch, client):
    host = ("host", "192.0.2.9")
    assert refusal(host, client=client) == "forbidden"  # No token is set.
    assert refusal(host, ("authorization", "Bearer "), client=client) == "forbidden"
    monkeypatch.setenv(guard._TOKEN_ENV, "wörd")
    assert refusal(host, client=client) == "unauthorized"
    for wrong in ("Bearer", "Bearer word", "Basic wÃ¶rd", "wÃ¶rd", "Bearer wÃ¶rd x"):
        assert refusal(host, ("authorization", wrong), client=client) == "unauthorized", wrong
    right = ("authorization", "bearer  wörd".encode().decode("latin-1"))
    assert refusal(host, right, client=client) is None
    assert refusal(host, right, right, client=client) == "unauthorized"
    assert refusal(("host", "evil.test"), right, client=client) == "forbidden_host"
    monkeypatch.setenv(guard._LOCAL_ONLY_ENV, "true")
    assert refusal(host, right, client=client) == "forbidden"


def apps():
    from tokenpak.dashboard.app import create_combined_app, create_dashboard_app
    from tokenpak.telemetry.api import create_app as create_api
    from tokenpak.telemetry.query.api import create_query_app
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB
    from tokenpak.vault.ingest.api import create_ingest_app

    return {
        "ingest": (create_ingest_app, "/health"),
        "query": (create_query_app, "/v1/usage/summary"),
        "telemetry api": (create_api, "/openapi.json"),
        "telemetry server": (
            lambda: create_app(storage=TelemetryDB(":memory:")),
            "/dashboard/audit",
        ),
        "dashboard": (create_dashboard_app, "/health"),
        "combined": (create_combined_app, "/dashboard"),
    }


@pytest.mark.parametrize(
    "name", ["ingest", "query", "telemetry api", "telemetry server", "dashboard", "combined"]
)
def test_each_application_has_the_guard(name):
    create, path = apps()[name]
    app = create()

    @app.post("/added-later")  # As the server of TokenPak Pro does.
    def added_later():
        return {}

    client = TestClient(app, raise_server_exceptions=False)
    for url in (path, "/no-such-page", "/added-later"):
        foreign = client.post(url, headers={"Origin": "http://evil.test"})
        assert (foreign.status_code, foreign.json()["error"]["type"]) == (403, "forbidden_origin")
        rebound = client.get(url, headers={"Host": "evil.test"})
        assert (rebound.status_code, rebound.json()["error"]["type"]) == (403, "forbidden_host")
        assert "access-control-allow-origin" not in rebound.headers
    assert client.post("/added-later").status_code == 200


def call(app, body=(b"",), **scope):
    """Call an ASGI application as a server with a socket does."""
    sent = []
    parts = [
        {"type": "http.request", "body": part, "more_body": number < len(body)}
        for number, part in enumerate(body, 1)
    ]
    full = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"host", b"192.0.2.9")],
        "client": (REMOTE, 1234),
        "server": ("192.0.2.9", 80),
        **scope,
    }

    async def receive():
        return parts.pop(0) if parts else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(full, receive, send))
    return SimpleNamespace(
        status=sent[0].get("status"), headers=dict(sent[0].get("headers", ())), sent=sent
    )


def echo():
    async def app(scope, receive, send):
        body, more = b"", True
        while more:
            message = await receive()
            body += message["body"]
            more = message["more_body"]
        app.after = await receive()
        app.body = body
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app.body = None
    return app


def test_a_request_from_another_computer(monkeypatch):
    app = echo()
    protected = guard._LocalHttpGuard(app)
    assert call(protected).status == 403
    monkeypatch.setenv(guard._TOKEN_ENV, "word")
    refused = call(protected, [b"secret"])
    assert refused.status == 401 and refused.headers[b"www-authenticate"] == b"Bearer"
    assert app.body is None
    headers = [(b"host", b"192.0.2.9"), (b"authorization", b"Bearer word")]
    assert call(protected, [b"a", b"", b"b"], headers=headers).status == 200
    assert app.body == b"ab"
    assert app.after == {"type": "http.disconnect"}


@pytest.mark.parametrize(
    "ends",
    [(("testclient", 1), ("192.0.2.9", 80)), ((REMOTE, 1), ("testserver", 80)), (None, None)],
)
def test_only_a_call_without_a_socket_counts_as_a_test(ends):
    client, server = ends
    assert call(guard._LocalHttpGuard(echo()), client=client, server=server).status == 403


def test_a_body_has_a_limit(monkeypatch):
    monkeypatch.setattr(guard, "_MAX_BODY_BYTES", 10)
    app = echo()
    protected = guard._LocalHttpGuard(app)
    local = {"client": ("127.0.0.1", 1), "headers": [(b"host", b"localhost")]}
    assert call(protected, [b"12345", b"67890"], **local).status == 200
    app.body = None
    assert call(protected, [b"12345", b"67890", b"1"], **local).status == 413
    declared = {**local, "headers": [(b"host", b"localhost"), (b"content-length", b"11")]}
    assert call(protected, **declared).status == 413
    assert app.body is None


def test_a_body_in_many_pieces_takes_no_long_time():
    app = echo()
    start = time.monotonic()
    pieces = [b"a"] * 400_000
    parts = iter([*pieces[1:], b"b"])

    async def receive():
        part = next(parts, None)
        if part is None:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": part, "more_body": part != b"b"}

    async def send(_message):
        pass

    scope = {"type": "http", "method": "POST", "headers": [(b"host", b"localhost")]}
    ends = {"client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
    asyncio.run(guard._LocalHttpGuard(app)({**scope, **ends}, receive, send))
    assert app.body == b"a" * 399_999 + b"b" and app.after == {"type": "http.disconnect"}
    assert time.monotonic() - start < 20  # Some tenths of a second, and a minute with a list.


def test_a_client_that_goes_away_in_the_body():
    seen = []

    async def app(_scope, receive, _send):
        seen.extend([await receive(), await receive(), await receive()])

    async def call_with(messages):
        async def receive():
            return messages.pop(0) if len(messages) > 1 else messages[0]

        scope = {"type": "http", "method": "POST", "headers": [(b"host", b"localhost")]}
        ends = {"client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
        await guard._LocalHttpGuard(app)({**scope, **ends}, receive, None)

    gone = {"type": "http.disconnect"}
    asyncio.run(call_with([{"type": "http.request", "body": b"a", "more_body": True}, gone]))
    assert seen == [{"type": "http.request", "body": b"a", "more_body": True}, gone, gone]


def test_the_rest_of_a_refused_body_is_read_up_to_a_limit(monkeypatch):
    monkeypatch.setattr(guard, "_MAX_DROPPED_BYTES", 10)
    for count, read in ((3, 3), (100, 11)):
        asked = []

        async def receive():
            asked.append(1)
            return {"type": "http.request", "body": b"a", "more_body": len(asked) < count}

        asyncio.run(guard._drop_body(receive))
        assert len(asked) == read


def test_a_refused_head_request_has_no_body():
    refused = call(guard._LocalHttpGuard(echo()), method="HEAD")
    assert refused.sent[1]["body"] == b"" and int(refused.headers[b"content-length"]) > 0


def test_web_sockets_and_the_start_of_the_server():
    app = fastapi.FastAPI()
    app.add_middleware(guard._LocalHttpGuard)
    started = []
    app.router.on_startup.append(lambda: started.append(True))

    @app.websocket("/ws")
    async def ws(socket: fastapi.WebSocket):
        await socket.accept()
        await socket.send_text("hello")

    with TestClient(app) as client:
        assert started == [True]
        with client.websocket_connect("/ws") as connection:
            assert connection.receive_text() == "hello"
        for headers in ({"Origin": "http://evil.test"}, {"Host": "evil.test"}):
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect("/ws", headers=headers) as connection:
                    connection.receive_text()
            assert refused.value.code == 1008


def ask(port, *lines, body=b""):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall("\r\n".join([*lines, "Connection: close", "", ""]).encode() + body)
        answer = b""
        while part := connection.recv(65536):
            answer += part
    head, _, rest = answer.partition(b"\r\n\r\n")
    return int(head.split()[1]), head.lower(), rest


def test_a_real_server(monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    monkeypatch.setattr(guard, "_MAX_BODY_BYTES", 1000)
    app = create_app(storage=TelemetryDB(":memory:"))
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        limit = time.monotonic() + 20
        while not server.started and time.monotonic() < limit:
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        host = f"Host: 127.0.0.1:{port}"
        page = "GET /dashboard/audit HTTP/1.1"
        assert ask(port, page, host)[0] == 200
        for name in ("evil.test", "testserver", f"evil.test:{port}"):
            status, _head, body = ask(port, page, f"Host: {name}")
            assert (status, json.loads(body)["error"]["type"]) == (403, "forbidden_host")
        change = "POST /v1/telemetry/refresh HTTP/1.1"
        assert ask(port, change, host, "Origin: http://evil.test", "Content-Length: 0")[0] == 403
        own = f"Origin: http://127.0.0.1:{port}"
        assert ask(port, change, host, own, "Content-Length: 0")[0] == 200
        # A client cannot make itself local, or look like a test, with a header.
        away = ask(port, page, host, f"X-Forwarded-For: {REMOTE}")
        assert away[0] == 403
        ingest = "POST /v1/telemetry/ingest HTTP/1.1"
        chunks = b"200\r\n" + b"a" * 512 + b"\r\n200\r\n" + b"a" * 512 + b"\r\n0\r\n\r\n"
        assert ask(port, ingest, host, "Transfer-Encoding: chunked", body=chunks)[0] == 413
        assert ask(port, ingest, host, "Content-Length: 1001", body=b"a" * 1001)[0] == 413
        monkeypatch.setattr(guard, "_DROP_SECONDS", 0.2)
        assert ask(port, ingest, host, "Content-Length: 1001")[0] == 413  # And no body.
        assert ask(port, ingest, host, "Content-Length: 1001", "Expect: 100-continue")[0] == 413
        # The client sends all of it before it reads the answer.
        monkeypatch.setattr(guard, "_DROP_SECONDS", 10.0)
        monkeypatch.setattr(guard, "_MAX_DROPPED_BYTES", 8_000_000)
        large = b"a" * 4_000_000
        for lines in ([host], [host, f"X-Forwarded-For: {REMOTE}"]):
            status, _head, body = ask(
                port, ingest, *lines, f"Content-Length: {len(large)}", body=large
            )
            assert status in (413, 403) and json.loads(body)["error"]["message"]
    finally:
        server.should_exit = True
        thread.join(timeout=20)
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "url, sent",
    [
        ("http://127.0.0.1:8767/x", False),
        ("http://[::1]/x", False),
        ("http://localhost/x", False),
        ("http://192.0.2.9:1/x", True),
        ("https://box.example/x", True),
        ("http://[", False),
    ],
)
def test_the_collector_sends_the_token_to_other_computers_only(monkeypatch, url, sent):
    assert guard._client_headers(url) == {}
    monkeypatch.setenv(guard._TOKEN_ENV, "word")
    assert guard._client_headers(url) == ({"Authorization": "Bearer word"} if sent else {})


def test_file_names():
    assert guard._file_name_part('a"; filename=b.exe\r\nX: y/../ü') == "a_filename_b.exe_X_y_.._"
    assert len(guard._file_name_part("a" * 500)) == 100
