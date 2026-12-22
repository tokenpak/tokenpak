# SPDX-License-Identifier: Apache-2.0
"""``dashboard.require_token``: a browser needs the token for the data of the dashboard."""

from __future__ import annotations

import http.client
import inspect
import io
import re
from email.message import Message
from types import SimpleNamespace

import pytest

from tokenpak.dashboard import DASHBOARD_DIR
from tokenpak.proxy import _dashboard_access, app_endpoints, config, routes
from tokenpak.proxy.server import _ProxyHandler
from tokenpak.telemetry import token_manager

TOKEN = "synthetic-access-token"
HEADER = _dashboard_access.TOKEN_HEADER
#: What a browser adds on this computer, and on an address without HTTPS.
BROWSERS = (
    {"Sec-Fetch-Site": "same-origin", "User-Agent": "Mozilla/5.0"},
    {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"},
)
DATA = (
    "/stats",
    "/stats/session",
    "/recent?limit=20",
    "/savings",
    "/status",
    "/metrics",
    "/trace/last",
    "/v1/sessions?limit=1",
    "/v1/dashboard/summary?hours=1",
    "/v1/guard/summary?hours=1",
    "/v1/spend-guard/summary?hours=1",
)


@pytest.fixture
def locked(recording_proxy, monkeypatch, tmp_path):
    token_file = tmp_path / "home" / "dashboard_token"
    token_file.parent.mkdir(exist_ok=True)
    token_file.write_text(TOKEN + "\n")
    # The module finds the file when it loads, or with a function at each call.
    monkeypatch.setattr(token_manager, "TOKEN_FILE", token_file, raising=False)
    monkeypatch.setattr(token_manager, "_token_file", lambda: token_file, raising=False)
    monkeypatch.setattr(config, "DASHBOARD_AUTH_ENABLED", True)
    recording_proxy.token_file = token_file
    return recording_proxy


@pytest.mark.parametrize("browser", BROWSERS)
@pytest.mark.parametrize("path", DATA)
def test_a_browser_needs_the_token(locked, path, browser):
    refused = locked.send("GET", path, headers=browser)
    assert refused.status == 401 and b"dashboard_token_required" in refused.body
    assert locked.send("GET", path, headers={**browser, HEADER: "wrong"}).status == 401
    assert locked.send("GET", path, headers={**browser, HEADER: TOKEN}).status == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/export/csv",
        "/v1/messages/forecast",
        "/v1/messages/reroute",
        "/v1/messages/session-economics?x=1",
        "/tpk/v1/compress",
        "/pak/v1/promote",
    ],
)
def test_a_request_with_a_body_needs_the_token(locked, path):
    for headers in (BROWSERS[0], {"X-Forwarded-For": "192.0.2.1"}):
        refused = locked.send("POST", path, {}, headers)
        assert refused.status == 401 and b"dashboard_token_required" in refused.body
        answer = locked.send("POST", path, {}, {**headers, HEADER: TOKEN})
        assert b"dashboard_token_required" not in answer.body
    assert b"dashboard_token_required" not in locked.send("POST", path, {}).body
    assert locked.received == []


def test_the_local_api_has_the_token_or_its_own_key(locked, monkeypatch):
    for path in ("/tpk/v1/session/info", "/tpk/v1/journal/sessions", "/pak/v1/status"):
        assert locked.send("GET", path).status == 200
        assert locked.send("GET", path, headers=BROWSERS[0]).status == 401
        assert locked.send("GET", path, headers={**BROWSERS[0], HEADER: TOKEN}).status == 200
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", "synthetic-key")
    path = "/tpk/v1/session/info"
    refused = locked.send("GET", path, headers={**BROWSERS[0], HEADER: TOKEN})
    assert refused.status == 401 and b"X-TPK-Key" in refused.body
    assert (
        locked.send("GET", path, headers={**BROWSERS[0], "X-TPK-Key": "synthetic-key"}).status
        == 200
    )


def test_the_whole_address_in_the_first_line(locked):
    """``GET https://… HTTP/1.1``, as a client sends it to a proxy."""
    target = "https://api.anthropic.com/tpk/v1/session/info"
    local = {"Host": "127.0.0.1"}
    assert locked.send("GET", target, headers=local).status == 200
    answer = locked.send("GET", target, headers={**local, **BROWSERS[0]})
    assert answer.status == 401 and b"dashboard_token_required" in answer.body
    assert _dashboard_access.refusal("http://[", BROWSERS[0]) is None


