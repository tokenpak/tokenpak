# SPDX-License-Identifier: Apache-2.0
"""``/p/<provider>/<path>`` goes to the named provider and through the usual guard.

The name is a choice of provider. It approves nothing: a hold, a saved approval
and a used directive keep their meaning when the client changes the URL.
"""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import time
from contextlib import closing
from typing import Any

import httpx
import pytest

from tokenpak.creds.model import KIND_OAUTH, REFRESH_NONE, Credential
from tokenpak.proxy import _named_routes, server, tokenpak_guard
from tokenpak.proxy.custom_providers import CustomProvider
from tokenpak.proxy.router import ProviderRouter
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

_LONG = "word " * 16_000
_KEY = "sk-" + "ant-api03-" + "synthetic"
_OPENAI = "sk-" + "proj-" + "synthetic" * 4
_CLAUDE = {"x-api-key": _KEY, "anthropic-version": "2023-06-01"}
_BEARER = {"Authorization": "Bearer " + _OPENAI}
_ROOT, _NAMED = "/v1/messages", "/p/anthropic/v1/messages"
_ANTHROPIC = "https://api.anthropic.com/v1/messages"
_MISMATCH = "tokenpak_guard_replay_route_mismatch"


def _claude(text: str) -> dict[str, Any]:
    message = {"role": "user", "content": text}
    return {"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": [message]}


def _chat(text: str = "hi") -> dict[str, Any]:
    return {"model": "gpt-4o", "messages": [{"role": "user", "content": text}]}


def _custom(name: str, endpoint: str, key: str = "", wire: str = "openai-chat") -> CustomProvider:
    host = httpx.URL(endpoint).host
    return CustomProvider(name, endpoint, wire, key, host)


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy):
    recording_proxy.answer = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(b"{}"), headers={"Content-Type": "application/json"}
    )
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    return recording_proxy


@pytest.fixture(params=["built-in", "wrapped"])
def guard(request, monkeypatch):
    """The built-in guard, and a patched ``evaluate`` that calls it."""
    if request.param == "wrapped":
        original = tokenpak_guard.evaluate
        monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: original(*a, **k))


def _configure(proxy, *custom: CustomProvider, urls: dict[str, str] | None = None) -> None:
    """Give the running proxy the state that ``ProxyServer`` builds at its start."""
    proxy.router = ProviderRouter(
        custom_urls={**{f"custom-{p.name}": p.endpoint for p in custom}, **(urls or {})},
        custom_hosts={p.endpoint_identity: f"custom-{p.name}" for p in custom},
    )
    proxy._custom_provider_credentials = {f"custom-{p.name}": p for p in custom}
    proxy.named_routes = _named_routes.NamedRoutes(custom, proxy.router)


def _send(proxy, path: str, body: Any, headers: dict[str, str] | None = None, method="POST"):
    response = proxy.send(method, path, body, {"X-TokenPak-Session": "named", **(headers or {})})
    try:
        return response.status, json.loads(response.body).get("error", {})
    except (ValueError, AttributeError):
        return response.status, {}


def _sent(proxy) -> list[str]:
    return [str(request.url) for request in proxy.received]


def _hold(proxy, path: str, headers=_CLAUDE) -> str:
    before = len(proxy.received)
    status, error = _send(proxy, path, _claude(_LONG), headers)
    assert (status, len(proxy.received)) == (402, before)
    return error["pending_id"]


def _rows(tmp_path, query: str) -> list[Any]:
    with closing(sqlite3.connect(tmp_path / "guard.db")) as connection, connection:
        return [row[0] for row in connection.execute(query)]


def _holds(tmp_path) -> list[str]:
    return _rows(tmp_path, "SELECT status FROM pending_requests ORDER BY rowid")


