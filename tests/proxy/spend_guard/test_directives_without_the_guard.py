"""A directive leaves also when the guard is off, and alone it sends no request."""

from __future__ import annotations

import contextlib
import json
import sys
import time
from dataclasses import replace

import httpx
import pytest

from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.tokenpak_guard import evaluate, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

from .test_every_directive_leaves import ALLOW, FRONT, HISTORY, LIMIT, NOTE, TURNS, turns
from .test_framed_replies import QUEUED, cfg  # noqa: F401
from .test_limits_since_the_question import APIS, BIG, Client

SKIP, CANCEL, SESSION = "[TPK: reroute=skip]", "[TPK: cancel]", "[TPK: allow=session]"
ESTIMATE = "[TPK: estimate]"
#: What a user can write without a question.
ALONE = {
    "an approval": [ALLOW],
    "an approval of a session": [SESSION],
    "a limit": [LIMIT],
    "a note": [NOTE],
    "a skip": [SKIP],
    "two in a text": [f"{ALLOW} {NOTE}"],
    "two texts": [ALLOW, NOTE],
    "behind background text": [FRONT, f"{FRONT}\n{NOTE}"],
}


@pytest.fixture(params=APIS)
def client(request, cfg):  # noqa: F811
    return Client(cfg, request.param)


def told(outcome):
    """The text of the local answer to a request that had only directives."""
    assert (outcome.kind, outcome.body, outcome.http_status) == ("reprompt", None, 200)
    assert (outcome.pending_id, outcome.admission_ticket) == (None, None)
    message = json.loads(outcome.response_body)["spend_guard"]["message"]
    assert "only a TPK directive" in message and "Nothing was sent" in message
    assert "Write your question" in message
    return message


def off(config):
    return replace(config, enabled=False)


# ---------------------------------------------------------------------------
# A directive alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("history", [[], HISTORY], ids=["first", "later"])
@pytest.mark.parametrize("texts", ALONE.values(), ids=ALONE)
def test_directives_alone_send_nothing(client, texts, history, on):
    config = client.cfg if on else off(client.cfg)
    body = client.body([*history, ("user", texts)])
    told(evaluate(body, client.model, "s", {}, config=config))
    assert client.status is None  # It opened no hold.


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("field", ["messages", "input"])
def test_a_text_without_blocks_sends_nothing(cfg, field, on):  # noqa: F811
    text = f"{ALLOW} {NOTE}"
    asked = text if field == "input" else [{"role": "user", "content": text}]
    body = json.dumps({"model": "gpt-6.3-astra", field: asked}).encode()
    told(evaluate(body, "gpt-6.3-astra", "s", {}, config=cfg if on else off(cfg)))


def test_a_long_conversation_gets_no_hold_without_a_question(client):
    """A hold of it would send the empty text after its approval."""
    long = [("user", (BIG,)), ("assistant", ("Done.",))]
    assert client.send([*long, ("user", ("Short.",))]).kind == "block"
    assert client.send([("user", ("no",))]).kind == "cancel"
    for texts in ([ALLOW], [NOTE], [LIMIT], [SESSION]):
        told(client.send([*long, ("user", texts)]))
    assert client.status is None


def test_an_approval_alone_is_not_used(client):
    """It approves nothing, and it still counts in front of the question."""
    key = scope_key("s", client.model, {})
    for text in (SESSION, ALLOW, SESSION):
        told(client.send([*HISTORY, ("user", [text])]))
    assert not ContextApprovals(PendingStore(client.cfg.audit_db_path).path).active(key)
    asked = [*HISTORY, ("user", [ALLOW]), ("assistant", ("Nothing.",))]
    outcome = client.send([*asked, ("user", [f"{ALLOW} {BIG}"])])
    assert outcome.body == client.body([*asked, ("user", [BIG])])


def test_a_limit_answers_first(client):
    client.cfg.hard_block_cost_usd = 0.0000001
    outcome = client.send([*HISTORY, ("user", [NOTE])])
    assert (outcome.kind, outcome.http_status) == ("hard_block", 402)


