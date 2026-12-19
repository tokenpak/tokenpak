# SPDX-License-Identifier: Apache-2.0
"""Spend Guard with Gemini requests, through the request path of the proxy."""

import base64
import json
import sqlite3
from contextlib import closing
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.models import get_rates
from tokenpak.proxy import circuit_breaker, server
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.router import ProviderRouter, path_model
from tokenpak.proxy.spend_guard import usage_anchor
from tokenpak.proxy.spend_guard.estimator import estimate, measure
from tokenpak.proxy.spend_guard.intent import approval_fingerprint, approval_turn
from tokenpak.proxy.spend_guard.tip_header import parse_and_strip_tip_header
from tokenpak.proxy.streaming import iter_sse_events

MODEL = "gemini-2.5-pro"
HOST = "https://generativelanguage.googleapis.com"
PLAIN = f"{HOST}/v1beta/models/{MODEL}:generateContent"
LIST = f"{HOST}/v1beta/models/{MODEL}:streamGenerateContent"
EVENTS = LIST + "?alt=sse"
LARGE = "word " * 7_600  # 9,500 tokens in a window of 10,000


def user(*parts):
    return {"role": "user", "parts": [{"text": p} if isinstance(p, str) else p for p in parts]}


def model(*parts):
    return {**user(*parts), "role": "model"}


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    usage_anchor.reset_for_testing()
    assert monitor_module._stop_db_write_queue(timeout=3)
    for name, kind in (
        ("_registry", circuit_breaker.CircuitBreakerRegistry),
        ("_rl_registry", circuit_breaker.RateLimitCircuitBreakerRegistry),
    ):
        monkeypatch.setattr(circuit_breaker, name, kind())
    config = tmp_path / "config.json"
    guard = {
        "enabled": True,
        "audit_db_path": str(tmp_path / "guard.db"),
        "rolling_caps_enabled": False,
    }
    config.write_text(json.dumps({"spend_guard": guard}))
    for key, value in {
        "TOKENPAK_HOME": str(tmp_path / "state"),
        "TOKENPAK_CONFIG": str(config),
        "TOKENPAK_CAPSULE_BUILDER": "0",
        "TOKENPAK_UPSTREAM_RETRIES": "1",
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda _: 10_000
    )
    sent, counted = [], [5]

    def provider(request):
        sent.append(json.loads(request.content))
        answer = {
            "candidates": [{"content": model("hi"), "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": counted[0],
                "candidatesTokenCount": 10,
                "thoughtsTokenCount": 20,
            },
        }
        url, raw = str(request.url), json.dumps(answer).encode()
        if ":generateContent" in url:
            return httpx.Response(200, json=answer)
        kind, raw = (
            ("text/event-stream", b"data: " + raw + b"\r\n\r\n")
            if "alt=sse" in url
            else ("application/json", b"[" + raw + b"\n]\n")
        )
        return httpx.Response(200, stream=httpx.ByteStream(raw), headers={"content-type": kind})

    running = server.ProxyServer(port=0)
    running._connection_pool._make_client = lambda *_, **__: httpx.Client(
        transport=httpx.MockTransport(provider)
    )

    def send(*contents, url=PLAIN, **more):
        raw = json.dumps({"contents": list(contents), **more}).encode()
        handler = object.__new__(server._ProxyHandler)
        handler.server = SimpleNamespace(proxy_server=running)
        handler.headers = Message()
        for key, value in {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "Authorization": "Bearer synthetic-only",
            "X-TokenPak-Session": "fixture",
        }.items():
            handler.headers[key] = value
        handler.path, handler.client_address = url, ("127.0.0.1", 12345)
        handler.rfile, handler.wfile = BytesIO(raw), BytesIO()
        statuses = []
        handler.send_response = lambda status, *_: statuses.append(status)
        handler.send_header = lambda *_: None
        handler.end_headers = lambda: None
        handler._proxy_to(url, "POST")
        assert running.monitor.flush(timeout=3)
        return statuses[-1], handler.wfile.getvalue()

    yield SimpleNamespace(
        send=send, sent=sent, counted=counted, ledger=str(tmp_path / "monitor.db")
    )
    running.stop()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None
    usage_anchor.reset_for_testing()


@pytest.mark.parametrize("url", [PLAIN, EVENTS, LIST])
@pytest.mark.parametrize("merged", [False, True])
def test_a_large_request_waits_for_a_yes(proxy, url, merged):
    status, body = proxy.send(user(LARGE), url=url)
    assert status == 402 and proxy.sent == []
    assert json.loads(body)["error"]["type"] == "tokenpak_spend_guard_blocked"
    reply = [user(LARGE, "yes")] if merged else [user(LARGE), user("yes")]
    assert proxy.send(*reply, url=url)[0] == 200
    assert proxy.sent == [{"contents": [user(LARGE)]}]


@pytest.mark.parametrize("url", [PLAIN, EVENTS, LIST])
def test_the_ledger_has_the_model_and_the_count_of_the_provider(proxy, url):
    proxy.counted[0] = 2_000
    assert proxy.send(user("hello"), url=url)[0] == 200
    columns = "model, provider_input_tokens, provider_output_tokens, estimated_cost"
    with closing(sqlite3.connect(proxy.ledger)) as conn:
        ((name, *counts, cost),) = conn.execute(f"SELECT {columns} FROM requests")
    rates = get_rates(MODEL)
    assert (name, counts) == (MODEL, [2_000, 30])
    assert cost == pytest.approx((2_000 * rates["input"] + 30 * rates["output"]) / 1e6)


@pytest.mark.parametrize("directive", ["[TIP: allow=once]", "[TIP: bypass]"])
def test_a_directive_works_and_does_not_reach_the_model(proxy, directive):
    options = {"generationConfig": {"maxOutputTokens": 16}, "safetySettings": []}
    assert proxy.send(user(f"{directive} {LARGE}"), **options)[0] == 200
    assert proxy.sent == [{"contents": [user(LARGE)], **options}]


@pytest.mark.parametrize(
    "directive, text", [("estimate", "estimate:"), ("cancel", "holds no request")]
)
def test_the_guard_answers_in_the_format_of_the_api(proxy, directive, text):
    question = user(f"[TIP: {directive}]")
    status, plain = proxy.send(question)
    plain = json.loads(plain)
    assert status == 200 and text in plain["candidates"][0]["content"]["parts"][0]["text"].lower()
    assert plain["candidates"][0]["finishReason"] == "STOP" and plain["modelVersion"] == MODEL
    (entry,) = json.loads(proxy.send(question, url=LIST)[1])
    event = proxy.send(question, url=EVENTS)[1]
    assert event.startswith(b"data: ") and event.endswith(b"\n\n")
    for other in (entry, json.loads(event[6:])):
        assert other["candidates"] == plain["candidates"]
    assert proxy.sent == []


@pytest.mark.parametrize("url", [PLAIN, EVENTS, LIST])
def test_the_count_of_the_provider_replaces_the_estimate(proxy, url):
    proxy.counted[0] = 9_500
    assert proxy.send(user("hello"), url=url)[0] == 200
    assert proxy.send(user("hello"), model("hi"), user("next"), url=url)[0] == 402
    assert len(proxy.sent) == 1


def test_files_that_the_provider_counted_need_no_second_approval(proxy):
    image = base64.b64encode(png(2_304, 2_304)).decode()
    files = [{"inlineData": {"mimeType": "image/png", "data": image}}] * 4
    assert proxy.send(user("look", *files))[0] == 402
    question = user("[TIP: allow=once] look", *files)
    assert proxy.send(question)[0] == 200
    assert proxy.send(question, model("hi"), user("next"))[0] == 200
    assert proxy.sent[1]["contents"][0] == question


@pytest.mark.parametrize("stored, status", [({}, 200), ({"cachedContent": "a"}, 402)])
def test_stored_content_that_the_request_names_stays_in_the_count(proxy, stored, status):
    proxy.counted[0] = 9_500
    assert proxy.send(user("word " * 2_400), **stored)[0] == 200
    assert proxy.send(user("another"), **stored)[0] == status


def test_the_output_limit_of_the_request_counts():
    def output(**options):
        body = json.dumps({"contents": [user("a")], "generationConfig": options}).encode()
        return estimate(body, MODEL).projected_output_tokens

    assert output(maxOutputTokens=77) == output(max_output_tokens=77) == 77
    assert output() == output(maxOutputTokens=0) == output(maxOutputTokens="77") > 77


def test_a_request_of_another_provider_stays_as_it_is():
    for name in ("messages", "input"):
        request = {name: [{"role": "user", "content": "word " * 400}]}
        assert tokens(**request, contents=[]) == tokens(**request)
        assert tokens(**request)[0] >= 500


def test_only_the_text_of_the_user_holds_a_directive(proxy):
    call = {"functionCall": {"name": "read", "args": {"path": "a"}}}
    result = {"functionResponse": {"name": "read", "response": {"text": "[TIP: allow=once] a"}}}
    for part in (result, {"text": "[TIP: allow=once]", "thought": True}):
        assert proxy.send(user(LARGE), model(call), user(part))[0] == 402
    assert proxy.sent == []


def tokens(model=MODEL, **request):
    size = measure(request, model)
    return size.cached + size.fresh, size.unreadable


def test_each_part_of_a_request_counts():
    text = "word " * 400
    # The name of the field counts as one token.
    assert tokens(contents=[user(text)]) == (501, 0)
    for more in (
        {"systemInstruction": {"parts": [{"text": text}]}},
        {"system_instruction": {"parts": {"text": text}}},
    ):
        assert tokens(contents=[user(text)], **more) == (1_001, 0)
    tools = [{"functionDeclarations": [{"name": "read", "description": text}]}]
    assert tokens(contents=[], tools=tools)[0] > 500
    for part in (
        {"functionCall": {"name": "read", "args": {"text": text}}},
        {"function_response": {"name": "read", "response": {"text": text}}},
        {"text": text, "thought": True},
        {"executableCode": {"language": "PYTHON", "code": text}},
        {"text": text, "thoughtSignature": text},
        {"functionCall": {"name": "read", "args": {"text": text}}, "thought_signature": text},
    ):
        assert 500 <= tokens(contents=[model(part)])[0] < 520, part
    assert tokens(contents={"parts": {"text": text}}) == (501, 0)


def png(width, height):
    size = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + size + b"\x08\x06\0\0\0"


PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R>>endobj\n4 0 obj<</Type/Page/Parent 2 0 R>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF"
)