# ── Which provider gets the request ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "headers", "url"),
    [
        (_NAMED, _CLAUDE, _ANTHROPIC),
        ("/p/ANTHROPIC/v1/messages?beta=true", _CLAUDE, _ANTHROPIC + "?beta=true"),
        ("/p/openai/v1/chat/completions", _BEARER, "https://api.openai.com/v1/chat/completions"),
        (
            "/p/gemini/v1beta/models/gemini-2.5-flash:generateContent",
            {"x-goog-api-key": "synthetic"},
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-2.5-flash:generateContent",
        ),
        (
            "/p/codex/v1/responses",
            {"Authorization": "Bearer opaque-sign-in-value"},
            "https://chatgpt.com/backend-api/codex/responses",
        ),
    ],
)
def test_the_name_selects_the_provider(proxy, path, headers, url):
    # The model is one of another provider: neither it nor the format decides.
    assert _send(proxy, path, {**_claude("hi"), "model": "grok-4"}, headers)[0] == 200
    assert _sent(proxy) == [url]


def test_a_gateway_for_a_built_in_provider_keeps_its_identity(proxy):
    _configure(
        proxy, urls={"openai": "https://gw.example.com/team", "openai-chat": "https://c.test"}
    )
    google_key = {"Authorization": "Bearer AI" + "za" + "S" * 33}
    status, error = _send(proxy, "/p/openai/v1/responses", {"input": "hi"}, google_key)
    assert (status, error["type"], proxy.received) == (400, "credential_vendor_mismatch", [])
    assert _send(proxy, "/p/openai/v1/responses", {"input": "hi"}, _BEARER)[0] == 200
    assert _send(proxy, "/p/openai/v1/chat/completions", _chat(), _BEARER)[0] == 200
    assert _sent(proxy) == [
        "https://gw.example.com/team/v1/responses",
        "https://c.test/v1/chat/completions",
    ]
    assert proxy.get_session_receipt("named").route_plan.provider == "openai"


def test_the_name_decides_where_the_credential_suggests_another_provider(proxy):
    """Without a name, a sign-in token on this path means the ChatGPT backend."""
    _configure(proxy, urls={"openai": "https://gw.example.com"})
    token = {"Authorization": "Bearer opaque-sign-in-value"}
    assert _send(proxy, "/p/openai/v1/responses", {"input": "hi"}, token)[0] == 200
    assert _sent(proxy) == ["https://gw.example.com/v1/responses"]
    assert proxy.get_session_receipt("named").route_plan.provider == "openai"


def test_the_key_is_also_checked_against_the_host_that_gets_it(proxy):
    _configure(proxy, urls={"anthropic": "https://api.openai.com"})
    status, error = _send(proxy, _NAMED, _claude("hi"), _CLAUDE)
    assert (status, error["type"], proxy.received) == (400, "credential_vendor_mismatch", [])


def test_two_custom_providers_on_one_host_get_their_own_key(proxy, monkeypatch):
    monkeypatch.setenv("NAMED_WEST", "west-key")
    monkeypatch.setenv("NAMED_EAST", "east-key")
    west = _custom("West", "https://gw.example.com:8443/api/v1?team=blue", "NAMED_WEST")
    east = _custom("east", "https://gw.example.com:9443/v1", "NAMED_EAST", "anthropic-messages")
    _configure(proxy, west, east)
    for path in ("/p/west/v1/chat/completions", "/p/custom-west/chat/completions?team=red"):
        assert _send(proxy, path, _chat())[0] == 200
        assert proxy.received[-1].headers["authorization"] == "Bearer west-key"
        assert _sent(proxy)[-1] == "https://gw.example.com:8443/api/v1/chat/completions?team=blue"
        assert proxy.get_session_receipt("named").route_plan.provider == "custom-West"
    assert _send(proxy, "/p/east/v1/messages", _claude("hi"))[0] == 200
    assert proxy.received[-1].headers["x-api-key"] == "east-key"
    assert "authorization" not in proxy.received[-1].headers
    assert proxy.get_session_receipt("named").route_plan.provider == "custom-east"


@pytest.mark.parametrize("path", ["/p", "/p/", "/p/nobody/v1/messages", "/p/%20openai/v1/models"])
def test_an_unknown_name_goes_nowhere(proxy, path):
    status, error = _send(proxy, path, None, _CLAUDE, "GET")
    assert (status, error["type"], proxy.received) == (404, "unknown_provider", [])