@pytest.mark.parametrize("text", [CANCEL, ESTIMATE])
def test_a_cancel_and_an_estimate_keep_their_own_answer(client, text):
    assert client.send([*HISTORY, ("user", [text])]).kind == text[6:-1].strip()
    told(evaluate(turns(client, [[text]]), client.model, "s", {}, config=off(client.cfg)))


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("api", ["chat", "responses"])
def test_the_tools_of_an_agent_go_on(cfg, api, on):  # noqa: F811
    """The result of a tool behind the approval is sent, without an empty text."""

    def body(*texts):
        said = [{"type": "input_text" if api == "responses" else "text", "text": t} for t in texts]
        own = [{"role": "user", "content": said}] if texts else []
        if api == "responses":
            call = {"type": "function_call", "call_id": "1", "name": "f", "arguments": "{}"}
            result = {"type": "function_call_output", "call_id": "1", "output": "r"}
            return json.dumps({"input": [*own, call, result]}).encode()
        function = {"name": "f", "arguments": "{}"}
        call = {"role": "assistant", "tool_calls": [{"id": "1", "function": function}]}
        result = {"role": "tool", "tool_call_id": "1", "content": "r"}
        return json.dumps({"messages": [*own, call, result]}).encode()

    config = cfg if on else off(cfg)
    outcome = evaluate(body(ALLOW), "gpt-6.3-astra", "s", {}, config=config)
    assert outcome.body == body()


#: The result of a tool in front of the text, as an API without tool blocks has it.
RESULTS = {
    "chat": {"messages": [{"role": "tool", "tool_call_id": "1", "content": "r"}]},
    "chat, older": {"messages": [{"role": "function", "name": "f", "content": "r"}]},
    "responses": {
        "previous_response_id": "x",
        "input": [{"type": "function_call_output", "call_id": "1", "output": "r"}],
    },
    "responses, own tool": {
        "previous_response_id": "x",
        "input": [{"type": "custom_tool_call_output", "call_id": "1", "output": "r"}],
    },
}


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("more", [False, True], ids=["alone", "behind instructions"])
@pytest.mark.parametrize("shape", RESULTS)
def test_the_result_of_a_tool_in_front_of_the_text_is_sent(cfg, shape, more, on):  # noqa: F811
    field = "input" if "input" in RESULTS[shape] else "messages"

    def body(*texts):
        own = [{"role": "developer", "content": "Be brief."}] if more else []
        own += [{"role": "user", "content": text} for text in texts]
        return json.dumps(RESULTS[shape] | {field: RESULTS[shape][field] + own}).encode()

    config = cfg if on else off(cfg)
    outcome = evaluate(body(ALLOW, NOTE), "gpt-6.3-astra", "s", {}, config=config)
    assert (outcome.kind, outcome.body) == ("forward_modified", body())


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("front", ["", SKIP + " ", f"{SKIP} {NOTE} "])
def test_what_goes_out_is_the_next_request_of_the_tool_loop(cfg, front, on):  # noqa: F811
    """The client sends that one itself when the user types nothing. So it is read the same."""
    call = {"id": "1", "function": {"name": "f", "arguments": "{}"}}
    loop = [
        {"role": "user", "content": f"{front}Explain this."},
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
    ]

    def sent(*own):
        body = json.dumps({"messages": [*loop, *own]}).encode()
        config = cfg if on else off(cfg)
        return evaluate(body, "gpt-6.3-astra", "s", {}, config=config).body or body

    alone = {"role": "user", "content": NOTE}
    assert sent(alone) == sent() and b"[T" not in sent()
    assert sent(alone, *loop[1:], alone) == sent(*loop[1:])


