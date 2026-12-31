# SPDX-License-Identifier: Apache-2.0
"""An approved request goes where it was held for, or it is not sent.

The approval sends the stored body. Some providers name the model in the URL,
so the same body at another URL can use another model at another price.
"""

from __future__ import annotations

import gzip
import http.client
import json
import sqlite3
from contextlib import closing
from typing import Any

import httpx
import pytest

from tokenpak.creds.model import KIND_API_KEY, KIND_OAUTH, Credential
from tokenpak.proxy import config, tokenpak_guard
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

_GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/"
_VERTEX = (
    "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1"
    "/publishers/google/models/"
)
_AZURE = "https://example.openai.azure.com/openai/deployments/"
_OTHER_AZURE = "https://other.openai.azure.com/openai/"
_OPENAI = "https://api.openai.com/v1/chat/completions"
_ANTHROPIC = "https://api.anthropic.com/v1/messages"
_GATEWAY = "https://gw.example.com"
_ROUTE_HEADER = "X-TokenPak-Held-Route"
_FLASH, _PRO = "gemini-2.5-flash", "gemini-2.5-pro"
_LONG = "word " * 16_000
_API_KEY = {"x-api-key": "sk-" + "ant-api03-synthetic"}
_OAUTH = {"Authorization": "Bearer sk-" + "ant-oat01-synthetic"}
_BEARER = {"Authorization": "Bearer sk-" + "synthetic"}
_OPENAI_KEY = {"Authorization": "Bearer sk-" + "proj-" + "synthetic" * 4}
_GOOGLE_KEY = {"x-goog-api-key": "synthetic-" + "key"}
_MISMATCH = "tokenpak_guard_replay_route_mismatch"


def _gemini(text: str) -> dict[str, Any]:
    # The official clients can name the model in the body too.
    return {"model": _FLASH, "contents": [{"role": "user", "parts": [{"text": text}]}]}


def _chat(text: str, model: str = "gpt-4o") -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": text}]}


def _claude(text: str) -> dict[str, Any]:
    return {**_chat(text, "claude-sonnet-4-6"), "max_tokens": 64}


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy):
    recording_proxy._intercept_hosts = {
        "generativelanguage.googleapis.com",
        "us-central1-aiplatform.googleapis.com",
        "example.openai.azure.com",
        "other.openai.azure.com",
        "api.openai.com",
        "api.anthropic.com",
        "gw.example.com",
    }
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


def _send(proxy, url: str, body: dict[str, Any], headers: dict[str, str]):
    response = proxy.send("POST", url, body, {"X-TokenPak-Session": "route-session", **headers})
    try:
        return response.status, json.loads(response.body).get("error", {})
    except (ValueError, AttributeError):
        return response.status, {}


def _hold(proxy, url, body, headers) -> None:
    status, error = _send(proxy, url, body, headers)
    assert (status, len(proxy.received)) == (402, 0)
    assert error["pending_id"]