@pytest.mark.parametrize(
    ("custom", "path"),
    [
        ([("openai", "https://a.test/v1")], "/p/openai/v1/chat/completions"),
        ([("Codex", "https://a.test/v1")], "/p/codex/v1/chat/completions"),
        ([("West", "https://a.test"), ("west", "https://b.test")], "/p/west/v1/chat/completions"),
        # The address of the built-in provider has a second owner, with a key of its own.
        ([("second", "https://api.openai.com/v1")], "/p/openai/v1/chat/completions"),
    ],
    ids=["built-in", "alias", "case", "address"],
)
def test_a_name_with_two_meanings_is_refused(proxy, custom, path):
    _configure(proxy, *(_custom(*entry) for entry in custom))
    status, error = _send(proxy, path, _chat(), _BEARER)
    assert (status, error["type"], proxy.received) == (400, "ambiguous_provider_route", [])


def test_the_full_name_of_a_shadowed_provider_works(proxy):
    _configure(proxy, _custom("openai", "https://a.test/v1"))
    assert _send(proxy, "/p/custom-openai/v1/chat/completions", _chat(), _BEARER)[0] == 200
    assert _sent(proxy) == ["https://a.test/v1/chat/completions"]


def test_a_host_header_of_another_provider_is_refused(proxy, monkeypatch):
    _configure(
        proxy, _custom("a", "http://127.0.0.1:18081"), _custom("b", "http://127.0.0.1:18082")
    )
    for host, status in (("127.0.0.1:18082", 400), ("127.0.0.1:18081", 200)):
        assert _send(proxy, "/p/a/v1/chat/completions", _chat(), {**_BEARER, "Host": host})[0] == (
            status
        )
    assert _sent(proxy) == ["http://127.0.0.1:18081/v1/chat/completions"]


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/p/openai/health", 404),
        ("GET", "/p/openai/tpk/v1/health", 404),
        ("GET", "/p/openai/v1/responses", 405),
        ("DELETE", "/p/openai/v1/chat/completions", 405),
        ("OPTIONS", "/p/openai/v1/responses", 405),
        ("POST", "/p/openai/v1/messages", 400),
        ("POST", "/p/openai/v1/%2e%2e/chat/completions", 404),
        # No client has to encode these. The router and the provider could read them apart.
        ("POST", "/p/openai/v1/%72esponses", 404),
        ("POST", "/p/openai/v1/chat/%63ompletions", 404),
        ("POST", "/p/openai/v1/%2572esponses", 404),
        ("GET", "/p/openai/v1/models/ft%3Agpt-4o", 404),
        ("POST", "/p/openai//evil.test/v1/chat/completions", 404),
        ("POST", "/p/anthropic/v1/messages/forecast", 404),
    ],
)
def test_the_path_rules_of_short_paths_apply(proxy, method, path, status):
    assert _send(proxy, path, None, _BEARER if "openai" in path else _CLAUDE, method)[0] == status
    assert proxy.received == []


def test_resources_and_token_counts_work_below_a_name(proxy):
    assert _send(proxy, "/p/openai/v1/files", None, _BEARER, "GET")[0] == 200
    assert _sent(proxy) == ["https://api.openai.com/v1/files"]
    # The default count mode is local, also here. Nothing is sent.
    assert _send(proxy, f"{_NAMED}/count_tokens", _claude("hi"), _CLAUDE)[0] == 200
    assert len(proxy.received) == 1
    native = {**_CLAUDE, "X-TokenPak-Count-Mode": "native"}
    assert _send(proxy, f"{_NAMED}/count_tokens", _claude("hi"), native)[0] == 200
    assert _sent(proxy)[1:] == [f"{_ANTHROPIC}/count_tokens"]


def test_the_bytes_and_headers_are_those_of_the_ordinary_route(proxy):
    raw = json.dumps(_claude("exact   bytes \u00e9"), indent=3).encode()
    headers = {**_CLAUDE, "X-Claude-Code-Session-Id": "s", "anthropic-beta": "one,two"}
    for path in (_ROOT, _NAMED):
        assert _send(proxy, path, raw, headers)[0] == 200
    ordinary, named = proxy.received
    assert named.content == ordinary.content == raw
    assert named.headers == ordinary.headers