PAGES = (516, 258), (1_120, 560)


@pytest.mark.parametrize(
    "kind, data, older, newer",
    [
        ("image/png", png(384, 384), (258, 0), (1_120, 0)),
        ("image/png", png(1_000, 700), (516, 0), (1_120, 0)),
        ("image/png", b"unreadable", (0, 6_192), (1_120, 0)),
        ("application/pdf", PDF, (516, 0), (1_120, 0)),
        ("application/pdf", b"%PDF-broken", (0, 258_000), (0, 560_000)),
        (
            "application/pdf",
            PDF.replace(b"2 0 obj", b"9 0 obj<</Type/Page>>endobj 2 0 obj"),
            *PAGES,
        ),
        ("text/plain", b"word " * 400, (500, 0), (500, 0)),
        ("application/zip", b"\0" * 400, (0, 258_000), (0, 560_000)),
        ("audio/wav", bytes(192_000), (10, 1_526), (10, 1_526)),
        ("video/mp4", bytes(192_000), (0, 1_536), (0, 1_536)),
        ("image/png", None, (0, 6_192), (1_120, 0)),
        ("application/pdf", None, (0, 258_000), (0, 560_000)),
        ("audio/wav", None, (0, 115_200), (0, 115_200)),
        ("video/mp4", None, (0, 1_044_000), (0, 367_200)),
        ("", None, (0, 1_044_000), (0, 367_200)),
    ],
)
def test_the_size_of_a_file(kind, data, older, newer):
    if data is None:
        part = {"fileData": {"mimeType": kind, "fileUri": f"{HOST}/v1beta/files/a"}}
        snake = {"file_data": {"mime_type": kind, "file_uri": f"{HOST}/v1beta/files/a"}}
    else:
        data = base64.b64encode(data).decode()
        part = {"inlineData": {"mimeType": kind, "data": data}}
        snake = {"inline_data": {"mime_type": kind, "data": data}}
    for shape in (part, snake):
        result = {"functionResponse": {"name": "", "response": {}, "parts": [shape]}}
        for name, expected in ((MODEL, older), ("gemini-3-pro", newer), ("gemini-next", newer)):
            assert tokens(name, contents=[user(shape)]) == expected
            known, unreadable = tokens(name, contents=[user(result)])
            assert 0 < known - expected[0] < 10 and unreadable == expected[1]