def _holds(tmp_path) -> list[str]:
    connection = sqlite3.connect(tmp_path / "guard.db")
    try:
        return [
            r[0] for r in connection.execute("SELECT status FROM pending_requests ORDER BY rowid")
        ]
    finally:
        connection.close()


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
@pytest.mark.parametrize(
    ("make", "held_url", "other_url", "held_headers", "other_headers"),
    [
        (
            _gemini,
            f"{_GOOGLE}{_FLASH}:generateContent",
            f"{_VERTEX}{_FLASH}:generateContent",
            _GOOGLE_KEY,
            _GOOGLE_KEY,
        ),
        (
            _chat,
            f"{_AZURE}gpt-4o/chat/completions",
            f"{_OTHER_AZURE}deployments/gpt-4o/chat/completions",
            _BEARER,
            _BEARER,
        ),
        (_chat, _OPENAI, f"{_AZURE}gpt-4o/chat/completions", _BEARER, _BEARER),
        (_claude, _ANTHROPIC, _ANTHROPIC, _API_KEY, _OAUTH),
        (
            _chat,
            f"{_GATEWAY}/v1/chat/completions?route=first",
            f"{_GATEWAY}/v1/chat/completions?route=second",
            _BEARER,
            _BEARER,
        ),
        (
            _chat,
            f"{_GATEWAY}/v1/chat/completions?alt=first",
            f"{_GATEWAY}/v1/chat/completions?alt=second",
            _BEARER,
            _BEARER,
        ),
        (
            _chat,
            f"{_GATEWAY}/v1/chat/completions",
            f"{_GATEWAY}/v1/chat/completions",
            _BEARER,
            _OPENAI_KEY,
        ),
        # Another spelling is another route: only the provider knows whether both are one.
        (
            _chat,
            f"{_GATEWAY}/v1/chat/completions?route=blue",
            f"{_GATEWAY}/v1/chat/completions%3Froute=blue",
            _BEARER,
            _BEARER,
        ),
        (
            _gemini,
            f"{_GOOGLE}{_FLASH}:generateContent",
            f"{_GOOGLE}gemini%2D2.5-flash:generateContent",
            _GOOGLE_KEY,
            _GOOGLE_KEY,
        ),
        (
            _gemini,
            f"{_GOOGLE}{_FLASH}:generateContent",
            f"{_GOOGLE}{_FLASH}:streamGenerateContent?alt=sse",
            _GOOGLE_KEY,
            _GOOGLE_KEY,
        ),
    ],
    ids=[
        "google-to-vertex",
        "azure-to-azure",
        "openai-to-azure",
        "key-to-subscription",
        "gateway-query",
        "gateway-alt",
        "gateway-vendor",
        "gateway-encoded-query",
        "spelling",
        "answer-format",
    ],
)
def test_an_approval_through_another_route_sends_nothing(
    proxy, guard, tmp_path, make, held_url, other_url, held_headers, other_headers, reply
):
    held = make(_LONG)
    _hold(proxy, held_url, held, held_headers)
    status, error = _send(proxy, other_url, make(reply), other_headers)
    assert (status, len(proxy.received)) == (402, 0)
    assert error["type"] == _MISMATCH
    assert "still waits" in error["message"]
    assert _holds(tmp_path) == ["pending"]
    # The advice of the message works, with the same reply.
    status, _error = _send(proxy, held_url, make(reply), held_headers)
    assert status == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]
    assert str(proxy.received[0].url) == held_url
    assert _holds(tmp_path) == ["consumed"]


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
@pytest.mark.parametrize(
    ("make", "url", "held_model", "other_model", "headers"),
    [
        (_gemini, _GOOGLE + "%s:generateContent", _FLASH, _PRO, _GOOGLE_KEY),
        (_gemini, _GOOGLE + "%s:streamGenerateContent?alt=sse", _FLASH, _PRO, _GOOGLE_KEY),
        (_gemini, _VERTEX + "%s:generateContent", _FLASH, _PRO, _BEARER),
        (_chat, _AZURE + "%s/chat/completions", "gpt-4o-mini", "gpt-4o", _BEARER),
    ],
    ids=["gemini", "gemini-stream", "vertex", "azure"],
)
def test_a_reply_through_the_url_of_another_model_does_not_approve(
    proxy, guard, tmp_path, make, url, held_model, other_model, headers, reply
):
    """The model in the URL is the scope of a hold, so the reply is a request of its own."""
    held = make(_LONG)
    _hold(proxy, url % held_model, held, headers)
    assert _send(proxy, url % other_model, make(reply), headers)[0] == 200
    assert len(proxy.received) == 1
    assert json.loads(proxy.received[0].content) != held
    assert _holds(tmp_path) == ["pending"]
    assert _send(proxy, url % held_model, make(reply), headers)[0] == 200
    assert json.loads(proxy.received[1].content) == held
    assert str(proxy.received[1].url) == url % held_model