def test_messages_still_go_to_the_provider(locked):
    body = {"model": "claude-opus-5-5", "max_tokens": 5, "messages": []}
    for path in ("/v1/messages", "/v1/messages/count_tokens"):
        answer = locked.send("POST", path, body, {**BROWSERS[0], "x-api-key": "k"})
        assert b"dashboard_token_required" not in answer.body
    assert locked.received


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard?mode=cli", "/health", "/ready"])
def test_the_page_and_the_health_are_open(locked, path):
    assert locked.send("GET", path, headers=BROWSERS[0]).status in (200, 503)
    assert b"dashboard_token" not in locked.send("GET", path, headers=BROWSERS[0]).body


def test_local_programs_need_no_token(locked):
    for agent in ("Python-urllib/3.12", "curl/8.9", "Mozilla/5.0 (Windows NT) PowerShell/7.5"):
        assert locked.send("GET", "/stats", headers={"User-Agent": agent}).status == 200
    # But a wrong token is always an error, and a server in front can have any client.
    assert locked.send("GET", "/stats", headers={HEADER: "wrong"}).status == 401
    for name in ("X-Forwarded-For", "X-Forwarded-Proto", "Forwarded", "Via", "X-Real-IP"):
        assert locked.send("GET", "/stats", headers={name: "192.0.2.1"}).status == 401


@pytest.mark.parametrize(("value", "on"), [("1 ", True), (" true", True), ("0 ", False)])
def test_spaces_around_the_setting(monkeypatch, value, on):
    """``set NAME=1 && …`` of cmd.exe leaves a space at the end."""
    monkeypatch.setenv("TOKENPAK_DASHBOARD_AUTH", value)
    assert config._cfg("dashboard.require_token", False, "TOKENPAK_DASHBOARD_AUTH", bool) is on
    assert config._coerce(value, bool) is on


def test_a_new_token_replaces_the_old_one_at_once(locked):
    old, new = {**BROWSERS[0], HEADER: TOKEN}, token_manager.regenerate_token()
    assert locked.send("GET", "/stats", headers=old).status == 401
    assert locked.send("GET", "/stats", headers={**BROWSERS[0], HEADER: new}).status == 200


@pytest.mark.parametrize("query", [f"token={TOKEN}", "token=wrong", "limit=1&token=", "to%6ben=x"])
def test_a_token_in_the_address_is_refused(locked, query):
    for headers in ({}, {**BROWSERS[0], HEADER: TOKEN}):
        refused = locked.send("GET", f"/recent?{query}", headers=headers)
        assert refused.status == 401 and b"token_in_address" in refused.body
        assert TOKEN.encode() not in refused.body


@pytest.mark.parametrize("given", ["", " ", "é", TOKEN[:-1], TOKEN + "x", TOKEN.upper()])
def test_wrong_tokens(locked, given):
    headers = {**BROWSERS[0], HEADER: given.encode("utf-8")}
    assert locked.send("GET", "/stats", headers=headers).status == 401


def test_two_tokens_are_refused(locked):
    connection = http.client.HTTPConnection("127.0.0.1", locked.port, timeout=20)
    connection.putrequest("GET", "/stats")
    for token in (TOKEN, "wrong"):
        connection.putheader(HEADER, token)
    connection.endheaders()
    assert connection.getresponse().status == 401
    connection.close()


@pytest.mark.parametrize("content", [b"", b"\n"])
def test_a_token_file_without_a_token_opens_nothing(locked, content):
    locked.token_file.write_bytes(content)
    for given in ({}, {HEADER: ""}):
        refused = locked.send("GET", "/stats", headers={**BROWSERS[0], **given})
        # 401 if the module wrote a new token into the empty file.
        assert refused.status in (401, 503) and b"token" in refused.body


def test_a_damaged_token_file_opens_nothing(locked):
    locked.token_file.write_bytes(b"\xff\xfe")
    for given in ({}, {HEADER: ""}, {HEADER: TOKEN}):
        refused = locked.send("GET", "/stats", headers={**BROWSERS[0], **given})
        assert refused.status in (401, 503)


def test_the_proxy_makes_a_missing_token(locked):
    locked.token_file.unlink()
    assert locked.send("GET", "/stats", headers=BROWSERS[0]).status == 401
    headers = {**BROWSERS[0], HEADER: token_manager.get_token()}
    assert locked.send("GET", "/stats", headers=headers).status == 200