@pytest.mark.parametrize("earlier", ["yes", f"{ALLOW} go on", f"{SESSION} go on"])
def test_an_earlier_approval_does_not_count_again(cfg, earlier):  # noqa: F811
    """It becomes the newest text when the text with only a directive goes away."""
    store = PendingStore(cfg.audit_db_path)
    call = {"id": "1", "function": {"name": "f", "arguments": "{}"}}

    def ask(*messages):
        body = json.dumps({"messages": [{"role": "user", "content": BIG}, *messages]}).encode()
        return evaluate(body, "gpt-6.3-astra", "s", {}, config=cfg)

    held = ask()
    assert held.kind == "block" and held.pending_id
    again = ask(
        {"role": "assistant", "content": "Go on?"},
        {"role": "user", "content": earlier},
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
        {"role": "user", "content": NOTE},
    )
    assert (again.kind, again.body, again.pending_id) == ("block", None, held.pending_id)
    assert store._states([held.pending_id]) == {"pending"}
    assert not ContextApprovals(store.path).active(scope_key("s", "gpt-6.3-astra", {}))


REMINDER = "<system-reminder>Today is Sunday.</system-reminder>"


@pytest.mark.parametrize(
    ("own", "left"),
    [
        ([{"role": "user", "content": f"{NOTE}{REMINDER}"}], [REMINDER]),
        ([{"role": "user", "content": f"{REMINDER}{NOTE}"}], [REMINDER]),
        ([{"role": "user", "content": REMINDER}, {"role": "user", "content": NOTE}], [REMINDER]),
        ([{"role": "user", "content": NOTE}, {"role": "user", "content": REMINDER}], [REMINDER]),
        (
            [{"role": "user", "content": [{"type": "text", "text": t} for t in (REMINDER, NOTE)]}],
            [[{"type": "text", "text": REMINDER}]],
        ),
    ],
    ids=["behind", "in front", "message in front", "message behind", "own block"],
)
def test_an_earlier_message_keeps_its_bytes_when_background_text_stays(cfg, own, left):  # noqa: F811
    """What is left of the newest message is still the newest message."""
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    front = [
        {"role": "user", "content": f"{NOTE} Explain this."},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
    ]
    body = json.dumps({"messages": [*front, *own]}).encode()
    for config in (cfg, off(cfg)):
        outcome = evaluate(body, "gpt-6.3-astra", "s", {}, config=config)
        sent = json.loads(outcome.body)["messages"]
        assert sent[:3] == front and [item["content"] for item in sent[3:]] == left


@pytest.mark.timeout(120)
def test_a_long_loop_of_directives_is_read_once(cfg):  # noqa: F811
    """The number of turns that go away has no limit, and a long request is not slow."""
    result = {"role": "tool", "tool_call_id": "1", "content": "r"}
    alone = {"role": "user", "content": NOTE}
    first = {"role": "user", "content": f"{SKIP} Look."}
    body = json.dumps({"messages": [first, *[result, alone] * 5_000]}).encode()
    started = time.monotonic()
    outcome = evaluate(body, "gpt-6.3-astra", "s", {}, config=off(cfg))
    assert (
        outcome.body
        == json.dumps(
            {"messages": [{"role": "user", "content": "Look."}, *[result] * 5_000]}
        ).encode()
    )
    assert time.monotonic() - started < 20


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("result", [False, True])
def test_the_result_of_a_tool_in_gemini_is_sent(cfg, result, on):  # noqa: F811
    parts = {"functionResponse": {"name": "f", "response": {"a": 1}}} if result else {"text": "r"}
    before = {"role": "user" if result else "model", "parts": [parts]}

    def body(*texts):
        own = [{"role": "user", "parts": [{"text": text}]} for text in texts]
        return json.dumps({"contents": [before, *own]}).encode()

    config = cfg if on else off(cfg)
    outcome = evaluate(body(NOTE), "gemini-3-pro", "s", {}, config=config)
    if result:
        assert outcome.body == body()
    else:
        told(outcome)


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_a_file_or_a_result_in_the_message_is_sent(cfg, on):  # noqa: F811
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}
    result = {"type": "tool_result", "tool_use_id": "a", "content": "output"}

    def body(*blocks):
        return json.dumps({"messages": [{"role": "user", "content": blocks}]}).encode()

    for block in (image, result, {"type": "text", "text": QUEUED % "Go on."}):
        for blocks in (
            [block, {"type": "text", "text": NOTE}],
            [{"type": "text", "text": NOTE}, block],
        ):
            outcome = evaluate(body(*blocks), "m", "s", {}, config=cfg if on else off(cfg))
            assert outcome.body == body(block)