def test_the_scan_of_the_sent_text_applies(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    secret = _claude("AWS key " + "AKIA" + "Z7Q4W8E2R5T9Y3U6")
    assert [_send(proxy, path, secret, _CLAUDE)[0] for path in (_ROOT, _NAMED)] == [403, 403]
    assert proxy.received == []


# ── Which credential leaves ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/p/anthropic/v1/messages", {**_CLAUDE, "Authorization": "Bearer another-one"}),
        ("/p/west/v1/chat/completions?api_key=second", _BEARER),
        ("/p/west/v1/chat/completions?api_key=tokenpak", {}),
    ],
)
def test_two_credentials_are_refused(proxy, monkeypatch, path, headers):
    monkeypatch.setenv("NAMED_WEST", "west-key")
    _configure(proxy, _custom("west", "https://gw.example.com/v1", "NAMED_WEST"))
    status, error = _send(proxy, path, _claude("hi"), headers)
    assert (status, error["type"], proxy.received) == (400, "ambiguous_credential", [])
    assert "second" not in error["message"] and "another-one" not in error["message"]


def test_a_placeholder_does_not_hide_a_second_line_with_a_key(proxy, monkeypatch):
    monkeypatch.setenv("NAMED_WEST", "west-key")
    _configure(proxy, _custom("west", "https://gw.example.com/v1", "NAMED_WEST"))
    for name in ("x-api-key", "Authorization"):
        for values in (("tokenpak", "client-key"), ("client-key", "tokenpak")):
            connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
            with closing(connection):
                body = json.dumps(_chat()).encode()
                connection.putrequest("POST", "/p/west/v1/chat/completions")
                connection.putheader("Content-Length", str(len(body)))
                for value in values:
                    connection.putheader(name, value)
                connection.endheaders(body)
                response = connection.getresponse()
                error = json.loads(response.read())["error"]
            assert (response.status, error["type"]) == (400, "duplicate_credential_header")
            assert "client-key" not in json.dumps(error)
    assert proxy.received == []


def test_a_placeholder_is_no_credential(proxy, monkeypatch):
    """A client that must have some key sends ``tokenpak``. It never leaves."""
    monkeypatch.setenv("NAMED_WEST", "west-key")
    monkeypatch.setattr(server, "_load_codex_credentials", lambda: ("sign-in", "account"))
    _configure(
        proxy,
        _custom("west", "https://gw.example.com/v1", "NAMED_WEST"),
        _custom("local", "http://127.0.0.1:18081/v1"),
    )
    placeholder = {"Authorization": "Bearer tokenpak"}
    assert _send(proxy, "/p/west/v1/chat/completions", _chat(), placeholder)[0] == 200
    assert proxy.received[0].headers["authorization"] == "Bearer west-key"
    assert _send(proxy, "/p/local/v1/chat/completions", _chat(), placeholder)[0] == 200
    assert "authorization" not in proxy.received[1].headers
    # ``openai`` is the API with a key. The ChatGPT sign-in is ``openai-codex``.
    assert _send(proxy, "/p/openai/v1/responses", {"input": "hi"}, placeholder)[0] == 401
    status, _error = _send(proxy, "/p/openai/v1/responses/resp_1", None, placeholder, "GET")
    assert status == 200
    assert "authorization" not in proxy.received[2].headers
    assert len(proxy.received) == 3


def test_the_credential_router_adds_no_stored_sign_in(proxy, monkeypatch):
    """It selects by host, and a Codex sign-in also names the host of the API."""
    stored = Credential(
        "codex", "openai", KIND_OAUTH, "test", "codex-cli", REFRESH_NONE, secret_ref="codex"
    )
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setattr("tokenpak.creds.router.discover_all", lambda: [stored])
    monkeypatch.setattr("tokenpak.creds.router.load_rules", list)
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "stored-sign-in")
    selected = {"Authorization": "Bearer tokenpak", "X-Tokenpak-Credential": "codex"}
    body = {"model": "gpt-4o", "input": "hi"}
    assert _send(proxy, "/p/openai/v1/responses", body, selected)[0] == 401
    assert _send(proxy, "/p/openai/v1/models", None, selected, "GET")[0] == 200
    assert [request.headers.get("authorization") for request in proxy.received] == [None]
    # The same request without a name gets it, so the router did have it to give.
    assert _send(proxy, "/v1/responses", body, selected)[0] == 200
    assert proxy.received[1].headers["authorization"] == "Bearer stored-sign-in"


