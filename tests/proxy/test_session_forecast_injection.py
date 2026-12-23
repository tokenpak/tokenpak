# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the optional client-return session-economics decoration.

Covers: the feature flag defaults off; marker wrap/detect/strip is
idempotent and a byte-identical no-op when absent; response decoration
touches only the client-facing copy; request scrub only ever activates on
assistant-authored content and is a no-op when the marker is absent.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import tracemalloc
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy import session_forecast_injection as inj


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("TOKENPAK_SESSION_FORECAST_INJECTION", raising=False)
    monkeypatch.setattr("tokenpak.core.config.load_config", lambda: {}, raising=False)
    assert inj.is_injection_enabled() is False


def test_env_var_enables_and_disables(monkeypatch):
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "1")
    assert inj.is_injection_enabled() is True
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "0")
    assert inj.is_injection_enabled() is False


def test_config_file_key_enables_when_env_unset(monkeypatch):
    monkeypatch.delenv("TOKENPAK_SESSION_FORECAST_INJECTION", raising=False)
    monkeypatch.setattr(
        "tokenpak.core.config.load_config",
        lambda: {"session_forecast_injection": {"enabled": True}},
    )
    assert inj.is_injection_enabled() is True


def test_wrap_contains_and_strip_round_trip():
    original = "just the assistant's answer."
    wrapped = original + inj.wrap_marker("session economics: cost $0.42")
    assert inj.contains_marker(wrapped)
    assert not inj.contains_marker(original)
    stripped = inj.strip_markers(wrapped)
    assert stripped == original


def test_strip_is_idempotent_and_noop_when_absent():
    plain = "no marker here at all"
    assert inj.strip_markers(plain) is plain  # identity, not just equality
    wrapped = plain + inj.wrap_marker("x")
    once = inj.strip_markers(wrapped)
    twice = inj.strip_markers(once)
    assert once == twice == plain


def test_marker_survives_across_multiple_appends_and_strips_all():
    """Defensive: even if two envelopes were ever concatenated, strip
    removes every occurrence, never leaving a partial marker behind."""
    text = "answer" + inj.wrap_marker("a") + inj.wrap_marker("b")
    stripped = inj.strip_markers(text)
    assert stripped == "answer"
    assert inj.MARKER_OPEN_PREFIX not in stripped


# ---------------------------------------------------------------------------
# Response decoration — client copy only
# ---------------------------------------------------------------------------


def _resp(text: str) -> bytes:
    return json.dumps(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
        }
    ).encode()


def test_decorate_response_body_appends_to_last_text_block():
    original = _resp("the answer")
    decorated = inj.decorate_response_body(original, "session economics: cost $1.00")
    assert decorated != original
    data = json.loads(decorated)
    text = data["content"][-1]["text"]
    assert text.startswith("the answer")
    assert inj.contains_marker(text)
    assert inj.strip_markers(text) == "the answer"


def test_decorate_response_body_never_mutates_input_object():
    original = _resp("the answer")
    before = bytes(original)
    inj.decorate_response_body(original, "line")
    assert original == before  # same bytes, unmutated


def test_decorate_response_body_is_noop_on_bad_shape():
    not_json = b"not json at all"
    assert inj.decorate_response_body(not_json, "line") is not_json
    no_content = json.dumps({"type": "message"}).encode()
    assert inj.decorate_response_body(no_content, "line") is no_content
    empty_blocks = json.dumps({"content": []}).encode()
    assert inj.decorate_response_body(empty_blocks, "line") is empty_blocks


def test_decorate_response_body_fails_open_on_valid_non_object_json():
    for original in (b"[]", b"null", b"true", b"1", b'"text"'):
        assert inj.decorate_response_body(original, "line") is original


def test_maybe_decorate_response_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "0")
    original = _resp("the answer")
    out = inj.maybe_decorate_response(original, session_id="s1", db_path="/nonexistent")
    assert out is original


