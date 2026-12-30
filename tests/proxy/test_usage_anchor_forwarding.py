# SPDX-License-Identifier: Apache-2.0
"""Real proxy handler with in-memory client I/O and a mock upstream transport."""

import json
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, monitor, router, server
from tokenpak.proxy.spend_guard import usage_anchor
from tokenpak.proxy.spend_guard.reservation import ReservationStore
from tokenpak.proxy.streaming import iter_sse_events

MODEL = "claude-sonnet-4-6"
URL = "https://api.anthropic.com/v1/messages"
CHAT_URL = "https://api.openai.com/v1/chat/completions"


def _chat_answer(request, behavior):
    usage = {"prompt_tokens": 600, "completion_tokens": 1, "total_tokens": 601}
    choice = {"index": 0, "finish_reason": None if behavior.get("partial") else "stop"}
    if not request.get("stream"):
        choice["message"] = {"role": "assistant", "content": "ok"}
        return httpx.Response(
            200, json={"object": "chat.completion", "choices": [choice], "usage": usage}
        )
    choice["delta"] = {"content": "ok"}
    kind = {"object": "chat.completion.chunk", "model": request["model"]}
    lines = [json.dumps({**kind, "choices": [choice]})]
    lines.append(json.dumps({**kind, "choices": [], "usage": usage}))
    if not behavior.get("cut"):
        lines.append("[DONE]")
    raw = "".join(f"data: {line}\n\n" for line in lines).encode()
    return httpx.Response(
        200, stream=httpx.ByteStream(raw), headers={"Content-Type": "text/event-stream"}
    )


@pytest.fixture
def proxy_domain(request, tmp_path, monkeypatch):
    usage_anchor.reset_for_testing()
    assert monitor._stop_db_write_queue(timeout=3)
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "spend_guard": {
                    "enabled": True,
                    "reservations_enabled": getattr(request, "param", True),
                    "audit_db_path": str(tmp_path / "guard.db"),
                    "rolling_caps_per_agent_max_cost_usd": 0,
                    "rolling_caps_per_fleet_max_cost_usd": 0,
                }
            }
        )
    )
    for key, value in {
        "TOKENPAK_HOME": str(tmp_path / "state"),
        "TOKENPAK_CONFIG": str(config),
        "TOKENPAK_PASSTHROUGH": "1",
        "TOKENPAK_CAPSULE_BUILDER": "0",
        "TOKENPAK_UPSTREAM_RETRIES": "1",
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context", lambda _: 1000
    )
    received, behavior = [], {}

    def transport(request):
        assert str(request.url) == behavior.get("url", URL)
        received.append(bytes(request.content))
        if behavior.get("url") == CHAT_URL:
            return _chat_answer(json.loads(request.content), behavior)
        usage = {
            "input_tokens": 25,
            "cache_read_input_tokens": 940,
            "cache_creation_input_tokens": 35,
            "output_tokens": 1,
        }
        usage.update(behavior.get("usage", {}))
        envelope = {
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [],
            "usage": usage,
            "stop_reason": "end_turn",
        }
        if behavior.get("status"):
            return httpx.Response(behavior["status"], json=envelope)
        if json.loads(request.content).get("stream"):
            events = [
                {"type": "message_start", "message": envelope},
                {"type": "message_delta", "usage": {"output_tokens": 1}},
            ]
            if not behavior.get("partial"):
                events.append({"type": "message_stop"})
            raw = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
            return httpx.Response(
                200, stream=httpx.ByteStream(raw), headers={"Content-Type": "text/event-stream"}
            )
        return httpx.Response(200, json=envelope)

    proxy = server.ProxyServer(port=0)
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(transport)
    )

    def send(*, stream=False, text="synthetic input", messages=None, **more):
        raw = json.dumps(
            {
                "model": MODEL,
                "max_tokens": 16,
                "stream": stream,
                "messages": messages or [{"role": "user", "content": text}],
                **more,
            }
        ).encode()
        url = behavior.get("url", URL)
        handler = object.__new__(server._ProxyHandler)
        handler.server = SimpleNamespace(proxy_server=proxy)
        handler.headers = Message()
        for key, value in {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "x-api-key": "synthetic-only",
            "X-TokenPak-Session": "fixture",
        }.items():
            handler.headers[key] = value
        handler.path = url
        handler.client_address = ("127.0.0.1", 12345)
        handler.rfile, handler.wfile = BytesIO(raw), BytesIO()
        statuses = []
        handler.send_response = lambda status, *args: statuses.append(status)
        handler.send_header = behavior.setdefault("headers", {}).__setitem__
        handler.end_headers = lambda: None
        handler._proxy_to(url, "POST")
        return statuses[-1], handler.wfile.getvalue(), raw

    yield send, received, behavior
    proxy.stop()
    assert monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = None
        monitor._DB_CONNECTION_PATH = None
    usage_anchor.reset_for_testing()