# ---------------------------------------------------------------------------
# The guard is off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", TURNS)
def test_the_provider_gets_the_same_as_with_the_guard(client, name):
    said, left = TURNS[name]
    body = turns(client, said)
    outcome = evaluate(body, client.model, "s", {}, config=off(client.cfg))
    assert (outcome.kind, outcome.body) == ("forward_modified", turns(client, left))
    prepared = guard.prepare_inbound(body, client.model, "s", {}, config=off(client.cfg))
    assert (prepared.context, prepared.outcome.body) == (None, outcome.body)


@pytest.mark.parametrize("text", [f"{ALLOW} {NOTE}", CANCEL, SESSION, "[TPK: max=$0.01]", ESTIMATE])
def test_it_has_no_effect(client, text):
    """The hold from before stays, no approval starts and no limit counts."""
    client.ask()
    outcome = evaluate(
        turns(client, [[f"{text} {BIG}"]]), client.model, "s", {}, config=off(client.cfg)
    )
    assert (outcome.kind, outcome.body) == ("forward_modified", turns(client, [[BIG]]))
    assert client.status == "pending"
    approvals = ContextApprovals(PendingStore(client.cfg.audit_db_path).path)
    assert not approvals.active(scope_key("s", client.model, {}))


@pytest.mark.parametrize(
    "body",
    [
        b'{ "messages" : [ {"role":"user","content":"Explain [TPK: allow=once] \\u00e9."} ],"n":1e5}',
        b'{"input":"yes","model":"m"}\n',
        b'{"messages":[{"role":"user","content":""}]}',
        b'{"messages":[]}',
        b"no JSON [TPK: allow=once]",
        b"\xff\xfe",
        b"",
        b"[" * 5_000,
    ],
)
def test_a_request_without_a_directive_is_the_same_one(cfg, body):  # noqa: F811
    outcome = evaluate(body, "m", "s", {}, config=off(cfg))
    assert outcome.kind == "forward" and outcome.body is body


@pytest.mark.parametrize("step", ["only_directives", "strip_directives"])
def test_a_failed_removal_refuses_no_request(cfg, monkeypatch, step):  # noqa: F811
    """The request then goes out as it came."""

    def fail(_):
        raise RecursionError

    monkeypatch.setattr(orchestrator, step, fail)
    body = json.dumps({"messages": [{"role": "user", "content": f"{NOTE} Sum."}]}).encode()
    outcome = evaluate(body, "m", "s", {}, config=off(cfg))
    assert outcome.kind == "forward" and outcome.body is body


def test_a_guard_that_cannot_load_refuses_no_request_while_it_is_off(cfg, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, orchestrator.__name__, None)
    body = json.dumps({"messages": [{"role": "user", "content": f"{NOTE} Sum."}]}).encode()
    outcome = guard.prepare_inbound(body, "m", "s", {}, config=off(cfg)).outcome
    assert outcome.kind == "forward" and outcome.body is body


# ---------------------------------------------------------------------------
# Through the proxy
# ---------------------------------------------------------------------------

PATHS = {
    "messages": "/v1/messages",
    "chat": "/v1/chat/completions",
    "responses": "/v1/responses",
    "gemini": "/v1beta/models/gemini-3-pro:generateContent",
}
#: How a test replaces ``evaluate``. The last one makes no decision of its own.
WRAPPERS = {
    "built-in": None,
    "wrapped": lambda real: lambda *args, **more: real(*args, **more),
    "replaced": lambda _: lambda body, *_args, **_more: guard.GuardOutcome.passthrough(body),
}


@pytest.fixture
def proxy(recording_proxy, monkeypatch, tmp_path):
    for name in ("ENABLED", "HANDOFF_MODE", "SUBAGENTS"):
        monkeypatch.delenv(f"TOKENPAK_REROUTE_{name}", raising=False)
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    usage_anchor.reset_for_testing()

    def setup(on, reroute="off", evaluate="built-in", reservations="0"):
        monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1" if on else "0")
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", reroute)
        if WRAPPERS[evaluate]:
            monkeypatch.setattr(guard, "evaluate", WRAPPERS[evaluate](guard.evaluate))
        return recording_proxy

    yield setup
    usage_anchor.reset_for_testing()