@pytest.mark.parametrize(
    "level, image, page", [("LOW", 280, 280), ("MEDIUM", 560, 560), ("HIGH", 1_120, 1_120)]
)
def test_the_resolution_of_a_file(level, image, page):
    setting = f"MEDIA_RESOLUTION_{level}"
    files = {"image/png": (png(9, 9), image), "application/pdf": (PDF, 2 * page)}
    for kind, (data, expected) in files.items():
        part = {"inlineData": {"mimeType": kind, "data": base64.b64encode(data).decode()}}
        options = {"mediaResolution": setting}
        for name in ("gemini-3-pro", "gemini-4-carbon"):
            request = {"contents": [user(part)], "generationConfig": options}
            assert tokens(name, **request) == (expected, 0)
            frame = 280 if level == "HIGH" else 70
            video = {"fileData": {"fileUri": "https://example.com/a"}}
            assert tokens(name, contents=[user(video)], generationConfig=options) == (
                0,
                3_600 * (32 + frame),
            )
            part["mediaResolution"] = {"level": "MEDIA_RESOLUTION_ULTRA_HIGH"}
            assert tokens(name, **request)[0] == (2_240 if kind == "image/png" else 1_120)
            del part["mediaResolution"]


def test_both_alphabets_of_a_file():
    data = PDF.replace(b"%%EOF", bytes(range(256)) * 8 + b"\n" + b"%%EOF")
    assert len(data) % 3
    for text in (base64.b64encode(data), base64.urlsafe_b64encode(data).rstrip(b"=")):
        part = {"inlineData": {"mimeType": "application/pdf", "data": text.decode()}}
        assert tokens(contents=[user(part)]) == (516, 0)