@pytest.mark.parametrize("stream", [False, True])
def test_completed_provider_usage_anchors_next_guard_request(proxy_domain, stream):
    send, received, _ = proxy_domain
    status, response, raw = send(stream=stream)
    assert status == 200, response
    assert usage_anchor.projection_floor(raw, MODEL, "fixture") == 1000
    status, response, _ = send(stream=stream)
    assert status == 402, response
    error = json.loads(response)["error"]
    assert error["type"] == "tokenpak_spend_guard_hard_blocked"
    assert error["projected_input_tokens"] == 1000
    assert len(received) == 1


@pytest.mark.parametrize("failure", ["partial", "http_error"])
def test_incomplete_or_failed_response_does_not_create_anchor(proxy_domain, failure):
    send, received, behavior = proxy_domain
    behavior.update({"partial": True} if failure == "partial" else {"status": 400})
    status, response, raw = send(stream=failure == "partial")
    assert status == (200 if failure == "partial" else 400), response
    assert len(received) == 1
    assert usage_anchor.projection_floor(raw, MODEL, "fixture") == 0


@pytest.mark.parametrize("stream", [False, True])
def test_a_compacted_conversation_is_not_refused(proxy_domain, stream):
    """The provider counted 1000 of 1000 tokens; a summary of it is small again."""
    send, received, _ = proxy_domain
    assert send(stream=stream, text="x" * 1_600)[0] == 200
    status, response, _ = send(stream=stream, text="Summary of the conversation so far")
    assert status == 200, response
    assert len(received) == 2


FILE_ID = {"type": "document", "source": {"type": "file", "file_id": "file-1"}}
CHAT_FILE_ID = {"type": "file", "file": {"file_id": "file-1"}}


def _user(*blocks):
    return {"role": "user", "content": list(blocks)}