# ── What the guard decides ───────────────────────────────────────────────────

#: What a caller can say about itself. None of it is proof, so none of it counts.
_CALLERS = {
    "interactive": {"X-TokenPak-Client": "claude-code"},
    "unknown": {},
    "claims-headless": {
        "X-TokenPak-Headless": "1",
        "X-TokenPak-Caller": "verified_headless",
        "X-TokenPak-Client": "claude-code-headless",
        "User-Agent": "claude-cli/2.0 (external, sdk-cli)",
    },
}


@pytest.mark.parametrize("path", [_ROOT, _NAMED])
@pytest.mark.parametrize("caller", _CALLERS)
def test_every_caller_is_held_on_every_route(proxy, guard, tmp_path, caller, path):
    """No rule says who can prove that no person waits, so nobody gets the advisory."""
    headers = {**_CLAUDE, **_CALLERS[caller]}
    pending = _hold(proxy, path, headers)
    assert pending
    assert _holds(tmp_path) == ["pending"]
    assert _send(proxy, path, _claude("yes"), headers)[0] == 200
    assert json.loads(proxy.received[0].content) == _claude(_LONG)
    assert _sent(proxy) == [_ANTHROPIC]
    assert _holds(tmp_path) == ["consumed"]


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
@pytest.mark.parametrize(("held", "other"), [(_ROOT, _NAMED), (_NAMED, _ROOT)])
def test_another_url_does_not_release_a_hold(proxy, guard, tmp_path, held, other, reply):
    pending = _hold(proxy, held)
    # The request itself again: still the same open question.
    assert _hold(proxy, other) == pending
    status, error = _send(proxy, other, _claude(reply), _CLAUDE)
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert _holds(tmp_path) == ["pending"]
    assert _rows(tmp_path, "SELECT count(*) FROM context_approvals") == [0]
    assert _send(proxy, held, _claude(reply), _CLAUDE)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [_claude(_LONG)]


def test_two_spellings_of_one_name_are_one_route(proxy, tmp_path):
    _hold(proxy, _NAMED)
    assert _send(proxy, "/p/Anthropic/v1/messages", _claude("yes"), _CLAUDE)[0] == 200
    assert _holds(tmp_path) == ["consumed"]


@pytest.mark.parametrize(("held", "other"), [(_ROOT, _NAMED), (_NAMED, _ROOT)])
def test_another_url_does_not_use_a_saved_approval(proxy, guard, tmp_path, held, other):
    _hold(proxy, held)
    assert _send(proxy, held, _claude("[TPK: allow=session max=$5] go"), _CLAUDE)[0] == 200
    left = "SELECT remaining_cost FROM context_approvals"
    before = _rows(tmp_path, left)
    assert len(before) == 1
    status, error = _send(proxy, other, _claude("more " + _LONG), _CLAUDE)
    assert (status, len(proxy.received)) == (402, 1)
    assert error["pending_id"]
    assert _rows(tmp_path, left) == before
    assert _send(proxy, other, _claude("no"), _CLAUDE)[0] == 200  # Drops that question.
    assert len(proxy.received) == 1


def test_another_endpoint_of_the_provider_does_not_use_a_saved_approval(proxy, guard, tmp_path):
    _configure(
        proxy,
        urls={"openai-chat": "https://chat.test", "openai-responses": "https://responses.test"},
    )
    chat, responses = "/p/openai/v1/chat/completions", "/p/openai/v1/responses"
    assert _send(proxy, chat, _chat(_LONG), _BEARER)[0] == 402
    assert _send(proxy, chat, _chat("[TPK: allow=session max=$5] go"), _BEARER)[0] == 200
    assert _send(proxy, chat, _chat("more " + _LONG), _BEARER)[0] == 200
    left = "SELECT remaining_cost FROM context_approvals"
    before = _rows(tmp_path, left)
    assert len(before) == 1
    other = {"model": "gpt-4o", "input": "more " + _LONG}
    assert _send(proxy, responses, other, _BEARER)[0] == 402
    assert {httpx.URL(url).host for url in _sent(proxy)} == {"chat.test"}
    assert _rows(tmp_path, left) == before