def test_the_message_names_provider_and_host_only(proxy, guard):
    _hold(proxy, f"{_GOOGLE}{_FLASH}:generateContent?x=private", _gemini(_LONG), _GOOGLE_KEY)
    _status, error = _send(
        proxy, f"{_VERTEX}{_FLASH}:generateContent?x=private", _gemini("yes"), _GOOGLE_KEY
    )
    assert "generativelanguage.googleapis.com" in error["message"]
    assert "us-central1-aiplatform.googleapis.com" in error["message"]
    assert "private" not in json.dumps(error)
    assert "/v1" not in error["message"]
    assert "projects" not in error["message"]


def test_the_message_for_another_path_names_no_path(proxy, guard):
    _hold(proxy, _ANTHROPIC, _claude(_LONG), _API_KEY)
    other = "https://api.anthropic.com/private-name/v1/messages"
    _status, error = _send(proxy, other, _claude("yes"), _API_KEY)
    assert "another endpoint of anthropic (api.anthropic.com)" in error["message"]
    assert "private-name" not in json.dumps(error)


def test_a_hold_that_is_found_after_a_model_change_keeps_its_route(proxy, tmp_path):
    """A hook changes the model of the approval to the model of the hold."""
    held = _chat(_LONG)
    _hold(proxy, _OPENAI, held, _BEARER)
    proxy.request_hook = lambda body, model, trace: (
        body.replace(b"gpt-4o-mini", b"gpt-4o"),
        5,
        5,
        0,
    )
    other = f"{_OTHER_AZURE}v1/chat/completions"
    status, error = _send(proxy, other, _chat("yes", "gpt-4o-mini"), _BEARER)
    assert (status, len(proxy.received)) == (402, 0)
    assert error["type"] == _MISMATCH
    assert _holds(tmp_path) == ["pending"]
    assert _send(proxy, _OPENAI, _chat("yes", "gpt-4o-mini"), _BEARER)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]


def test_an_approval_at_a_google_gateway_needs_a_google_credential(proxy, guard, tmp_path):
    proxy.router.provider_urls["google"] = f"{_GATEWAY}/google"
    url, held = f"{_GATEWAY}/google/v1beta/models/{_FLASH}:generateContent", _gemini(_LONG)
    _hold(proxy, f"{url}?key=synthetic-first", held, {})
    status, error = _send(proxy, url, _gemini("yes"), _OPENAI_KEY)
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert _send(proxy, f"{url}?key=synthetic-second", _gemini("yes"), {})[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]
    assert b"synthetic-first" not in (tmp_path / "guard.db").read_bytes()


_ANTHROPIC_KEY = {"x-api-key": "sk-" + "ant-api03-" + "synthetic"}
_OPENROUTER = {"Authorization": "Bearer sk-" + "or-" + "synthetic"}
_OPAQUE = {"Authorization": "Bearer opaque-value"}
_SECOND_KEY = {"OpenAI-Api-Key": "sk-" + "proj-" + "second" * 4}
_SECOND_OPAQUE = {"OpenAI-Api-Key": "opaque-second"}
_CREDENTIALS = ("x-goog-api-key", "authorization", "x-api-key", "openai-api-key", "api-key")
_CHAT_GATEWAY, _MESSAGES = f"{_GATEWAY}/v1/chat/completions", f"{_GATEWAY}/v1/messages"
_GOOGLE_GATEWAY = f"{_GATEWAY}/google/v1beta/models/{_FLASH}:generateContent"
_GEMINI_URL = f"{_GOOGLE}{_FLASH}:generateContent"


def _sent_credentials(request) -> dict[str, str]:
    return {name: request.headers[name] for name in _CREDENTIALS if name in request.headers}