@pytest.mark.parametrize("session", [{}, {"X-Claude-Code-Session-Id": "synthetic-session"}])
def test_the_token_stays_here(locked, tmp_path, session):
    body = {"model": "gpt-6.2-sol", "messages": [{"role": "user", "content": "x"}]}
    headers = {"Authorization": "Bearer synthetic", HEADER: TOKEN, **session}
    assert locked.send("POST", "/v1/chat/completions", body, headers).status == 200
    assert locked.send("GET", "/recent", headers={**BROWSERS[0], HEADER: TOKEN}).status == 200
    (request,) = locked.received
    assert HEADER.lower() not in request.headers and TOKEN not in str(request.headers.raw)
    assert locked.monitor.flush(timeout=5)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert [path for path in files if TOKEN.encode() in path.read_bytes()] == [locked.token_file]


def test_without_the_setting_nothing_changes(recording_proxy):
    for headers in (BROWSERS[0], {**BROWSERS[0], HEADER: "wrong"}, {"Via": "x"}):
        assert recording_proxy.send("GET", "/stats?", headers=headers).status == 404
        assert recording_proxy.send("GET", "/stats", headers=headers).status == 200


def test_every_data_route_of_the_proxy_is_known(monkeypatch):
    """A new route must be in the list of the module, or here."""
    monkeypatch.setattr(config, "DASHBOARD_AUTH_ENABLED", True)
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    parts = (_ProxyHandler.do_GET, _ProxyHandler.do_POST, app_endpoints)
    source = "".join(map(inspect.getsource, parts))
    paths = set(re.findall(r'"(/[a-z][a-z0-9/_-]*)\??"', source))
    open_to_all = {
        "/health",
        "/ready",
        "/dashboard",
        "/codex/",
        "/p",
        "/p/",
        "/ingest",
        "/ingest/batch",
        "/v1/",
    }
    open_to_all |= {"/v1/messages", "/v1/messages/", "/v1/messages/count_tokens", "/v1/models"}
    open_to_all |= {"/entry", "/token-snapshot", "/workload-snapshot"}  # Ends of other paths.
    assert len(paths) > 45
    unknown = {
        path
        for path in paths - open_to_all
        if _dashboard_access.refusal(path, {"Origin": "http://localhost"}) is None
    }
    assert unknown == set()


# ── The older route class ────────────────────────────────────────────────────


def older(path, **headers):
    sent = []

    class Older(routes.ProxyRoutesMixin):
        _ps = SimpleNamespace(session={}, monitor=None)
        wfile = io.BytesIO()

        def _check_auth(self):
            return True

        def _send_json(self, data, *, status=200):
            sent.append((status, data))

        def send_response(self, code, message=None):
            sent.append((code, None))

        def send_header(self, name, value):
            pass

        def end_headers(self):
            pass

    handler = Older()
    handler.path = path
    handler.headers = Message()
    for name, value in headers.items():
        handler.headers[name.replace("_", "-")] = value
    handler.do_GET()
    return sent[-1][0], handler.wfile.getvalue()


def test_the_older_routes_have_the_same_rule(locked):
    page = (DASHBOARD_DIR / "index.html").read_bytes()
    assert older("/dashboard", Origin="http://localhost") == (200, page)
    assert older("/recent", Origin="http://localhost")[0] == 401
    given = {HEADER.replace("-", "_"): TOKEN}
    assert older("/recent", Origin="http://localhost", **given)[0] == 200


@pytest.mark.parametrize("step", ["../dashboard_secrets/x.txt", "..%2fx", "..\\dashboard2\\x"])
def test_the_older_page_route_stays_in_its_folder(monkeypatch, tmp_path, step):
    """A folder next to it whose name starts with the same letters is another one."""
    for name in ("dashboard", "dashboard_secrets", "dashboard2", "proxy"):
        (tmp_path / name).mkdir()
    (tmp_path / "dashboard_secrets" / "x.txt").write_text("secret")
    (tmp_path / "dashboard2" / "x").write_text("secret")
    monkeypatch.setattr(routes, "__file__", str(tmp_path / "proxy" / "routes.py"))
    status, body = older(f"/dashboard/{step}")
    assert status in (403, 404) and body == b""