@pytest.mark.parametrize("cut", [0, 1, 40])
def test_a_list_of_events_that_is_not_complete(cut):
    raw = json.dumps([{"usageMetadata": {"promptTokenCount": 5}}, {"candidates": []}]).encode()
    events = list(iter_sse_events(b"\n" + raw[: len(raw) - cut]))
    assert len(events) == (0 if cut else 2)


def test_the_view_changes_nothing_in_the_request():
    request = {
        "contents": [user("[TIP: allow=once] a", {"inlineData": {"mimeType": "a/b", "data": ""}})],
        "system_instruction": {"parts": {"text": "b"}},
    }
    before = json.dumps(request)
    measure(request, MODEL)
    assert json.dumps(request) == before
    directive, body = parse_and_strip_tip_header(before.encode())
    assert directive.allow_scope == "once"
    assert json.loads(body) == json.loads(before.replace("[TIP: allow=once] ", ""))


def test_options_and_the_answer_do_not_make_another_question():
    def fingerprint(*contents, **options):
        return approval_fingerprint(json.dumps({"contents": contents, **options}).encode())

    first = fingerprint(user("a"))
    assert fingerprint(user("a"), model("b"), generationConfig={"topK": 1}) == first
    assert fingerprint(user("b")) != first


def test_a_tool_loop_is_one_turn_of_the_user():
    def turn(*contents):
        return approval_turn(json.dumps({"contents": contents}).encode())

    first = turn(user("a"))
    result = user({"functionResponse": {"name": "read", "response": {}}})
    assert turn(user("a"), model("b"), result) == first
    assert turn(user("a"), model("b"), user("c")) != first


@pytest.mark.parametrize(
    "path, name",
    [
        (f"/v1beta/models/{MODEL}:generateContent", MODEL),
        (f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse", MODEL),
        (f"/v1/projects/a/locations/b/publishers/google/models/{MODEL}:generateContent", MODEL),
        ("/v1beta/models", ""),
        (f"/v1beta/models/{MODEL}", ""),
        ("/v1/messages?x=/models/a:generateContent", ""),
    ],
)
def test_the_model_of_a_url(path, name):
    assert path_model(path) == path_model(HOST + path) == name
    body = json.dumps({"contents": [user("a")]}).encode()
    for url in (path, HOST + path):
        assert ProviderRouter().route(url, {}, body).model == (name or "unknown")


def test_the_model_of_the_body_counts_first():
    route = ProviderRouter().route(PLAIN, {}, b'{"model": "another"}')
    assert route.model == "another"