@pytest.mark.parametrize(
    ("url", "make", "keys", "extra"),
    [
        (_GOOGLE_GATEWAY, _gemini, _GOOGLE_KEY, _OPENAI_KEY),
        (_CHAT_GATEWAY, _chat, _OPENAI_KEY, _GOOGLE_KEY),
        (_CHAT_GATEWAY, _chat, {**_GOOGLE_KEY, **_OPENAI_KEY}, _ANTHROPIC_KEY),
        (_CHAT_GATEWAY, _chat, {**_OPENROUTER, **_SECOND_OPAQUE}, _GOOGLE_KEY),
        (_MESSAGES, _claude, _ANTHROPIC_KEY, _OPENAI_KEY),
        (_MESSAGES, _claude, {**_ANTHROPIC_KEY, **_OPENROUTER}, _GOOGLE_KEY),
        (_OPENAI, _chat, _OPENAI_KEY, _SECOND_KEY),
        (_GEMINI_URL, _gemini, _GOOGLE_KEY, _SECOND_OPAQUE),
        (_CHAT_GATEWAY, _chat, _OPAQUE, _SECOND_OPAQUE),
    ],
    ids=[
        "google",
        "openai",
        "google-and-openai",
        "openrouter-and-opaque",
        "anthropic",
        "anthropic-and-openrouter",
        "openai-host",
        "google-host",
        "opaque",
    ],
)
def test_an_approved_request_leaves_with_the_credentials_it_was_held_with(
    proxy, guard, tmp_path, url, make, keys, extra
):
    """The names count. No provider is guessed, and no other credential leaves."""
    proxy.router.provider_urls["google"] = f"{_GATEWAY}/google"
    held = make(_LONG)
    _hold(proxy, url, held, keys)
    if len(keys) == 2:
        # One of the held headers is missing: refused, and the hold stays.
        for name in keys:
            status, error = _send(proxy, url, make("yes"), {name: keys[name]})
            # A Google key alone does not fit this API of a gateway at all.
            assert status == 401 or (status, error["type"]) == (402, _MISMATCH)
        assert proxy.received == []
        assert _holds(tmp_path) == ["pending"]
    assert _send(proxy, url, make("yes"), {**keys, **extra})[0] == 200
    (sent,) = proxy.received
    assert json.loads(sent.content) == held
    assert _sent_credentials(sent) == {name.lower(): value for name, value in keys.items()}
    stored = (tmp_path / "guard.db").read_bytes()
    assert not [value for value in keys.values() if value.encode() in stored]


@pytest.mark.parametrize("other", [_OPENROUTER, _OPAQUE, _GOOGLE_KEY, {}])
def test_an_approval_needs_the_same_kind_of_credential(proxy, guard, tmp_path, other):
    _hold(proxy, _CHAT_GATEWAY, _chat(_LONG), _OPENAI_KEY)
    status, error = _send(proxy, _CHAT_GATEWAY, _chat("yes"), {"x-api-key": "opaque", **other})
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert "same kind of credential" in error["message"]
    assert _holds(tmp_path) == ["pending"]
    # Another key of the same kind is enough.
    second = {"Authorization": "Bearer " + _SECOND_KEY["OpenAI-Api-Key"]}
    assert _send(proxy, _CHAT_GATEWAY, _chat("yes"), second)[0] == 200


@pytest.mark.parametrize(
    "other", ["/v1/chat/completions?route=blue", "/v1/chat/completions/?route=%62lue"]
)
def test_the_address_is_compared_as_the_client_sent_it(monkeypatch, request, tmp_path, other):
    """The router writes the address of a custom provider again."""
    endpoint = "https://gw.example.com/v1"
    monkeypatch.setattr(config, "CUSTOM_PROVIDER_ROUTES", {"custom-gateway": endpoint})
    monkeypatch.setattr(config, "CUSTOM_PROVIDER_HOSTS", {endpoint: "custom-gateway"})
    proxy = request.getfixturevalue("proxy")
    url, keys = "/v1/chat/completions?route=%62lue", {**_OPAQUE, "Host": "gw.example.com"}
    held = _chat(_LONG)
    _hold(proxy, url, held, keys)
    status, error = _send(proxy, other, _chat("yes"), keys)
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert _holds(tmp_path) == ["pending"]
    assert _send(proxy, url, _chat("yes"), keys)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]