@pytest.mark.parametrize("state", ["saved", "due", "swept"])
@pytest.mark.parametrize(
    ("old", "new", "sent"),
    [
        ("https://a.example.com/v1", "https://b.example.com/v1", ("", "")),
        ("https://a.example.com/v1?team=blue", "https://a.example.com/v1?team=red", ("", "")),
        ("https://a.example.com/v1", "https://a.example.com/v1?team=red", ("", "")),
        # The client can send the parameter too. The one of the owner counts.
        (
            "https://a.example.com/v1?team=blue",
            "https://a.example.com/v1?team=red",
            ("?team=blue", "?team=red"),
        ),
        ("https://a.example.com/v1", "https://a.example.com/v1", ("", "?team=red")),
    ],
    ids=["host", "parameter", "new-parameter", "same-parameter-sent", "parameter-of-the-client"],
)
def test_an_approval_does_not_follow_a_name_to_another_address(
    proxy, tmp_path, old, new, sent, state
):
    """The owner gives the name another address and starts the proxy again."""
    more = _chat("more " + _LONG)
    path = "/p/west/v1/chat/completions" + sent[0]
    _configure(proxy, _custom("west", old))
    assert _send(proxy, path, _chat(_LONG), _BEARER)[0] == 402
    if state == "saved":
        assert _send(proxy, path, _chat("[TPK: allow=session] go"), _BEARER)[0] == 200
        assert _send(proxy, path, more, _BEARER)[0] == 200
    else:
        _expire(tmp_path, state == "swept")
        more = {**_chat(), "messages": _late_reply()["messages"]}
    before = _sent(proxy)
    _configure(proxy, _custom("west", new))
    assert _send(proxy, "/p/west/v1/chat/completions" + sent[1], more, _BEARER)[0] == 402
    assert _sent(proxy) == before
    # The new address has a hold of its own now. The old one still has its approval.
    _rows(tmp_path, "DELETE FROM pending_requests WHERE rowid > 1")
    _configure(proxy, _custom("west", old))
    assert _send(proxy, path, more, _BEARER)[0] == 200
    assert {httpx.URL(url).host for url in _sent(proxy)} == {"a.example.com"}
    assert not any("team=red" in url for url in _sent(proxy))


def test_the_saved_approval_counts_on_its_own_url_until_a_cancel_anywhere(proxy, tmp_path):
    _hold(proxy, _NAMED)
    assert _send(proxy, _NAMED, _claude("[TPK: allow=session] go"), _CLAUDE)[0] == 200
    assert _send(proxy, _NAMED, _claude("more " + _LONG), _CLAUDE)[0] == 200
    assert len(proxy.received) == 2
    assert _send(proxy, _ROOT, _claude("[TPK: cancel]"), _CLAUDE)[0] == 200
    assert _rows(tmp_path, "SELECT count(*) FROM context_approvals") == [0]
    assert _send(proxy, _NAMED, _claude("again " + _LONG), _CLAUDE)[0] == 402
    assert len(proxy.received) == 2


def test_a_used_directive_is_used_on_every_url(proxy, tmp_path):
    body = _claude("[TPK: allow=once] " + _LONG)
    assert _send(proxy, _ROOT, body, _CLAUDE)[0] == 200
    assert _send(proxy, _NAMED, body, _CLAUDE)[0] == 402
    assert len(proxy.received) == 1


def _late_reply() -> dict[str, Any]:
    late = _claude(_LONG)
    late["messages"] += [
        {"role": "assistant", "content": "The request is held. Proceed?"},
        {"role": "user", "content": "yes"},
    ]
    return late


def _expire(tmp_path, swept: bool) -> None:
    _rows(tmp_path, f"UPDATE pending_requests SET expires_at = {time.time() - 5}")
    if swept:
        assert PendingStore(str(tmp_path / "guard.db")).expire_old() == 1