def _text(text):
    return {"type": "text", "text": text}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize(
    # A durable reservation of a Chat request cannot be settled yet.
    "proxy_domain, chat",
    [(True, False), (False, False), (False, True)],
    indirect=["proxy_domain"],
)
def test_one_approval_is_enough_for_a_file_of_unknown_size(proxy_domain, stream, merged, chat):
    """Each later question asked again, because no count was kept after a "yes"."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    part, more = FILE_ID, {"stream": stream}
    if chat:
        behavior["url"] = CHAT_URL
        part, more = CHAT_FILE_ID, {"stream": stream, "model": "gpt-4.1"}
        if stream:
            more["stream_options"] = {"include_usage": True}
    # Claude Code merges the reply into the message that was held, after a tool result.
    question = _user(part) if merged else _user(part, _text("read this"))
    status, response, held = send(messages=[question], **more)
    assert status == 402 and json.loads(response)["error"]["requires_approval"]
    approved = (
        [_user(*question["content"], _text("yes"))] if merged else [question, _user(_text("yes"))]
    )
    status, response, _ = send(messages=approved, **more)
    assert status == 200, response
    assert json.loads(received[0])["messages"] == json.loads(held)["messages"]
    history = approved
    for number in range(3):
        history = [*history, {"role": "assistant", "content": "ok"}, _user(_text(f"next {number}"))]
        status, response, _ = send(messages=history, **more)
        assert status == 200, response
    assert len(received) == 4


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reply", ["no", "[TIP: cancel]", "[TIP: estimate=on]"])
def test_an_answer_of_the_guard_continues_the_conversation(proxy_domain, stream, reply):
    """Clients could not read it, so they sent the request again."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    message = _user(_text(reply))
    if "estimate" not in reply:
        question = _user(FILE_ID, _text("read this"))
        assert send(messages=[question], stream=stream)[0] == 402
        message = _user(*question["content"], *message["content"])
    status, response, _ = send(messages=[message], stream=stream)
    assert status == 200 and not received
    media_type = "text/event-stream" if stream else "application/json"
    assert behavior["headers"]["Content-Type"] == media_type
    if stream:
        events = list(iter_sse_events(response))
        assert (events[0]["type"], events[-1]["type"]) == ("message_start", "message_stop")
        said = events[2]["delta"]["text"]
    else:
        said = json.loads(response)["content"][0]["text"]
    assert said.startswith("TokenPakGuard") and "Nothing was sent." in said


def test_a_merged_approval_passes_the_reservation(proxy_domain):
    """An approved request must not stop at the durable check."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    question = _user(FILE_ID, _text("read this"))
    assert send(messages=[question])[0] == 402
    for reply in ("[TIP: allow=once] go", "yes"):
        merged = _user(*question["content"], _text(reply))
        assert send(messages=[merged])[0] == 200
        usage_anchor.reset_for_testing()
        if len(received) == 1:
            assert send(messages=[question])[0] == 402
    assert len(received) == 2


def test_a_background_request_does_not_bring_the_question_back(proxy_domain):
    """Claude Code asks for a suggested prompt behind each answer, with the same history."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    history = [_user(_text("[TIP: allow=once] read this"), FILE_ID)]
    assert send(messages=history)[0] == 200
    for number in range(3):
        history = [*history, {"role": "assistant", "content": "ok"}]
        assert send(messages=[*history, _user(_text("suggest a prompt"))])[0] == 200
        history = [*history, _user(_text(f"next {number}"))]
        status, response, _ = send(messages=history)
        assert status == 200, response


@pytest.mark.parametrize("gateway", [False, True])
def test_only_the_count_of_a_provider_settles_a_file(proxy_domain, monkeypatch, gateway):
    """A gateway can count the text alone, so the guard asks again."""
    send, _, behavior = proxy_domain
    if gateway:  # added by the user in the configuration
        behavior["url"] = "https://gateway.example/v1/messages"
        hosts = router.INTERCEPT_HOSTS | {"gateway.example"}
        monkeypatch.setattr(router, "INTERCEPT_HOSTS", hosts)
        monkeypatch.setattr(server, "INTERCEPT_HOSTS", hosts)
    behavior["usage"] = {"input_tokens": 600, "cache_read_input_tokens": 0}
    history = [_user(_text("[TIP: allow=once] read this"), FILE_ID)]
    assert send(messages=history)[0] == 200
    assert bool(usage_anchor._ANCHORS) != gateway
    history += [{"role": "assistant", "content": "ok"}, _user(_text("next"))]
    assert send(messages=history)[0] == (402 if gateway else 200)