def test_the_token_of_the_proxy_is_no_credential_of_the_request(monkeypatch, proxy, guard):
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "proxy-token")
    own = {"Authorization": "Bearer proxy-token"}
    _hold(proxy, _ANTHROPIC, _claude(_LONG), {**_API_KEY, **own})
    assert _send(proxy, _ANTHROPIC, _claude("yes"), _API_KEY)[0] == 200
    assert _sent_credentials(proxy.received[0]) == _API_KEY


@pytest.mark.parametrize("agent", [{}, {"X-TokenPak-Agent": "builder"}], ids=["", "agent"])
@pytest.mark.parametrize("change", [lambda _h: {}, lambda h: json.loads(json.dumps(h))])
def test_a_wrapper_that_does_not_pass_the_headers_on_can_replay(monkeypatch, proxy, change, agent):
    original = tokenpak_guard.evaluate

    def evaluate(body, model, session_id, headers=None, **kwargs):
        return original(body, model, session_id, change(dict(headers)), **kwargs)

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    held, headers = _chat(_LONG), {**_BEARER, **agent}
    _hold(proxy, _OPENAI, held, headers)
    assert _send(proxy, _ANTHROPIC, _chat("yes"), headers)[1]["type"] == _MISMATCH
    assert _send(proxy, _OPENAI, _chat("yes"), headers)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]


def test_a_client_cannot_write_the_stored_route(proxy, guard, tmp_path):
    url = f"{_GOOGLE}{_FLASH}:generateContent"
    other = f"{_VERTEX}{_FLASH}:generateContent"
    spoofed = {**_GOOGLE_KEY, _ROUTE_HEADER: json.dumps([other, "api", ""])}
    _hold(proxy, url, _gemini(_LONG), spoofed)
    connection = sqlite3.connect(tmp_path / "guard.db")
    ((route,),) = connection.execute("SELECT held_route FROM pending_requests")
    connection.close()
    assert "generativelanguage" in route and "aiplatform" not in route
    assert _send(proxy, other, _gemini("yes"), spoofed)[1]["type"] == _MISMATCH
    assert _send(proxy, url, _gemini("yes"), _GOOGLE_KEY)[0] == 200
    assert _ROUTE_HEADER.lower() not in proxy.received[0].headers


def _make_earlier(tmp_path, model: str) -> None:
    """Change the stored hold to what an earlier version stored.

    It could name another model, and it kept a route header of the client.
    """
    connection = sqlite3.connect(tmp_path / "guard.db")
    with connection:
        (raw, route) = connection.execute(
            "SELECT raw_request_headers, held_route FROM pending_requests"
        ).fetchone()
        connection.execute(
            "UPDATE pending_requests SET raw_request_headers = ?, model = ?, held_route = ''",
            (json.dumps({**json.loads(raw), _ROUTE_HEADER: route}), model),
        )
    connection.close()


@pytest.mark.parametrize("model", [_FLASH, _PRO, ""], ids=["same", "other", "none"])
@pytest.mark.parametrize(
    "reply",
    [
        "yes",
        "[TPK: allow=once] go",
        "[TPK: allow=session] go",
        "[TPK: max=$0.001] yes",
    ],
)
def test_a_hold_of_an_earlier_version_is_never_sent(proxy, guard, tmp_path, reply, model):
    url, held = f"{_GOOGLE}{_FLASH}:generateContent", _gemini(_LONG)
    _hold(proxy, url, held, _GOOGLE_KEY)
    _make_earlier(tmp_path, model)
    status, error = _send(proxy, url, _gemini(reply), _GOOGLE_KEY)
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert "held by an earlier version" in error["message"]
    # The advice works.
    assert "Send the original request again" in error["message"]
    status, again = _send(proxy, url, held, _GOOGLE_KEY)
    assert status == 402
    assert again["pending_id"] != error["pending_id"]
    assert _holds(tmp_path) == ["retired", "pending"]
    assert _send(proxy, url, _gemini("yes"), _GOOGLE_KEY)[0] == 200
    assert [json.loads(r.content) for r in proxy.received] == [held]