@pytest.mark.parametrize("swept", [False, True], ids=["due", "swept"])
@pytest.mark.parametrize(
    ("held", "other"),
    [(_ROOT, _NAMED), (_NAMED, _ROOT), (_NAMED, "/p/anthropic/v1/messages/")],
)
def test_a_late_reply_approves_on_its_own_url_only(proxy, guard, tmp_path, held, other, swept):
    _hold(proxy, held)
    _expire(tmp_path, swept)
    if swept:
        # The sweep removes the address. What stays only tells two named routes apart.
        [mark] = _rows(tmp_path, "SELECT held_route FROM pending_requests")
        assert (mark == "") == (held == _ROOT)
        assert "anthropic" not in mark and "messages" not in mark
    late = _late_reply()
    assert _send(proxy, other, late, _CLAUDE)[0] == 402
    assert proxy.received == []
    assert _send(proxy, held, late, _CLAUDE)[0] == 200
    assert _sent(proxy) == [_ANTHROPIC]


@pytest.mark.parametrize("state", ["due", "swept", "swept-before"])
@pytest.mark.parametrize(
    "damage",
    [
        "changed",
        "[]",
        "[5]",
        '{"0": 1}',
        '"text"',
        "[[]]",
        '["changed"]',
        '["/x/#00"]',
        '["", ""]',
        '["", "", null]',
    ],
)
@pytest.mark.parametrize("path", [_ROOT, _NAMED])
def test_a_damaged_route_approves_no_late_reply(proxy, tmp_path, damage, state, path):
    _hold(proxy, path)
    if state == "swept-before":
        _expire(tmp_path, True)
    _rows(tmp_path, f"UPDATE pending_requests SET held_route = '{damage}'")
    if state != "swept-before":
        _expire(tmp_path, state == "swept")
    status, error = _send(proxy, path, _late_reply(), _CLAUDE)
    # It gets a hold of its own, and not the message about an internal error.
    assert status == 402 and error["pending_id"]
    assert proxy.received == []
    assert "consumed" not in _holds(tmp_path)


@pytest.mark.parametrize("path", [_ROOT, _NAMED])
def test_a_hard_stop_and_a_limit_of_the_user_hold_with_an_approval(proxy, monkeypatch, path):
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "2")
    approved = _claude("[TPK: allow=once] " + _LONG * 2)
    status, error = _send(proxy, path, approved, _CLAUDE)
    assert (status, error["type"]) == (402, "tokenpak_spend_guard_hard_blocked")
    assert proxy.received == []