def test_a_direct_count_still_applies_behind_a_gateway(proxy_domain, monkeypatch):
    """The gateway sets no count of its own, but it does not remove the earlier one."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"input_tokens": 565, "cache_read_input_tokens": 0}  # 600 with 35 written
    history = [_user(_text("read this"))]
    assert send(messages=history)[0] == 200
    behavior["url"] = "https://gateway.example/v1/messages"
    hosts = router.INTERCEPT_HOSTS | {"gateway.example"}
    monkeypatch.setattr(router, "INTERCEPT_HOSTS", hosts)
    monkeypatch.setattr(server, "INTERCEPT_HOSTS", hosts)
    behavior["usage"] = {"input_tokens": 915, "cache_read_input_tokens": 0}
    # The count of the gateway (915 of 1000) would hold the second request.
    for text in ("next", "more"):
        history += [{"role": "assistant", "content": "ok"}, _user(_text(text))]
        status, response, _ = send(messages=history)
        assert status == 200, response
    # About 400 tokens by estimate alone.
    history += [{"role": "assistant", "content": "ok"}, _user(_text("x" * 1_600))]
    status, response, _ = send(messages=history)
    assert status == 402, response
    error = json.loads(response)["error"]
    assert error["projected_input_tokens"] >= 1_000
    assert error["input_breakdown"]["prior_provider_input_tokens"] == 600
    assert len(received) == 3


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("scope", ["once", "session"])
def test_one_directive_is_enough_for_a_file_of_unknown_size(proxy_domain, stream, scope):
    """The client still holds the directive that the proxy removed before the send."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    history = [_user(_text(f"[TIP: allow={scope}] read this"), FILE_ID)]
    status, response, _ = send(messages=history, stream=stream)
    assert status == 200, response
    assert b"TIP" not in received[0]
    history += [{"role": "assistant", "content": "ok"}, _user(_text("next"))]
    status, response, _ = send(messages=history, stream=stream)
    assert status == 200, response


@pytest.mark.parametrize(
    "stream, problem, kept",
    [(False, None, True), (True, None, True), (True, "partial", False), (True, "cut", False)],
)
def test_a_finished_chat_answer_sets_an_anchor(proxy_domain, stream, problem, kept):
    """A streamed answer never did: it has no event that marks its end."""
    send, _, behavior = proxy_domain
    behavior["url"] = CHAT_URL
    if problem:
        behavior[problem] = True
    more = {"stream_options": {"include_usage": True}} if stream else {}
    status, response, raw = send(stream=stream, model="gpt-4.1", **more)
    assert status == 200, response
    assert usage_anchor.projection_floor(raw, "gpt-4.1", "fixture") == (600 if kept else 0)


@pytest.mark.parametrize("text", ["[TIP: reason=test] hello", "key AKIA" + "Q7" * 8])
def test_a_changed_body_keeps_its_provider_and_model(proxy_domain, monkeypatch, text):
    """The router refused it because of the length that the client declared."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    send, received, _ = proxy_domain
    routes = []
    route = server.ProviderRouter.route

    def record(self, *args, **kwargs):
        routes.append(route(self, *args, **kwargs))
        return routes[-1]

    monkeypatch.setattr(server.ProviderRouter, "route", record)
    status, response, raw = send(text=text)
    assert status == 200, response
    assert len(received[0]) != len(raw)
    assert {(item.provider, item.model) for item in routes} == {("anthropic", MODEL)}


def test_a_durable_reservation_uses_the_provider_count(proxy_domain, monkeypatch):
    """It reserved the allowance again for every request after the approval."""
    send, _, behavior = proxy_domain
    behavior["usage"] = {"cache_read_input_tokens": 600}
    reserved, reserve = [], ReservationStore.reserve

    def record(self, **values):
        reserved.append(values["projection"].input_tokens)
        return reserve(self, **values)

    monkeypatch.setattr(ReservationStore, "reserve", record)
    history = [_user(_text("[TIP: allow=once] read this"), FILE_ID)]
    assert send(messages=history)[0] == 200
    history += [{"role": "assistant", "content": "ok"}, _user(_text("x" * 40))]
    status, response, _ = send(messages=history)
    assert status == 200, response
    assert reserved == [1_002, 660 + 1 + 10]