def test_a_hold_that_cannot_be_dropped_is_not_called_dropped(monkeypatch, proxy, guard, tmp_path):
    resource = "projects/private-name/models/gemini-old"
    url, held = f"{_GOOGLE}{_FLASH}:generateContent", _gemini(_LONG)
    _hold(proxy, url, held, _GOOGLE_KEY)
    _make_earlier(tmp_path, resource)

    def fail(*_args):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    with monkeypatch.context() as patched:
        patched.setattr(PendingStore, "retire", fail)
        status, error = _send(proxy, url, _gemini("yes"), _GOOGLE_KEY)
    assert (status, error["type"], proxy.received) == (402, _MISMATCH, [])
    assert "was dropped" not in error["message"]
    assert "private-name" not in json.dumps(error)
    assert _holds(tmp_path) == ["pending"]
    # The advice works.
    assert "Approve it again" in error["message"]
    assert "was dropped" in _send(proxy, url, _gemini("yes"), _GOOGLE_KEY)[1]["message"]
    assert _send(proxy, url, held, _GOOGLE_KEY)[1]["pending_id"] != error["pending_id"]


def test_an_ordinary_request_reads_no_body_of_another_hold(monkeypatch, proxy, guard):
    _hold(proxy, _OPENAI, _chat(_LONG), _BEARER)
    models: list[Any] = []
    original = PendingStore.latest_hold

    def latest_hold(self, session_id, model=None, headers=None):
        models.append(model)
        return original(self, session_id, model=model, headers=headers)

    def fail(_data):
        raise AssertionError("read a stored body")

    monkeypatch.setattr(PendingStore, "latest_hold", latest_hold)
    monkeypatch.setattr(gzip, "decompress", fail)
    assert _send(proxy, _OPENAI, _chat("what is a hold?", "gpt-4o-mini"), _BEARER)[0] == 200
    assert set(models) == {"gpt-4o-mini"}


@pytest.mark.parametrize("model", [_FLASH, _PRO], ids=["same", "other"])
@pytest.mark.parametrize("reply", ["yes", "no", "Go on."])
def test_an_estimate_keeps_a_hold_of_an_earlier_version(proxy, guard, tmp_path, model, reply):
    url = f"{_GOOGLE}{_FLASH}:generateContent"
    _hold(proxy, url, _gemini(_LONG), _GOOGLE_KEY)
    _make_earlier(tmp_path, model)

    def rows():
        with closing(sqlite3.connect(tmp_path / "guard.db")) as db:
            return db.execute("SELECT * FROM pending_requests").fetchall()

    before = rows()
    _send(proxy, url, _gemini(f"[TPK: estimate=on] {reply}"), _GOOGLE_KEY)
    assert (proxy.received, rows()) == ([], before)


def test_a_hold_of_an_earlier_version_does_not_stop_another_request(proxy, guard, tmp_path):
    url = f"{_GOOGLE}{_FLASH}:generateContent"
    _hold(proxy, url, _gemini(_LONG), _GOOGLE_KEY)
    _make_earlier(tmp_path, _PRO)
    assert _send(proxy, url, _gemini("what is a hold?"), _GOOGLE_KEY)[0] == 200
    assert len(proxy.received) == 1


def test_no_claim_takes_a_hold_of_an_earlier_version(tmp_path, proxy):
    _hold(proxy, _OPENAI, _chat(_LONG), _BEARER)
    _make_earlier(tmp_path, "gpt-4o")
    store = PendingStore(str(tmp_path / "guard.db"))
    held = store.get_by_session("route-session")
    assert store.consume(held.pending_id) is None
    assert not ContextApprovals(store.path).consume_held("key", "reply", held.pending_id)
    assert _holds(tmp_path) == ["pending"]