def test_maybe_decorate_response_noop_without_session_id(monkeypatch):
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "1")
    original = _resp("the answer")
    out = inj.maybe_decorate_response(original, session_id="", db_path="/nonexistent")
    assert out is original


def test_maybe_decorate_response_fails_open_on_build_error(monkeypatch):
    """Even enabled with a resolvable session id, any internal failure
    building/rendering the economics summary must forward bytes unchanged."""
    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", "1")

    def _boom(*a, **kw):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr("tokenpak.proxy.forecast_endpoint._build_session_economics_response", _boom)
    original = _resp("the answer")
    out = inj.maybe_decorate_response(original, session_id="s1", db_path="/nonexistent")
    assert out is original


# ---------------------------------------------------------------------------
# Request-side scrub
# ---------------------------------------------------------------------------


def _req(messages: list[dict]) -> bytes:
    return json.dumps({"model": "m", "max_tokens": 32, "messages": messages}).encode()


def test_scrub_is_identity_object_when_marker_absent():
    body = _req([{"role": "user", "content": "hi"}])
    assert inj.scrub_request_body(body) is body


def test_scrub_removes_marker_from_assistant_string_content():
    decorated_text = "prior answer" + inj.wrap_marker("session economics: cost $1.00")
    body = _req(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": decorated_text},
            {"role": "user", "content": "follow up"},
        ]
    )
    out = inj.scrub_request_body(body)
    data = json.loads(out)
    assert data["messages"][1]["content"] == "prior answer"
    assert inj.MARKER_OPEN_PREFIX not in out.decode()


def test_scrub_removes_marker_from_assistant_content_blocks():
    decorated_text = "prior answer" + inj.wrap_marker("session economics: cost $1.00")
    body = _req(
        [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": decorated_text}],
            }
        ]
    )
    out = inj.scrub_request_body(body)
    data = json.loads(out)
    assert data["messages"][0]["content"][0]["text"] == "prior answer"


def test_scrub_never_touches_user_role_content():
    """A marker string a user typed themselves is left alone — scrub only
    ever strips content from assistant-authored messages."""
    body = _req([{"role": "user", "content": "look: " + inj.wrap_marker("fake")}])
    out = inj.scrub_request_body(body)
    assert out is body


def test_scrub_is_idempotent_across_repeated_turns():
    decorated_text = "prior answer" + inj.wrap_marker("line")
    body = _req([{"role": "assistant", "content": decorated_text}])
    once = inj.scrub_request_body(body)
    twice = inj.scrub_request_body(once)
    assert once == twice
    assert json.loads(once)["messages"][0]["content"] == "prior answer"


def test_scrub_fails_open_on_unparseable_body_containing_marker_bytes():
    garbage = b"{not json but contains [TP-ECON marker text"
    assert inj.scrub_request_body(garbage) is garbage


def test_scrub_fails_open_on_valid_non_object_json_containing_marker_bytes():
    for body in (
        b'"[TP-ECON valid-json-string"',
        b'["[TP-ECON valid-json-list"]',
    ):
        assert inj.scrub_request_body(body) is body


# The envelope is cut out of the raw bytes: nothing else in the body changes.

_LINE = "cost $1.25 · burn ~3.1k/turn est ↑ rising · guard runway ~7 turns"
_UNUSUAL = (
    '{ "model" : "claude-sonnet-4-6",\n\t"max_tokens":32, "seed": 123456789012345678901234567890,'
    ' "temperature": 1.0E+0, "x": 0.10000000000000000001, "x": 2,\r\n "messages": [\n'
    '  {"role":"user","content":"I saw USERMARK \\u00e9\\/ é"},\n'
    '  {"content":[{"type":"thinking","thinking":"a\\u000ab","signature":"Zm9v+/8="},'
    ' {"type":"text", "cache_control":{"type":"ephemeral"}, "text":"path C:\\\\MARK" }],'
    ' "role":"assistant"},\n'
    '  {"role":"assistant","content":"\\ud83d\\ude00 \\"done\\"MARK tail","content":"twoMARK"},\n'
    '  {"role":"user","content":[{"type":"tool_result","content":"USERMARK"}]}\n ] }\n'
)


