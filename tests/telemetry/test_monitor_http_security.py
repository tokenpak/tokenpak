# SPDX-License-Identifier: Apache-2.0
"""The page and the interface of the live monitor (port 8767)."""

from __future__ import annotations

import http.client
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tokenpak.telemetry.monitoring import server as monitor

TEXT = '<img src=x onerror="stolen()">'


@pytest.fixture
def proxy(monkeypatch):
    """A server in the place of the proxy."""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append((self.path, self.headers.get("Authorization")))
            if server.redirect and self.path != server.redirect:
                self.send_response(302)
                self.send_header("Location", server.redirect)
                self.end_headers()
                return
            body = json.dumps({"session": {"requests": 3, "model": TEXT}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{server.server_port}/")
    server.asked, server.redirect = asked, ""
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def ask(monkeypatch, tmp_path):
    for name in ("TOKENPAK_ALLOWED_HOSTS", "TOKENPAK_PROXY_CORS_ORIGINS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(monitor, "LOGS_DIR", str(tmp_path))
    server = monitor.ThreadedHTTPServer(("127.0.0.1", 0), monitor.MonitorHandler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    own = f"127.0.0.1:{server.server_port}"

    def request(path, **headers):
        connection = http.client.HTTPConnection(own, timeout=10)
        try:
            connection.request("GET", path, headers={"Host": own, **headers})
            answer = connection.getresponse()
            return answer.status, answer.headers, answer.read()
        finally:
            connection.close()

    yield request
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("path", ["/", "/api/stats", "/api/errors", "/none"])
def test_other_web_pages_get_nothing(ask, proxy, path):
    """The monitor allowed each origin, and looked at no host name."""
    for headers in ({"Host": "evil.test"}, {"Origin": "http://evil.test"}, {"Origin": "null"}):
        status, sent, body = ask(path, **headers)
        assert status == 403
        assert json.loads(body)["error"]["type"] in ("forbidden_host", "forbidden_origin")
        assert "Access-Control-Allow-Origin" not in sent
    assert proxy.asked == []


def test_the_page(ask, proxy):
    """The file was not in the package, so the monitor answered 404."""
    for path in ("/", "/index.html", "/?x=1"):
        status, headers, body = ask(path)
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        page = body.decode()
        assert f'href="http://127.0.0.1:{proxy.server_port}/dashboard"' in page
        assert "{{" not in page
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\son\w+=", page)
    assert not re.search(r"(src|href)=.?https://", page)
    for identifier in re.findall(r"byId\('([^']+)'\)", page):
        assert f'id="{identifier}"' in page


def test_numbers_come_from_the_proxy_in_use(ask, proxy, monkeypatch):
    """The address was read once, when the module was imported."""
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "word")
    status, headers, body = ask("/api/stats")
    assert (status, json.loads(body)["session"]["requests"]) == (200, 3)
    assert headers["Content-Type"] == "application/json"
    assert proxy.asked == [("/stats", None)]  # A proxy on this computer needs no token.


def test_the_token_goes_only_to_the_proxy(proxy, monkeypatch):
    """A redirect to another server must not get it."""
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "word")
    monkeypatch.setattr(monitor._local_http_guard, "_is_loopback", lambda _host: False)
    assert "session" in monitor._fetch_stats()
    assert proxy.asked == [("/stats", "Bearer word")]
    proxy.redirect = "/other"
    assert "session" in monitor._fetch_stats()
    assert proxy.asked[1:] == [("/stats", "Bearer word"), ("/other", None)]


def test_a_proxy_that_does_not_run(ask, proxy):
    proxy.shutdown()
    proxy.server_close()
    status, _headers, body = ask("/api/stats")
    assert status == 200 and "session" not in json.loads(body)


def test_errors(ask, tmp_path):
    entries = [
        {"timestamp": f"2026-01-0{day}", "message": f"{TEXT} é{day}", "context": {"model": model}}
        for day, model in enumerate(["a", "b", "a"], 1)
    ]
    lines = [json.dumps(entry, ensure_ascii=False) for entry in entries]
    text = "\n".join([lines[0], "", "no json", "[1]", *lines[1:], '{"context": 5}'])
    (tmp_path / "errors-2026-01-03.jsonl").write_text(text, encoding="utf-8")

    def messages(query=""):
        status, headers, body = ask(f"/api/errors{query}")
        assert (status, headers["Content-Type"]) == (200, "application/json")
        return [entry.get("message", "")[-1:] for entry in json.loads(body)["errors"]]

    assert messages() == ["3", "2", "1", ""]
    assert messages("?limit=2") == ["3", "2"]
    assert messages("?model=a") == ["3", "1"]
    assert messages("?limit=1000") == messages()


@pytest.mark.parametrize("limit", ["0", "-1", "1001", "x", "1e3", "²", "9" * 5000, " 5"])
def test_a_limit_that_is_no_number_in_range(ask, limit):
    from urllib.parse import quote

    status, _headers, body = ask(f"/api/errors?limit={quote(limit)}")
    assert (status, json.loads(body)["error"]["type"]) == (400, "bad_limit")