def _post_lines(proxy, body: dict[str, Any], lines: list[tuple[str, str]]) -> int:
    """Send with these header lines, which a mapping cannot repeat."""
    data = json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        connection.putrequest("POST", "/v1/messages")
        for name, value in [*lines, ("Content-Length", str(len(data)))]:
            connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


@pytest.mark.parametrize(
    "betas",
    [["claude-code-20250219,oauth-2025-04-20"], ["oauth-2025-04-20", "claude-code-20250219"]],
    ids=["one-line", "two-lines"],
)
def test_an_approved_request_has_each_held_header_once(monkeypatch, proxy, guard, betas):
    lines = [
        ("Content-Type", "application/json"),
        ("X-TokenPak-Session", "route-session"),
        ("anthropic-version", "2023-06-01"),
        ("User-Agent", "claude-cli/2.0.0 (external, cli)"),
        ("X-Stainless-Lang", "js"),
        *_API_KEY.items(),
        *(("anthropic-beta", value) for value in betas),
    ]
    held = _claude(_LONG)
    assert _post_lines(proxy, held, lines) == 402
    other = [("anthropic-beta", "other-2025-01-01"), ("X-Stainless-Lang", "python")]
    kept = [line for line in lines if line[0] not in ("anthropic-beta", "X-Stainless-Lang")]
    assert _post_lines(proxy, _claude("yes"), [*kept, *other]) == 200
    # The same request without the guard shows what the provider must get.
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    assert _post_lines(proxy, held, lines) == 200
    approved, direct = (
        sorted((k.lower(), v) for k, v in request.headers.multi_items())
        for request in proxy.received
    )
    assert json.loads(proxy.received[0].content) == held
    assert ("anthropic-beta", ",".join(betas)) in direct
    varying = ("x-request-id",)
    assert [h for h in approved if h[0] not in varying] == [
        h for h in direct if h[0] not in varying
    ]


@pytest.mark.parametrize(
    "approval",
    [
        {"x-tokenpak-credential": "openai-env-pool-0"},
        {"X-Tokenpak-Credential": "openai-env-pool-1"},
        {},
        _OPENAI_KEY,
    ],
    ids=["same", "other", "none", "own-key"],
)
@pytest.mark.parametrize("found_after_change", [False, True], ids=["at-once", "after-a-change"])
def test_an_approved_request_keeps_the_credential_that_it_named(
    proxy, monkeypatch, found_after_change, approval
):
    """The held request goes out with its entry of the key pool, whatever the approval names."""
    keys = ["sk-" + name * 6 for name in ("first", "second")]
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setenv("OPENAI_KEY_POOL", ",".join(keys))
    held, reply_model = _chat(_LONG), "gpt-4o"
    _hold(proxy, _OPENAI, held, {"X-Tokenpak-Credential": "openai-env-pool-0"})
    if found_after_change:
        reply_model = "gpt-4o-mini"
        proxy.request_hook = lambda body, model, trace: (
            body.replace(b"gpt-4o-mini", b"gpt-4o"),
            5,
            5,
            0,
        )
    assert _send(proxy, _OPENAI, _chat("yes", reply_model), approval)[0] == 200
    (sent,) = proxy.received
    assert json.loads(sent.content) == held
    assert _sent_credentials(sent) == {"authorization": f"Bearer {keys[0]}"}


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_dlp_never_changes_a_request_that_was_approved(
    proxy, monkeypatch, tmp_path, named, wrapped
):
    """The approval is for these bytes, and they can leave with a sign-in that the
    credential of the approval does not show."""
    if wrapped:
        evaluate = tokenpak_guard.evaluate
        monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: evaluate(*a, **k))
    url = "https://api.openai.com/v1/responses"
    login = Credential(
        "codex", "openai", KIND_OAUTH, "test", "codex_cli", scope_hosts=("api.openai.com",)
    )
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setattr("tokenpak.creds.router.discover_all", lambda: [login])
    monkeypatch.setattr("tokenpak.creds.router.load_rules", list)
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "codex-login")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    held = {"model": "gpt-4o", "input": "key AKIA" + "IOSFODNN7" + "ABCDEFG " + _LONG}
    headers = {**_OPENAI_KEY, "X-Tokenpak-Credential": "codex"} if named else {}
    _hold(proxy, url, held, headers)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    reply = {"model": "gpt-4o", "input": "yes"}
    for approval in (_OPENAI_KEY, headers):
        assert _send(proxy, url, reply, approval)[0] == 403
    assert (proxy.received, _holds(tmp_path)) == ([], ["pending"])
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert _send(proxy, url, reply, _OPENAI_KEY)[0] == 200
    (sent,) = proxy.received
    assert json.loads(sent.content) == held
    assert _sent_credentials(sent) == {"authorization": "Bearer codex-login"}


