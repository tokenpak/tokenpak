# SPDX-License-Identifier: Apache-2.0
"""Spend Guard with Gemini requests, through the request path of the proxy."""

import base64
import json
import math
import sqlite3
import zipfile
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
from tokenpak.proxy.spend_guard._gemini import streams
from tokenpak.proxy.spend_guard.estimator import estimate, measure
from tokenpak.proxy.spend_guard.intent import approval_fingerprint, approval_turn
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig
from tokenpak.proxy.spend_guard.request_accounting import RequestAccounting
from tokenpak.proxy.spend_guard.tip_header import parse_and_strip_tip_header
from tokenpak.proxy.streaming import (
    IncrementalUsageTracker,
    _extract_sse_stop_reason,
    iter_sse_events,
)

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
        if "/chat/" in url:
            choice = {"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
            usage = {"prompt_tokens": counted[0], "completion_tokens": 10, "total_tokens": 1}
            return httpx.Response(200, json={"choices": [choice], "usage": usage})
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

    def send(*contents, url=PLAIN, headers={"X-TokenPak-Session": "fixture"}, **more):
        raw = json.dumps({"contents": list(contents), **more}).encode()
        handler = object.__new__(server._ProxyHandler)
        handler.server = SimpleNamespace(proxy_server=running)
        handler.headers = Message()
        for key, value in {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "Authorization": "Bearer synthetic-only",
            **headers,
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
        send=send,
        sent=sent,
        counted=counted,
        ledger=str(tmp_path / "monitor.db"),
        guard=str(tmp_path / "guard.db"),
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


@pytest.mark.parametrize(
    "ids",
    [({}, {}), ({"X-Goog-Api-Client": "a"}, {"X-Goog-Api-Client": "b"})],
    ids=["none", "client_name"],
)
@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go", "[TPK: allow=15m] go"])
def test_without_a_session_an_approval_is_for_its_own_request_only(proxy, ids, answer):
    """The request of Gemini names no conversation and no sub-agent, and the guard guesses none."""
    first, second = ids
    for headers in ids:
        error = json.loads(proxy.send(user(LARGE), headers=headers)[1])["error"]
        assert error.get("pending_id") is None
    assert proxy.sent == []
    # A yes has no hold that it can answer. A directive is for the request that has it.
    status = proxy.send(user(LARGE), model("ok"), user(answer), headers=first)[0]
    assert status == (402 if answer == "yes" else 200)
    before = len(proxy.sent)
    assert before == (0 if answer == "yes" else 1)
    for headers in (second, first):
        assert proxy.send(user(LARGE, "Another question."), headers=headers)[0] == 402
    assert len(proxy.sent) == before
    with closing(sqlite3.connect(proxy.guard)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_requests").fetchone() == (0,)


@pytest.mark.parametrize("answer", ["yes", "[TPK: allow=once] go", "[TPK: allow=15m] go"])
def test_an_approval_stays_in_its_own_configured_session(proxy, answer):
    """Two open holds, when the user gives each client its own ``X-TokenPak-Session``."""
    first, second = ({"X-TokenPak-Session": name} for name in "ab")
    for headers in (first, second):
        assert proxy.send(user(LARGE), headers=headers)[0] == 402
    assert proxy.send(user(LARGE), model("ok"), user(answer), headers=first)[0] == 200
    with closing(sqlite3.connect(proxy.guard)) as conn:
        rows = conn.execute("SELECT session_id, status FROM pending_requests ORDER BY 1")
        assert rows.fetchall() == [("a", "consumed"), ("b", "pending")]
    assert proxy.send(user(LARGE), headers=second)[0] == 402
    assert len(proxy.sent) == 1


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


@pytest.mark.parametrize("kind", ["image/png", "application/pdf"])
def test_files_that_the_provider_counted_need_no_second_approval(proxy, kind):
    """Four images, mostly an allowance, or 19 documents of two pages, all known."""
    data, count = (png(2_304, 2_304), 4) if kind == "image/png" else (PDF, 19)
    data = base64.b64encode(data).decode()
    files = [{"inlineData": {"mimeType": kind, "data": data}}] * count
    assert proxy.send(user("look", *files))[0] == 402
    question = user("[TIP: allow=once] look", *files)
    assert proxy.send(question)[0] == 200
    assert proxy.send(question, model("hi"), user("next"))[0] == 200
    assert proxy.sent[1]["contents"][0] == question


@pytest.mark.parametrize(
    "stored, status", [({}, 200), ({"cachedContent": "a"}, 402), ({"cached_content": "a"}, 402)]
)
def test_stored_content_that_the_request_names_stays_in_the_count(proxy, stored, status):
    proxy.counted[0] = 9_500
    assert proxy.send(user("word " * 2_400), **stored)[0] == 200
    assert proxy.send(user("another"), **stored)[0] == status


@pytest.mark.parametrize("name", ["cachedContent", "cached_content"])
def test_the_count_of_stored_content_is_only_for_requests_that_name_it(proxy, name):
    """The request after it can have the same conversation, with the stored text in it."""
    proxy.counted[0] = 9_500
    assert proxy.send(user("What is in it?"), **{name: "a"})[0] == 200
    question, text = user("What is in it?"), "word " * 2_400  # 3,000 tokens
    proxy.counted[0] = 5
    assert proxy.send(question, model("hi"), user(text), **{name: "a"})[0] == 402
    for request in ([question, model("hi"), user(text)], [user(text), model("ok"), question]):
        assert proxy.send(*request, **{name: "b"})[0] == 200
        assert proxy.send(*request)[0] == 200
    # A count without stored content is good for each of them.
    proxy.counted[0] = 9_500
    assert proxy.send(user("hello"))[0] == 200
    assert proxy.send(user("hello"), model("hi"), user("next"), **{name: "b"})[0] == 402


def test_another_question_to_the_same_stored_content_can_be_approved(proxy):
    """The last count has the stored text, so it is no measure for the text of this question."""
    proxy.counted[0] = 7_000
    assert proxy.send(user("word " * 1_600), cachedContent="a")[0] == 200
    text = "word " * 2_800  # 3,500 tokens
    assert proxy.send(user(text), cachedContent="a")[0] == 402
    assert proxy.send(user("[TIP: allow=once] " + text), cachedContent="a")[0] == 200


STOPPED = {"stop_reason": "end_turn"}
CACHE = {"cached_content": "cachedContents/a"}


@pytest.mark.parametrize("more", [{"extra_body": {"google": CACHE}}, {"google": CACHE}])
def test_a_chat_request_to_google_can_name_stored_content(proxy, more):
    url = f"{HOST}/v1beta/openai/chat/completions"
    proxy.counted[0] = 7_000
    question = {"role": "user", "content": "What is in it?"}
    document = {"role": "user", "content": "word " * 4_800}  # 6,000 tokens
    assert proxy.send(url=url, model=MODEL, messages=[question], **more)[0] == 200
    proxy.counted[0] = 6_000
    assert proxy.send(url=url, model=MODEL, messages=[document, question])[0] == 200
    assert proxy.send(url=url, model=MODEL, messages=[question, document], **more)[0] == 402


def test_a_chat_request_to_google_has_its_count_too(proxy):
    url = f"{HOST}/v1beta/openai/chat/completions"
    proxy.counted[0] = 9_500
    question = {"role": "user", "content": "hello"}
    messages = [question, {"role": "assistant", "content": "hi"}, question]
    assert proxy.send(url=url, model=MODEL, messages=[question])[0] == 200
    assert proxy.send(url=url, model=MODEL, messages=messages)[0] == 402
    columns = "input_tokens + cache_read_tokens, cache_read_tokens, provider_input_tokens"
    with closing(sqlite3.connect(proxy.ledger)) as conn:
        ((total, cached, counted),) = conn.execute(f"SELECT {columns} FROM requests")
    assert (cached, counted) == (0, 9_500)
    assert total < 100, "the simple count of the proxy stays next to the count of the provider"


def test_the_count_with_the_stored_content_goes_first(proxy):
    """A later count of the same question without it does not hide it."""
    question, answer = user("What is in it?"), model("hi")
    proxy.counted[0] = 9_500
    assert proxy.send(question, cachedContent="a")[0] == 200
    proxy.counted[0] = 5
    assert proxy.send(question)[0] == 200
    assert proxy.send(question, answer, user("r"))[0] == 200
    assert proxy.send(question, answer, user("r"), cachedContent="a")[0] == 402


def test_the_output_limit_of_the_request_counts():
    def output(**options):
        body = json.dumps({"contents": [user("a")], "generationConfig": options}).encode()
        return estimate(body, MODEL).projected_output_tokens

    for value in (77, "77", 77.0):  # Google accepts these forms
        assert output(maxOutputTokens=value) == output(max_output_tokens=value) == 77
    for value in (0, -1, None, "", "a", "nan", {}):
        assert output(maxOutputTokens=value) == output() > 77
        options = {"maxOutputTokens": value, "candidateCount": value}
        assert tokens(contents=[user("word " * 400)], generationConfig=options) == (501, 0)
    assert output(maxOutputTokens="inf") > 1_000_000
    for value in (10**400, "1e400"):  # more than a float can hold
        assert output(maxOutputTokens=value) in (output(), 10**9)
    assert output(maxOutputTokens=77, candidateCount=2) == 154
    assert output(maxOutputTokens=77, candidateCount=3) == 231
    assert output(candidateCount=3) == 3 * output(candidateCount=1) == 3 * output()


@pytest.mark.parametrize(
    "answers, factor", [(3, 3), (2, 2), (1, 1), (0, 1), (-2, 1), ("3", 1), (None, 1)]
)
def test_each_answer_of_a_chat_request_counts(answers, factor):
    body = {"model": "gpt-5.5", "messages": [], "max_completion_tokens": 77, "n": answers}
    assert estimate(json.dumps(body).encode(), "gpt-5.5").projected_output_tokens == 77 * factor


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
    for role in ("user", "function", None):
        assert proxy.send(user(LARGE), model(call), {**user(result), "role": role})[0] == 402
    assert proxy.sent == []


@pytest.mark.parametrize("role", ["function", "tool", "system", "assistant", "MODEL", 1])
@pytest.mark.parametrize("text", ["yes", "[TIP: allow=once] go"])
def test_only_the_user_approves(proxy, role, text):
    assert proxy.send(user(LARGE))[0] == 402
    assert proxy.send(user(LARGE), {**user(text), "role": role})[0] == 402
    assert proxy.sent == []
    plain, other = (tokens(contents=[{**user(LARGE), "role": name}]) for name in ("user", role))
    assert 0 <= other[0] - plain[0] < 5


def test_the_result_of_a_function_does_not_repeat_an_earlier_yes(proxy):
    call, result = {"functionCall": {"name": "a"}}, {"functionResponse": {"name": "a"}}
    request = [user("yes"), model(call), {**user(result), "role": "function"}]
    assert proxy.send(user(LARGE))[0] == 402
    assert proxy.send(*request)[0] == 402
    assert proxy.sent == []


@pytest.mark.parametrize("role", [None, "", "user"])
def test_the_user_approves(proxy, role):
    assert proxy.send(user(LARGE))[0] == 402
    assert proxy.send(user(LARGE), {**user("yes"), "role": role})[0] == 200


@pytest.mark.parametrize("option", ["generationConfig", "generation_config"])
def test_a_reservation_has_the_output_of_each_answer(option):
    def reserved(body):
        guard, taken = object.__new__(RequestAccounting), []
        guard.config = SpendGuardConfig(reservations_enabled=True)
        guard.session_id, guard.agent_id, guard.owner_id = "s", "", "o"
        guard.store = SimpleNamespace(
            reserve=lambda **values: (None, taken.append(values["projection"]))
        )
        headers = {"X-TokenPak-Session": "s"}
        assert guard.admit(json.dumps(body).encode(), MODEL, "r", headers) is None
        return taken[0].output_tokens

    for limit in (1_000, "1000", 1_000.0):
        options = {"maxOutputTokens": limit, "candidateCount": 8}
        assert reserved({"contents": [user("hi")], option: options}) == 8_000
    unlimited = {"contents": [user("hi")]}
    assert reserved({**unlimited, option: {"maxOutputTokens": None}}) == reserved(unlimited) > 8_000
    chat = {"messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 1_000}
    assert (reserved(chat), reserved({**chat, "n": 8})) == (1_000, 8_000)


def test_a_content_without_a_role_is_of_the_user(proxy):
    assert proxy.send(user(LARGE))[0] == 402
    assert proxy.send(user(LARGE), {"parts": {"text": "yes"}})[0] == 200
    assert proxy.sent == [{"contents": [user(LARGE)]}]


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
    tools = {"functionDeclarations": [{"name": "read", "description": text}]}
    assert tokens(contents=[], tools=[tools]) == tokens(contents=[], tools=tools)
    assert tokens(contents=[], tools=tools)[0] > 500
    for part in (
        {"text": text},
        {"functionCall": {"name": "read", "args": {"text": text}}},
        {"function_call": {"name": "read", "args": {"text": text}}},
        {"function_response": {"name": "read", "response": {"text": text}}},
        {"functionResponse": text},
        {"text": text, "thought": True},
        {"executableCode": {"language": "PYTHON", "code": text}},
        {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": text}},
    ):
        known, unreadable = tokens(contents=[model(part)])
        assert 500 <= known < 530 and unreadable == 0, part
        for name in ("thoughtSignature", "thought_signature"):
            assert tokens(contents=[model({**part, name: "s" * 400})]) == (known, 100)
    assert tokens(contents={"parts": {"text": text}}) == (501, 0)
    for wrong in (text, [text], [[text]], {"parts": text}, {"parts": [text]}, {"parts": [[text]]}):
        assert tokens(contents=wrong)[0] >= 500
    assert tokens(contents=[model({"thoughtSignature": "s" * 400})])[1] == 100


@pytest.mark.parametrize("kind", ["file", "image", "document", "text", "thinking", "gemini_file"])
@pytest.mark.parametrize("part", ["functionResponse", "toolResponse"])
def test_the_data_of_a_function_is_text_whatever_it_says(kind, part):
    """A list of files, or an image in JSON, is no file for the model."""
    entry = {"type": kind, "name": "README.md", "data": "A" * 2_000}
    for data in (entry, {"result": [entry]}, {"result": {"content": [entry]}}):
        known, unreadable = tokens(contents=[user({part: {"name": "a", "response": data}})])
        assert 500 <= known < 540 and unreadable == 0


def test_a_field_with_null_is_not_set():
    image = {"mimeType": "application/pdf", "data": base64.b64encode(PDF).decode()}
    part = {"text": None, "functionResponse": None, "inlineData": image, "thoughtSignature": None}
    assert tokens(contents=[user(part)]) == (516, 0)
    part = {"inlineData": None, "inline_data": image}
    assert tokens(contents=[user(part)]) == (516, 0)
    assert tokens(contents=[user({"text": ""})]) == (1, 0)
    text = "word " * 400
    for thought in (1, "true"):
        assert tokens(contents=[model({"text": text, "thought": thought})]) == (500, 0)
    for thought in (False, {}, None):  # The names of the fields count too.
        assert 500 < tokens(contents=[model({"text": text, "thought": thought})])[0] < 504


def png(width, height):
    size = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + size + b"\x08\x06\0\0\0"


PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R>>endobj\n4 0 obj<</Type/Page/Parent 2 0 R>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF"
)


def office(size):
    """A text file of this size, and a picture."""
    file = BytesIO()
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "a" * size)
        archive.writestr("word/media/image1.png", bytes(size))
    return file.getvalue()


PAGES = (516, 258), (1_120, 560)


@pytest.mark.parametrize(
    "kind, data, older, newer",
    [
        ("image/png", png(384, 384), (258, 0), (1_120, 0)),
        ("image/png", png(960, 540), (258, 1_290), (1_120, 0)),
        ("image/png", png(540, 960), (258, 1_290), (1_120, 0)),
        ("image/png", png(4_032, 3_024), (258, 5_934), (1_120, 0)),
        ("image/png", png(385, 1), (258, 258), (1_120, 0)),
        ("image/png", b"unreadable", (0, 6_192), (1_120, 0)),
        ("application/pdf", PDF, (516, 0), (1_120, 0)),
        ("application/pdf", b"%PDF-broken", (0, 258_000), (0, 560_000)),
        (
            "application/pdf",
            PDF.replace(b"2 0 obj", b"9 0 obj<</Type/Page>>endobj 2 0 obj"),
            *PAGES,
        ),
        ("text/plain", b"word " * 400, (500, 0), (500, 0)),
        ("application/zip", b"\0" * 400, (0, 400), (0, 400)),
        ("application/zip", bytes(2**20), (0, 258_000), (0, 560_000)),
        ("application/vnd.openxmlformats", office(40_000), (0, 10_000), (0, 10_000)),
        ("application/vnd.openxmlformats", office(4_000_000), (0, 258_000), (0, 560_000)),
        ("application/zip", b"PK\0", (0, 258_000), (0, 560_000)),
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
    for shape in (part, snake, {next(iter(part)): next(iter(snake.values()))}):
        result = {"functionResponse": {"name": "", "response": {}, "parts": [shape]}}
        for name, expected in ((MODEL, older), ("gemini-3-pro", newer), ("gemini-next", newer)):
            assert tokens(name, contents=[user(shape)]) == expected
            known, unreadable = tokens(name, contents=[user(result)])
            assert 0 < known - expected[0] < 20 and unreadable == expected[1]


@pytest.mark.parametrize("level, expected", [("LOW", 64), ("MEDIUM", 256)])
def test_the_resolution_of_an_image_for_an_earlier_model(level, expected):
    image = {"mimeType": "image/png", "data": base64.b64encode(png(4_032, 3_024)).decode()}
    options = {"mediaResolution": f"MEDIA_RESOLUTION_{level}"}
    request = {"contents": [user({"inlineData": image})], "generationConfig": options}
    assert tokens(**request) == (expected, 0)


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


@pytest.mark.parametrize(
    "clip, seconds, frames",
    [
        ({"startOffset": "1200s", "endOffset": "1500s"}, 300, 1),
        ({"start_offset": "0s", "end_offset": "10.3s"}, 10.3, 1),
        ({"endOffset": "60s", "fps": 5}, 60, 5),
        ({"endOffset": "60s", "fps": 0.5}, 60, 0.5),
        ({"fps": 24}, 3_600, 24),
        ({"startOffset": "1200s"}, 3_600, 1),
        ({"startOffset": "60s", "endOffset": "60s"}, 3_600, 1),
        ({"startOffset": None, "endOffset": "a", "fps": 0}, 3_600, 1),
        ("a", 3_600, 1),
        (None, 3_600, 1),
    ],
)
def test_the_part_of_a_video_that_the_model_gets(clip, seconds, frames):
    for field in ("videoMetadata", "video_metadata"):
        part = {"fileData": {"mimeType": "Video/MP4", "fileUri": "https://example.com/a"}}
        part[field] = clip
        for level, older, newer in (("LOW", 66, 70), ("MEDIUM", 258, 70), ("HIGH", 258, 280)):
            options = {"mediaResolution": f"MEDIA_RESOLUTION_{level}"}
            for name, frame in ((MODEL, older), ("gemini-3-pro", newer)):
                expected = math.ceil(seconds * (32 + frames * frame))
                size = tokens(name, contents=[user(part)], generationConfig=options)
                assert size == (0, expected)


def test_both_alphabets_of_a_file():
    data = PDF.replace(b"%%EOF", bytes(range(256)) * 8 + b"\n" + b"%%EOF")
    assert len(data) % 3
    for text in (base64.b64encode(data), base64.urlsafe_b64encode(data).rstrip(b"=")):
        part = {"inlineData": {"mimeType": "application/pdf", "data": text.decode()}}
        assert tokens(contents=[user(part)]) == (516, 0)


@pytest.mark.parametrize("bad", ["[" * 200_000, '{"a": ' + "9" * 5_000 + "}", "{"])
def test_an_event_that_is_not_readable_is_no_error(bad):
    good = {"candidates": []}
    assert list(iter_sse_events(f"[{json.dumps(good)}, {bad}]".encode())) == [good]
    lines = f"data: {bad}\n\ndata: {json.dumps(good)}\n\n"
    assert list(iter_sse_events(lines.encode())) == [good]
    counted = {"type": "message_delta", "usage": {"output_tokens": 7}, "delta": STOPPED}
    lines = f"data: {bad}\n\ndata: {json.dumps(counted)}\n\n".encode()
    assert IncrementalUsageTracker().feed(lines) == 7
    assert _extract_sse_stop_reason(lines) == "end_turn"


@pytest.mark.parametrize("cut, complete", [(0, 2), (1, 2), (2, 1), (20, 1), (40, 0), (63, 0)])
def test_a_list_of_events_that_is_not_complete(cut, complete):
    raw = json.dumps([{"usageMetadata": {"promptTokenCount": 5}}, {"candidates": []}])
    raw = raw[: len(raw) - cut].replace("}, {", "}\t\r\n,\r\n{")
    events = list(iter_sse_events(b"\n" + raw.encode()))
    assert len(events) == complete and all(events)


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
        ("/v1beta/models/gemini%2D4:generateContent", "gemini-4"),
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


def test_the_form_of_a_stream():
    for query, events in (("", False), ("?alt=sse", True), ("?a=b&alt=sse", True)):
        assert streams(LIST + query) == (True, events)
    assert streams(LIST + "?alt=json") == streams(LIST + "?note=alt=sse") == (True, False)
    assert streams(PLAIN + "?alt=sse") == (False, False)


def test_the_model_of_the_url_counts_first():
    route = ProviderRouter().route(PLAIN, {}, b'{"model": "another"}')
    assert route.model == MODEL


def test_the_answer_of_the_guard_has_the_model_of_the_url_first(proxy):
    answer = json.loads(proxy.send(user("[TIP: estimate]"), model="another")[1])
    assert answer["modelVersion"] == MODEL