def request_for(api, text, stream=False):
    if api == "gemini":
        return {"contents": [{"role": "user", "parts": [{"text": text}]}]}
    asked = [{"role": "user", "content": text}]
    body = {"model": "claude-opus-5-5" if api == "messages" else "gpt-6.3-astra"}
    body["input" if api == "responses" else "messages"] = asked
    return body | ({"stream": True} if stream else {})


def answer_of(api, response, stream):
    """The text in the form that a client of this API reads."""
    assert response.status == 200
    kind = response.getheader("Content-Type")
    if not stream:
        assert kind == "application/json"
        answer = json.loads(response.body)
        return {
            "messages": lambda: answer["content"][0]["text"],
            "chat": lambda: answer["choices"][0]["message"]["content"],
            "responses": lambda: answer["output"][0]["content"][0]["text"],
            "gemini": lambda: answer["candidates"][0]["content"]["parts"][0]["text"],
        }[api]()
    assert kind == "text/event-stream"
    events = []
    for line in response.body.decode().splitlines():
        with contextlib.suppress(ValueError):  # The end of a chat stream is no JSON.
            events += [json.loads(line[6:])] if line.startswith("data: ") else []
    if api == "messages":
        return next(event["delta"]["text"] for event in events if event["type"].endswith("_delta"))
    if api == "chat":
        return events[0]["choices"][0]["delta"]["content"]
    if api == "responses":
        return events[-1]["response"]["output"][0]["content"][0]["text"]
    return events[0]["candidates"][0]["content"]["parts"][0]["text"]


HEADERS = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": "s"}


@pytest.mark.needs_proxy
@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("evaluate", WRAPPERS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("api", PATHS)
def test_a_client_reads_the_local_answer(proxy, api, stream, evaluate, on):
    server = proxy(on, evaluate=evaluate)
    path = PATHS[api]
    if stream and api == "gemini":
        path = path.replace(":generateContent", ":streamGenerateContent?alt=sse")
    response = server.send("POST", path, request_for(api, f"{ALLOW} {NOTE}", stream), HEADERS)
    assert "only a TPK directive" in answer_of(api, response, stream)
    assert response.getheader("X-TokenPak-Guard") == "reprompt"
    assert server.received == []


@pytest.mark.needs_proxy
@pytest.mark.parametrize("reservations", ["0", "1"], ids=["standard", "durable"])
@pytest.mark.parametrize("evaluate", WRAPPERS)
@pytest.mark.parametrize("reroute", ["off", "advise", "enforce"])
@pytest.mark.parametrize("front", [f"{ALLOW} {NOTE}", NOTE, f"{SKIP} {NOTE}"])
def test_the_proxy_sends_no_directive_while_it_is_off(
    proxy, front, reroute, evaluate, reservations
):
    server = proxy(False, reroute, evaluate, reservations)
    for api, path in PATHS.items():
        for text in (f"{front} Explain this.", "Explain this.", f"Explain {front}"):
            sent = request_for(api, text)
            assert server.send("POST", path, sent, HEADERS).status == 200
            left = request_for(api, "Explain this.") if text.startswith("[") else sent
            assert server.received.pop().content == json.dumps(left).encode()
    assert server.received == []


@pytest.mark.needs_proxy
@pytest.mark.parametrize("evaluate", WRAPPERS)
def test_no_new_refusal_while_it_is_off(proxy, monkeypatch, evaluate):
    """A replaced ``evaluate`` gets no body with a number that is no JSON."""
    server = proxy(False, evaluate=evaluate)
    server.answer = lambda _: httpx.Response(400, json={})
    body = b'{"model":"m","n":NaN,"messages":[{"role":"user","content":"%s Sum."}]}'
    response = server.send("POST", PATHS["chat"], body % NOTE.encode(), HEADERS)
    assert response.status == 400  # The answer of the provider.
    [sent] = server.received
    assert (b"private" in sent.content) is (evaluate != "built-in")
    assert json.loads(sent.content)["messages"][0]["content"].endswith("Sum.")