def test_the_limit_for_background_agents_counts_a_named_route(proxy, monkeypatch):
    """The listener refuses before a worker starts, so it reads the path itself."""
    from tokenpak.proxy.tokenpak_guard import classifier

    seen: list[str] = []
    original = classifier.classify

    def classify(headers):
        seen.append(headers["X-Probe"])
        return original(headers)

    monkeypatch.setattr(classifier, "classify", classify)
    # ``west`` can have an address that ends in ``/v1``: the first of its paths is
    # then the same endpoint as ``/v1/messages``.
    others = ["/p/west/messages", "/p/west/v1/%6dessages", "/p/west/api/v1/messages?beta=true"]
    others += ["/" + _NAMED, "//" + _ROOT]  # The worker gets each with one slash.
    for path in (_ROOT, _NAMED, *others, "/p/openai/v1/chat/completions"):
        with closing(socket.create_connection(("127.0.0.1", proxy.port), timeout=10)) as client:
            head = f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Probe: {path}\r\n"
            client.sendall(f"{head}Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
            client.recv(1024)
    assert {_ROOT, _NAMED, *others} == set(seen)


# ── Where the rule of the route and the rule of the reply meet ───────────────

_PLAIN_RESPONSES, _NAMED_RESPONSES = "/v1/responses", "/p/openai/v1/responses"
_OTHER_URL = pytest.mark.parametrize(
    ("held", "other"),
    [(_PLAIN_RESPONSES, _NAMED_RESPONSES), (_NAMED_RESPONSES, _PLAIN_RESPONSES)],
    ids=["held-plain", "held-named"],
)


def _response(text: str, conversation: str) -> dict[str, Any]:
    return {"model": "gpt-4o", "input": text, "conversation": conversation}


def _guard_state(tmp_path) -> list[list[Any]]:
    """The holds and the saved approvals. The guard can note the words of a refused reply."""
    names = ("pending_requests", "context_approvals")
    with closing(sqlite3.connect(tmp_path / "guard.db")) as connection:
        return [connection.execute(f"SELECT * FROM {n} ORDER BY rowid").fetchall() for n in names]


@_OTHER_URL
@pytest.mark.parametrize("state", ["live", "due", "swept"])
@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
def test_a_reply_alone_needs_the_route_and_the_conversation(
    proxy, guard, tmp_path, held, other, state, reply
):
    assert _send(proxy, held, _response(_LONG, "conv_1"), _BEARER)[0] == 402
    if state != "live":
        _expire(tmp_path, state == "swept")
    before = _guard_state(tmp_path)
    for path, conversation in ((other, "conv_1"), (held, "conv_2"), (other, "conv_2")):
        assert _send(proxy, path, _response(reply, conversation), _BEARER)[0] == 402
        assert (proxy.received, _guard_state(tmp_path)) == ([], before)
    assert _send(proxy, held, _response(reply, "conv_1"), _BEARER)[0] == 200
    assert (_holds(tmp_path), len(proxy.received)) == (["consumed"], 1)


@_OTHER_URL
@pytest.mark.parametrize("swept", [False, True], ids=["live", "swept"])
@pytest.mark.parametrize("reply", ["no", "[TPK: cancel]"])
def test_a_stop_works_through_another_url_in_its_conversation_only(
    proxy, guard, tmp_path, held, other, swept, reply
):
    """It ends the hold and the saved approvals of every URL."""
    assert _send(proxy, held, _response("[TPK: allow=session] go", "conv_1"), _BEARER)[0] == 200
    assert _send(proxy, other, _response(_LONG, "conv_1"), _BEARER)[0] == 402
    if swept:
        _expire(tmp_path, True)
    before = _guard_state(tmp_path)
    assert _send(proxy, held, _response(reply, "conv_2"), _BEARER)[0] == 402
    assert _guard_state(tmp_path) == before
    assert _send(proxy, held, _response(reply, "conv_1"), _BEARER)[0] == 200
    assert _holds(tmp_path) == ["discarded"]
    assert _rows(tmp_path, "SELECT count(*) FROM context_approvals") == [0]
    assert len(proxy.received) == 1


@pytest.mark.parametrize("state", ["live", "due", "swept"])
@pytest.mark.parametrize("stop", ["no", "[TPK: cancel]"])
def test_two_agent_threads_on_two_named_routes(proxy, guard, tmp_path, state, stop):
    """An approval needs the thread and the route of its hold, and a stop only the thread."""
    chat = "/p/openai/v1/chat/completions"

    def send(thread: str, path: str, text: str) -> tuple[int, dict[str, Any]]:
        body = _chat(text) if path == chat else {"model": "gpt-4o", "input": text}
        headers = {**_BEARER, "session-id": "named", "thread-id": thread}
        return _send(proxy, path, body, headers)

    assert send("agent-a", _NAMED_RESPONSES, "a " + _LONG)[0] == 402
    assert send("agent-b", chat, "b " + _LONG)[0] == 402
    if state != "live":
        _rows(tmp_path, f"UPDATE pending_requests SET expires_at = {time.time() - 5}")
        if state == "swept":
            assert PendingStore(str(tmp_path / "guard.db")).expire_old() == 2
    waits = "expired" if state == "swept" else "pending"
    before = _guard_state(tmp_path)
    assert send("agent-a", chat, "yes")[0] == 402
    assert send("agent-b", _NAMED_RESPONSES, "yes")[0] == 402
    assert (proxy.received, _guard_state(tmp_path)) == ([], before)
    assert send("agent-b", chat, "yes")[0] == 200
    assert (_holds(tmp_path), len(proxy.received)) == ([waits, "consumed"], 1)
    send("agent-b", _NAMED_RESPONSES, stop)
    assert _holds(tmp_path) == [waits, "consumed"]
    assert send("agent-a", chat, stop)[0] == 200
    assert _holds(tmp_path) == ["discarded", "consumed"]
    assert not any(b"a word" in request.content for request in proxy.received)