def _bodies(marker: str) -> tuple[bytes, bytes]:
    """The unusual request with ``marker`` in it, and the same request after the cut."""
    kept = _UNUSUAL.replace("USERMARK", "USER" + "@")
    return tuple(
        kept.replace("MARK", ours).replace("USER@", marker).encode() for ours in (marker, "")
    )


@pytest.mark.parametrize(
    "marker",
    [
        json.dumps(inj.wrap_marker(_LINE))[1:-1],
        json.dumps(inj.wrap_marker(_LINE), ensure_ascii=False)[1:-1],
        json.dumps(inj.wrap_marker(_LINE))[1:-1].replace("/TP", "\\/TP"),
        json.dumps(inj.wrap_marker(_LINE))[1:-1]
        .replace("\\n", "\\u000A")
        .replace("/TP", "\\u002fTP"),
        json.dumps(inj.wrap_marker(_LINE) * 2)[1:-1],
        json.dumps(inj.wrap_marker(_LINE))[1:-1].replace("v=1", "v\\u003d1"),
        "\\n\\n[TP-ECON "
        + "".join(f"\\u{ord(char):04X}" for char in inj.wrap_marker(_LINE).split("ECON ", 1)[1]),
    ],
    ids=[
        "as-written",
        "utf-8",
        "escaped-slash",
        "unicode-escapes",
        "twice",
        "escaped-equals-sign",
        "all-escaped-after-the-prefix",
    ],
)
def test_scrub_cuts_only_the_envelope_out_of_the_raw_bytes(marker):
    body, expected = _bodies(marker)
    assert json.loads(body)["messages"][1]["content"][1]["text"].startswith(
        "path C:\\\n\n[TP-ECON "
    )
    assert inj.scrub_request_body(body) == expected
    assert inj.scrub_request_body(b"\xef\xbb\xbf" + body) == b"\xef\xbb\xbf" + expected
    assert inj.scrub_request_body(expected) is expected


@pytest.mark.parametrize(
    "text",
    [
        "Literal [TP-ECON prefix here",
        "TokenPak writes [TP-ECON v=1] and [/TP-ECON].",
        "an open one\n\n[TP-ECON v=1]\ncost $1\nmore",
        "\\n\n[TP-ECON v=1]\ncost $1\n[/TP-ECON]",
        "\n\n[TP-ECON v=1]\ncost $1\\n[/TP-ECON]",
    ],
)
def test_scrub_keeps_assistant_text_that_is_not_a_complete_envelope(text):
    body = _req([{"role": "assistant", "content": text}])
    assert inj.scrub_request_body(body) is body


def test_scrub_of_an_unfinished_envelope_does_not_grow_with_the_text():
    line = json.dumps("\n\n[TP-ECON v=1]\n" + 'say "x" ' * 65536)
    body = b'{"messages":[{"role":"assistant","content":' + line.encode() + b"}]}"
    tracemalloc.start()
    try:
        assert inj.scrub_request_body(body) is body
        assert tracemalloc.get_traced_memory()[1] < 5 * len(body)
    finally:
        tracemalloc.stop()


_KEY = {"x-api-key": "sk-ant-" + "api03-not-real"}
_LOGIN = {"Authorization": "Bearer sk-ant-" + "oat01-not-real"}
_CLAUDE_CODE = {"User-Agent": "claude-cli/2.1.0 (external, cli)", "x-claude-code-session-id": "s1"}