def test_what_redaction_leaves_alone_does_not_stop_an_approval(proxy, monkeypatch):
    """Thinking and the sign-in of an MCP server go out as they are, held or not."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    server = {"type": "url", "url": "https://mcp.example", "name": "m"}
    held = _claude(_LONG)
    held["mcp_servers"] = [{**server, "authorization_token": secret}]
    value = "hunter2" + "Xy7" * 4
    password = f"password = '{value}'"  # A complete key there would refuse.
    thinking = {"type": "thinking", "thinking": f"user sent {password}", "signature": "s"}
    held["messages"] += [
        {"role": "assistant", "content": [thinking, {"type": "text", "text": "ok"}]},
        {"role": "user", "content": "go on"},
    ]
    _hold(proxy, _ANTHROPIC, held, _API_KEY)
    assert _send(proxy, _ANTHROPIC, _claude("yes"), _API_KEY)[0] == 200
    assert json.loads(proxy.received[0].content) == held


def test_a_request_that_was_redacted_before_the_hold_can_be_approved(proxy, monkeypatch):
    """Redaction leaves its own marks alone, so the held request does not change again."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    secrets = ("AKIA" + "IOSFODNN7" + "ABCDEFG", "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8")
    text = f"key {secrets[0]} token={secrets[1]} mail jane.doe@example.org password=hunter2x "
    _hold(proxy, _OPENAI, _chat(text + _LONG), _OPENAI_KEY)
    assert _send(proxy, _OPENAI, _chat("yes"), _OPENAI_KEY)[0] == 200
    (sent,) = proxy.received
    assert b"[REDACTED:" in sent.content
    assert not any(secret.encode() in sent.content for secret in secrets)


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("client", ["bearer", "google", "google-only"])
def test_the_credential_of_an_approval_is_resolved_once(proxy, monkeypatch, client, wrapped):
    """A provider that fails at the second lookup must not leave the unused token in place."""
    if wrapped:
        evaluate = tokenpak_guard.evaluate
        monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: evaluate(*a, **k))
    key = Credential(
        "mine", "openai", KIND_API_KEY, "test", "user-config", scope_hosts=("api.openai.com",)
    )
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setattr("tokenpak.creds.router.discover_all", lambda: [key])
    monkeypatch.setattr("tokenpak.creds.router.load_rules", list)
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "configured")
    headers = {"Authorization": "Bearer unused"} if client == "bearer" else dict(_GOOGLE_KEY)
    if client != "google-only":
        headers["X-Tokenpak-Credential"] = "mine"
    _hold(proxy, _OPENAI, _chat(_LONG), headers)
    answers = iter(["configured"])
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: next(answers, None))
    assert _send(proxy, _OPENAI, _chat("yes"), headers)[0] == 200
    assert _sent_credentials(proxy.received[0]) == {"authorization": "Bearer configured"}
