# SPDX-License-Identifier: Apache-2.0
"""``TOKENPAK_PROXY_KEY`` also protects the saved handoffs of the running proxy."""

from __future__ import annotations

import asyncio
import http.client
import http.server
import json
import re
import threading
from types import SimpleNamespace

import httpx
import pytest

from tests.proxy.test_dashboard_access import BROWSERS, HEADER, TOKEN, locked
from tests.proxy.test_dashboard_polling import needs_node, run_page
from tests.proxy.test_handoff_check import CLEAN, SESSION, SESSION_ID
from tokenpak.cli._ui import render_watch_frame
from tokenpak.sdk import AsyncTokenPakClient, TokenPakAdapterError, TokenPakClient

__all__ = ["locked"]  # The fixture is used by name.

KEY = "synthetic-Key 1"
OTHER = "another-key"
LIST = "/v1/paks/handoffs"
TASK = "kubernetes/ingress.yaml"  # It is only in the text of the handoff.


def _get(port, headers=(), target=LIST, method="GET", source=None):
    """The status and the body. *headers* are pairs, because a name can be there twice."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20, source_address=source)
    connection.putrequest(method, target)
    for name, value in headers:
        connection.putheader(name, value)
    connection.endheaders()
    answer = connection.getresponse()
    body = answer.read().decode()
    connection.close()
    return answer.status, body


def _save_handoff(proxy):
    assert proxy.send("POST", "/v1/messages", CLEAN, SESSION).status == 200
    status, body = _get(proxy.port)
    assert status == 200 and json.loads(body)["count"] == 1 and TASK in body


def _is_refused(status, body):
    """The form of the other routes with this key, and nothing about a handoff."""
    said = json.loads(body)
    told = TASK in body or SESSION_ID in body or "checked" in body or re.search(r"\d", body)
    return (status, said.get("error"), set(said), bool(told)) == (
        401,
        "unauthorized",
        {"error", "detail"},
        False,
    )


def test_saved_handoffs_need_the_key(recording_proxy, monkeypatch):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    status, body = _get(recording_proxy.port)
    assert status == 401, "a program without the key reads the saved handoffs"
    assert _is_refused(status, body), body

    status, body = _get(recording_proxy.port, [("X-TPK-Key", KEY)])
    assert status == 200 and TASK in body


@pytest.mark.parametrize(
    ("headers", "opens"),
    [
        pytest.param([("X-TPK-Key", OTHER)], False, id="wrong"),
        pytest.param([("X-TPK-Key", "")], False, id="empty"),
        pytest.param([("X-TPK-Key", KEY[:-1])], False, id="a part"),
        pytest.param([("X-TPK-Key", KEY.lower())], False, id="lower case"),
        pytest.param([("X-TPK-Key", KEY + " ")], False, id="a space after it"),
        pytest.param([("X-TPK-Key", "  " + KEY)], True, id="spaces before it"),
        pytest.param([("x-tpk-key", KEY)], True, id="name in lower case"),
        pytest.param([("X-TPK-Key", KEY), ("X-TPK-Key", OTHER)], True, id="twice, first right"),
        pytest.param([("X-TPK-Key", OTHER), ("X-TPK-Key", KEY)], False, id="twice, first wrong"),
        pytest.param([("Authorization", f"Bearer {KEY}")], False, id="another header"),
        pytest.param([(HEADER, KEY)], False, id="header of the dashboard"),
    ],
)
def test_the_key_is_read_as_for_the_local_api(recording_proxy, monkeypatch, headers, opens):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", f" {KEY} ")  # Without the spaces around it.
    status, body = _get(recording_proxy.port, headers)
    assert (status == 200 and TASK in body) if opens else _is_refused(status, body), body
    assert _get(recording_proxy.port, headers, "/tpk/v1/session/info")[0] == status


def test_a_key_of_spaces_is_no_key(recording_proxy, monkeypatch):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", "  ")
    status, body = _get(recording_proxy.port)
    assert status == 200 and TASK in body


def test_no_other_form_of_the_request_opens_the_list(recording_proxy, monkeypatch):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    for target in (f"{LIST}?limit=1", f"{LIST}?session_id={SESSION_ID}", f"/{LIST}"):
        assert _is_refused(*_get(recording_proxy.port, target=target)), target
    sent = len(recording_proxy.received)
    whole = f"http://127.0.0.1:{recording_proxy.port}{LIST}"
    for method, target in (("HEAD", LIST), ("GET", whole), ("GET", LIST + "/")):
        status, body = _get(recording_proxy.port, target=target, method=method)
        assert status in (403, 404, 405) and TASK not in body, (method, target)
    assert len(recording_proxy.received) == sent


def test_a_client_on_another_computer_needs_the_key_too(recording_proxy, monkeypatch):
    """The proxy token alone opened the list. The proxy counts only 127.0.0.1 as this computer."""
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "proxy-token")
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    signed_in, source = ("Authorization", "Bearer proxy-token"), ("127.0.0.5", 0)
    try:
        status, body = _get(recording_proxy.port, [signed_in], source=source)
    except OSError:
        pytest.skip("this system has no second loopback address")
    assert _is_refused(status, body), body
    status, body = _get(recording_proxy.port, [signed_in, ("X-TPK-Key", KEY)], source=source)
    assert status == 200 and TASK in body
    status, body = _get(recording_proxy.port, [("X-TPK-Key", KEY)], source=source)
    assert status == 401 and TASK not in body


def test_the_token_of_the_dashboard_opens_the_list(locked, monkeypatch):
    browser = list(BROWSERS[0].items())
    _save_handoff(locked)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    for headers in ([(HEADER, TOKEN)], [*browser, (HEADER, TOKEN)], [("X-TPK-Key", KEY)]):
        status, body = _get(locked.port, headers)
        assert status == 200 and TASK in body, headers
    # A program that is no browser needs no token for other data. Here it needs the key.
    assert _is_refused(*_get(locked.port))
    status, body = _get(locked.port, [*browser, ("X-TPK-Key", KEY)])
    assert status == 401 and "dashboard_token_required" in body and TASK not in body
    for given in (["wrong"], [""], [TOKEN, TOKEN], [TOKEN, "wrong"]):
        status, body = _get(locked.port, [(HEADER, value) for value in given])
        assert status == 401 and TASK not in body, given


def test_a_token_opens_nothing_if_the_dashboard_needs_none(locked, monkeypatch):
    _save_handoff(locked)
    monkeypatch.setattr("tokenpak.proxy.config.DASHBOARD_AUTH_ENABLED", False)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    assert _is_refused(*_get(locked.port, [(HEADER, TOKEN)]))


# ── The programs that read the list ──────────────────────────────────────────


@needs_node
def test_the_page_says_that_the_key_protects_the_handoffs(recording_proxy, monkeypatch):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    status, body = _get(recording_proxy.port)
    run_page(
        f"""
        const refused = {{ ok: false, status: {status}, json: async () => ({body}) }};
        answer = async (url) => url.startsWith("{LIST}") ? refused : {{
            ok: true, status: 200, json: async () => empty,
        }};
        vm.runInContext(js, context);
        await settle();
        const shown = element("handoff-paks-wrap").innerHTML;
        assert.match(shown, /TOKENPAK_PROXY_KEY.* protects saved handoffs/);
        assert.ok(!/unavailable|No saved/.test(shown), shown);
        assert.equal(element("paks-count-badge").textContent, "");
        // The other panels work, and the page asks again.
        assert.ok(!locked());
        assert.notEqual(element("status-label").textContent, "Locked");
        asked.length = 0;
        now += 60000; timer.call(); await settle();
        assert.ok(asked.some(a => a.path === "{LIST}"));
        """
    )


def test_the_watch_view_sends_the_key(recording_proxy, monkeypatch):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    frame = render_watch_frame(f"http://127.0.0.1:{recording_proxy.port}", use_color=False)
    assert "saved Handoff Paks: 1" in frame


@pytest.fixture
def addresses():
    """The address of TokenPak, another address, and the headers that arrive at each.

    With ``moved`` set to a status, TokenPak redirects the list to the other address.
    """
    seen = SimpleNamespace(moved=None, here=[], there=[])

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            at_home = self.server is home
            got = {name.lower(): value for name, value in self.headers.items()}
            if LIST in self.path or not at_home:
                (seen.here if at_home else seen.there).append((self.path, got))
            moved = seen.moved if at_home and LIST in self.path else None
            body = b'{"status": "ok", "count": %d, "available": true}' % (1 if at_home else 7)
            self.send_response(moved or 200)
            if moved:
                self.send_header("Location", f"{seen.other}/list")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    home, other = (http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer) for _ in range(2))
    seen.home, seen.other = (f"http://127.0.0.1:{one.server_port}" for one in (home, other))
    for server in (home, other):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield seen
    finally:
        for server in (home, other):
            server.shutdown()
            server.server_close()


def _sdk_list(is_async, *args, **options):
    if not is_async:
        with TokenPakClient(*args, **options) as client:
            return client.list_handoffs()

    async def ask():
        async with AsyncTokenPakClient(*args, **options) as client:
            return await client.list_handoffs()

    return asyncio.run(ask())


def _use_forward_proxy(monkeypatch, address):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, address)
        monkeypatch.setenv(name.lower(), address)
    for name in ("NO_PROXY", "no_proxy", "REQUEST_METHOD"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_does_not_carry_the_key_to_another_address(addresses, monkeypatch, code):
    addresses.moved = code
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    frame = render_watch_frame(addresses.home, use_color=False)
    for is_async in (False, True):
        with pytest.raises(TokenPakAdapterError):
            _sdk_list(is_async, addresses.home)
    assert len(addresses.here) == 3
    assert addresses.there == [], "another address got the request with the key"
    assert "saved Handoff Paks: unknown" in frame


def test_a_proxy_of_the_environment_does_not_get_the_key(addresses, monkeypatch):
    _use_forward_proxy(monkeypatch, addresses.other)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    frame = render_watch_frame(addresses.home, use_color=False)
    counts = [_sdk_list(is_async, addresses.home)["count"] for is_async in (False, True)]
    assert not [path for path, got in addresses.there if "x-tpk-key" in got or LIST in path]
    assert "saved Handoff Paks: 1" in frame and counts == [1, 1]
    assert [got["x-tpk-key"] for _path, got in addresses.here] == [KEY] * 3


def test_without_the_key_these_requests_go_as_before(addresses, monkeypatch):
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    addresses.moved = 302
    assert "saved Handoff Paks: 7" in render_watch_frame(addresses.home, use_color=False)
    _use_forward_proxy(monkeypatch, addresses.other)
    assert "saved Handoff Paks: 7" in render_watch_frame(addresses.home, use_color=False)
    assert [_sdk_list(is_async, addresses.home)["count"] for is_async in (False, True)] == [7, 7]
    assert not [got for _path, got in addresses.here + addresses.there if "x-tpk-key" in got]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_client_that_the_user_made_gets_no_key(addresses, monkeypatch, is_async):
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    make = httpx.AsyncClient if is_async else httpx.Client
    _sdk_list(is_async, http_client=make(base_url=addresses.home))
    _sdk_list(is_async, http_client=make(base_url=addresses.home, headers={"X-TPK-Key": OTHER}))
    assert [got.get("x-tpk-key") for _path, got in addresses.here] == [None, OTHER]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_a_key_that_no_header_can_carry_is_not_sent(addresses, monkeypatch, is_async):
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", "schl\u00fcssel")
    assert _sdk_list(is_async, addresses.home)["count"] == 1
    assert [got.get("x-tpk-key") for _path, got in addresses.here] == [None]


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        pytest.param(None, "unknown", id="refused"),
        pytest.param({"count": 0, "available": False}, "unknown", id="folder not readable"),
        pytest.param({"count": 0, "available": True}, "0", id="none"),
    ],
)
def test_the_watch_view_shows_no_zero_for_an_unknown_number(monkeypatch, answer, shown):
    def fetched(url, **_options):
        return answer if LIST in url else {"status": "ok"}

    monkeypatch.setattr("tokenpak.cli._ui._fetch_json", fetched)
    lines = render_watch_frame("http://127.0.0.1:1", use_color=False).splitlines()
    assert [line for line in lines if line.endswith(f"saved Handoff Paks: {shown}")]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_the_python_sdk_sends_the_key(recording_proxy, monkeypatch, is_async):
    _save_handoff(recording_proxy)
    monkeypatch.setenv("TOKENPAK_PROXY_KEY", KEY)
    address = f"http://127.0.0.1:{recording_proxy.port}"

    def listed(own=None):
        client = (AsyncTokenPakClient if is_async else TokenPakClient)(address)
        client._client.headers.update(own or {})
        if not is_async:
            with client:
                return client.list_handoffs()

        async def ask():
            async with client:
                return await client.list_handoffs()

        return asyncio.run(ask())

    assert listed()["count"] == 1
    # The header of a client that the user made wins. Here it is wrong.
    with pytest.raises(TokenPakAdapterError) as refused:
        listed({"x-tpk-key": OTHER})
    assert refused.value.status_code == 401