@pytest.mark.parametrize("setting", ["0", "1"])
@pytest.mark.parametrize(
    "headers, mode",
    [
        ({**_CLAUDE_CODE, **_LOGIN}, "hybrid"),
        ({**_CLAUDE_CODE, **_KEY}, "hybrid"),
        (_LOGIN, "hybrid"),
        (_KEY, "transparent"),
    ],
    ids=["claude-code-login", "claude-code-key", "subscription", "transparent"],
)
def test_old_envelope_does_not_reach_the_provider_on_a_byte_exact_route(
    recording_proxy, monkeypatch, headers, mode, setting
):
    from tokenpak.proxy import server
    from tokenpak.security.dlp import DLPScanner

    monkeypatch.setenv("TOKENPAK_SESSION_FORECAST_INJECTION", setting)
    recording_proxy.compilation_mode = mode
    answer = _resp("the answer")
    recording_proxy.answer = lambda request: httpx.Response(
        200, content=answer, headers={"Content-Type": "application/json"}
    )
    seen = []
    plan_id, scan = server.extract_tip_plan_id, DLPScanner.scan_request_text
    monkeypatch.setattr(
        server, "extract_tip_plan_id", lambda h, body, r: seen.append(body) or plan_id(h, body, r)
    )
    monkeypatch.setattr(
        DLPScanner,
        "scan_request_text",
        lambda self, text, *a, **k: seen.append(text.encode()) or scan(self, text, *a, **k),
    )
    body, expected = _bodies(json.dumps(inj.wrap_marker(_LINE))[1:-1])
    headers = {"anthropic-version": "2023-06-01", **headers}

    reply = recording_proxy.send("POST", "/v1/messages", body, headers)
    assert reply.status == 200
    assert reply.body == answer
    assert recording_proxy.received[0].content == expected
    assert recording_proxy.received[0].headers["content-length"] == str(len(expected))
    assert len(seen) >= 2 and set(seen) == {expected}

    zipped = {**headers, "Content-Encoding": "gzip"}
    recording_proxy.send("POST", "/v1/messages", gzip.compress(body), zipped)
    assert recording_proxy.received[1].content == expected
    assert "content-encoding" not in recording_proxy.received[1].headers

    # Without an envelope of ours the bytes are the bytes of the client.
    recording_proxy.send("POST", "/v1/messages", expected, headers)
    assert recording_proxy.received[2].content == expected
    packed = gzip.compress(expected)
    recording_proxy.send("POST", "/v1/messages", packed, zipped)
    recorded = recording_proxy.received[3]
    assert recorded.headers["content-encoding"] == "gzip"
    assert b"".join(recorded.stream) == packed


@pytest.mark.parametrize("kind", ["websocket", "async"])
def test_old_envelope_is_cut_on_the_other_servers(monkeypatch, kind):
    body, expected = _bodies(json.dumps(inj.wrap_marker(_LINE))[1:-1])
    sent = []

    class Stop(Exception):
        pass

    if kind == "websocket":
        from tokenpak.proxy import websocket as ws

        class Connection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path, body, headers):
                sent.append(body)
                raise OSError("stop here")

        class Socket:
            request = SimpleNamespace(path="/ws", headers=_LOGIN)

            async def recv(self):
                return body.decode()

            async def send(self, message):
                pass

            async def close(self, *args):
                pass

        monkeypatch.setattr(ws.http.client, "HTTPSConnection", Connection)
        asyncio.run(ws._ws_handler(Socket(), lambda b: (b, 1, 1, 0)))
    else:
        from tokenpak.proxy import server_async

        def first_use(*, body, headers, target_url, method):
            sent.append(body)
            raise Stop

        async def read():
            return body

        monkeypatch.setattr(server_async, "_ps", lambda: None)
        monkeypatch.setattr(server_async.UpstreamRetryPolicy, "from_env", first_use)
        request = SimpleNamespace(method="POST", headers={}, body=read)
        with pytest.raises(Stop):
            asyncio.run(
                server_async._forward_request(request, "https://api.anthropic.com/v1/messages")
            )
    assert sent == [expected]
