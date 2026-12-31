# SPDX-License-Identifier: Apache-2.0
"""``POST /v1/messages/reroute`` reads each name that the guide and the clients use."""

from __future__ import annotations

import json
import time
from contextlib import closing
from functools import partial
from importlib import import_module
from pathlib import Path

import pytest

from tokenpak.companion.mcp import tools
from tokenpak.proxy import monitor
from tokenpak.proxy._handoff_check import handoff_name

ROUTE = "/v1/messages/reroute"
#: Large enough that a new session is cheaper, which writes a handoff file.
LARGE = {
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "Unrelated Kubernetes task"}],
    "history_tokens": 80_000,
    "system_tokens": 8_000,
    "cache_state": "expired",
}


@pytest.fixture
def ask(recording_proxy):
    def send(more=None, headers=None, without=()):
        body = {k: v for k, v in {**LARGE, **(more or {})}.items() if k not in without}
        answer = recording_proxy.send("POST", ROUTE, body, headers)
        return answer.status, json.loads(answer.body)

    yield send
    assert recording_proxy.received == []


def handoffs(tmp_path: Path) -> list[str]:
    return sorted(path.name for path in (tmp_path / "home").rglob("reroute_*.pak.json"))


def test_the_default_writes_a_handoff(ask, tmp_path):
    status, answer = ask()
    assert (status, answer["action"]) == (200, "reroute")
    assert answer["seed_prompt"] and handoffs(tmp_path) == [handoff_name("")]
    # The user has to choose the request, so the portable Pak is held back.
    assert answer["authorization_required"] is True and "tip_handoff_pak" not in answer


@pytest.mark.parametrize(
    ("more", "written"),
    [
        ({"include_handoff": False}, False),
        ({"emit_handoff_pak": False}, False),
        ({"include_handoff": True}, True),
        ({"emit_handoff_pak": True}, True),
        ({"include_handoff": False, "emit_handoff_pak": True}, False),
        ({"include_handoff": True, "emit_handoff_pak": False}, True),
        ({"include_handoff": None, "emit_handoff_pak": False}, False),
        ({"include_handoff": None, "emit_handoff_pak": True}, True),
        ({"include_handoff": None, "emit_handoff_pak": None}, False),
        ({"include_handoff": None}, False),  # As before. The Python SDK can send it.
        ({"emit_handoff_pak": None}, True),
        ({"include_handoff": True, "emit_handoff_pak": "x"}, True),
    ],
)
def test_both_names_decide_about_the_file(ask, tmp_path, more, written):
    status, answer = ask(more)
    assert (status, answer["action"]) == (200, "reroute")
    assert bool(answer["seed_prompt"]) == bool(handoffs(tmp_path)) == written
    assert not answer.get("tip_handoff_pak")
    assert (answer.get("pak_omitted_reason") is not None) is written


@pytest.mark.parametrize("name", ["include_handoff", "emit_handoff_pak"])
@pytest.mark.parametrize("value", ["false", "true", "", 0, 1, 0.0, [], {}, [False]])
def test_a_value_that_is_no_boolean_is_refused(ask, tmp_path, name, value):
    status, answer = ask({name: value})
    assert status == 400 and name in answer["error"]["message"]
    assert handoffs(tmp_path) == []


@pytest.mark.parametrize(
    ("more", "state"),
    [
        ({"cache_state": "warm"}, "warm"),
        ({"cache_warmth": "warm"}, "warm"),
        ({"cache_warmth": "expired"}, "expired"),
        ({"cache_state": "expired", "cache_warmth": "warm"}, "expired"),
        ({"cache_state": None, "cache_warmth": "warm"}, "warm"),
        ({}, "cold"),
        ({"cache_warmth": "hot"}, "cold"),
        ({"cache_warmth": ["warm"]}, "cold"),
    ],
)
def test_both_names_give_the_state_of_the_cache(ask, more, state):
    status, answer = ask(more, without=() if "cache_state" in more else ("cache_state",))
    assert (status, answer["cache_state"]) == (200, state)


def log(session: str, read: int, new: int = 100) -> None:
    # Asked for here, because another test file loads this module a second time.
    ledger = monitor.Monitor(import_module("tokenpak.proxy.config").MONITOR_DB)
    ledger.log(
        model=LARGE["model"],
        input_tokens=new,
        output_tokens=10,
        cost=0.0,
        latency_ms=5,
        status_code=200,
        endpoint="https://api.anthropic.com/v1/messages",
        cache_read_tokens=read,
        session_id=session,
    )
    assert monitor._stop_db_write_queue(timeout=5)


@pytest.mark.parametrize(
    ("headers", "more", "session"),
    [
        ({}, {"session_id": "mine"}, "mine"),
        ({}, {"session_id": " mine "}, "mine"),
        ({"X-TokenPak-Session": "mine"}, {}, "mine"),
        ({"X-TokenPak-Session": "mine"}, {"session_id": "mine"}, "mine"),
        ({"X-TokenPak-Session": "mine"}, {"session_id": "other"}, "mine"),
        ({"X-TokenPak-Session": " "}, {"session_id": "mine"}, "mine"),
        ({}, {"session_id": None}, ""),
        ({}, {}, ""),
    ],
)
def test_the_session_of_the_header_or_of_the_body_counts(ask, tmp_path, headers, more, session):
    log("mine", read=50_000)
    status, answer = ask(more, headers, without=("cache_state",))
    assert (status, answer["session_id"]) == (200, session)
    assert answer["cache_state"] == ("warm" if session else "cold")
    ask({**more, "cache_state": "expired"}, headers)
    assert handoffs(tmp_path) == [handoff_name(session)]


@pytest.mark.parametrize(
    "session", [7, True, ["mine"], {"a": 1}, "a\r\nX-Other: 1", "\x00", "\ud800", "s" * 257]
)
def test_a_session_that_is_no_name_is_refused(ask, tmp_path, session):
    status, answer = ask({"session_id": session})
    assert status == 400 and "session_id" in answer["error"]["message"]
    assert handoffs(tmp_path) == []
    status, answer = ask({"session_id": session}, {"X-TokenPak-Session": "mine"})
    assert (status, answer["session_id"]) == (200, "mine")  # The header wins.


@pytest.mark.parametrize("session", ["../../x", "..\\x", "C:/x", "a b", "\u65e5\u672c", "s" * 256])
def test_a_session_names_only_a_file_in_the_folder(ask, tmp_path, session):
    status, answer = ask({"session_id": session})
    assert status == 200
    path = Path(answer["handoff_pak_path"])
    assert path.parent == tmp_path / "home" / "paks" / "handoffs" / "checked" and path.is_file()
    assert [path.name] == handoffs(tmp_path)


@pytest.mark.parametrize(
    "page", [{"Origin": "https://site.test"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}]
)
def test_a_web_page_writes_no_file(ask, tmp_path, page):
    status, answer = ask({"session_id": "mine"}, {"Content-Type": "text/plain", **page})
    assert (status, answer["action"]) == (200, "reroute")
    assert answer["handoff_pak_path"] is None and handoffs(tmp_path) == []


#: A long session about one file, then a message about something else.
LONG = [
    *({"role": "user", "content": f"part {i} of tests/a.py " + "word " * 4_000} for i in range(40)),
    {"role": "user", "content": "Switch gears to Kubernetes ingress in infra/ingress.yaml"},
]


def test_a_request_of_a_web_page_for_a_provider_writes_no_file(
    recording_proxy, tmp_path, monkeypatch
):
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    body = {"model": LARGE["model"], "max_tokens": 5, "messages": LONG}
    url = "https://api.anthropic.com/v1/messages"
    for page, files in (({"Origin": "https://site.test"}, 0), ({}, 1)):
        answer = recording_proxy.send("POST", url, body, {"x-api-key": "k", **page})
        assert answer.getheader("X-TokenPak-Reroute") == "reroute", dict(answer.getheaders())
        assert len(handoffs(tmp_path)) == files


@pytest.fixture
def live(recording_proxy, monkeypatch):
    """Send a request for the provider, and get the path of its handoff file.

    The proxy answers before its background writer saves the ledger row, and a
    question about the session reads that row. So wait until the row is there.
    """
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")

    def rows() -> int:
        with closing(recording_proxy.monitor._read_connection()) as ledger:
            return ledger.execute("SELECT count(*) FROM requests").fetchone()[0]

    def send(messages, session="mine"):
        body = {"model": LARGE["model"], "max_tokens": 5, "messages": messages}
        headers = {"x-api-key": "k", "X-Claude-Code-Session-Id": session}
        url = "https://api.anthropic.com/v1/messages"
        before = rows()
        answer = recording_proxy.send("POST", url, body, headers)
        assert answer.getheader("X-TokenPak-Reroute") == "reroute", dict(answer.getheaders())
        deadline = time.monotonic() + 15
        while rows() == before:
            assert time.monotonic() < deadline, "the ledger row of the request was not written"
            time.sleep(0.01)
        path = answer.getheader("X-TokenPak-Reroute-Handoff-Path")
        return path and Path(path)

    return send


@pytest.mark.timeout(120)  # Long sessions: more than 30 seconds on a busy computer.
def test_a_question_without_the_messages_keeps_the_handoff_of_the_session(live, ask_tool):
    """The tool adds the session by itself, and knows none of its messages."""
    path = live(LONG)
    before = path.read_text(encoding="utf-8")
    assert path.name == handoff_name("mine") and "infra/ingress.yaml" in before
    for more in ({}, {"prompt": "Something else"}):
        told = ask_tool(session_id="mine", cache_warmth="cold", **more)
        assert told["action"] == "reroute" and told["handoff_pak_path"] is None
        assert path.read_text(encoding="utf-8") == before
    told = ask_tool(session_id="mine", cache_warmth="cold", messages=LONG[1:])
    assert told["handoff_pak_path"] == str(path) and path.read_text(encoding="utf-8") != before
    assert ask_tool(session_id="new", cache_warmth="cold")["action"] == "continue"


def test_a_live_request_always_replaces_the_handoff_of_its_session(live):
    path = live(LONG)
    new = {"role": "user", "content": "Switch gears to a new task about docs/b.md"}
    assert live([*LONG[:-1], new]) == path
    assert "docs/b.md" in path.read_text(encoding="utf-8")


def test_a_merged_reply_and_tool_output_keep_the_task_in_the_handoff(live):
    task = "Repair the parser in src/parser.py"
    note = {"type": "text", "text": "Preserve existing error messages."}
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git push"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "RAW-OUTPUT"}
    for reply in ("yes", "[TPK: allow=once]"):
        path = live(
            [
                {"role": "user", "content": [{"type": "text", "text": task}, note]},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Started.\n" + "word " * 60_000}, call],
                },
                {"role": "user", "content": [result, {"type": "text", "text": reply}]},
            ]
        )
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["pak"]["reroute_metadata"]["candidates"] == [task]
        assert task in saved["seed_prompt"] and "Bash (git push)" in saved["seed_prompt"]
        assert "RAW-OUTPUT" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=once]"])
def test_responses_handoff_preserves_task_across_merged_replies_and_tool_output(
    recording_proxy, monkeypatch, reply
):
    """Synthetic Responses handoff keeps the substantive task on both turn 1 and turn 2
    after tool output and merged control replies (seed_second_contains_task == True)."""
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    task = "Repair the ledger migration in billing/ledger.py and keep WAL mode."
    filler = "Keep existing WAL checkpoint tests passing."
    turn1_input = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": task},
                {"type": "input_text", "text": filler},
            ],
        }
    ]
    turn2_input = [
        *turn1_input,
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Checking billing/ledger.py."}],
        },
        {
            "type": "function_call",
            "call_id": "call_resp_1",
            "name": "Bash",
            "arguments": json.dumps({"command": "pytest tests/billing"}),
        },
        {
            "type": "function_call_output",
            "call_id": "call_resp_1",
            "output": "RESPONSES-RAW-TOOL-OUTPUT",
            "status": "completed",
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": reply}],
        },
    ]
    headers = {"Authorization": "Bearer test-key", "X-TokenPak-Session": f"resp-{reply[:3]}"}
    for turn_input in (turn1_input, turn2_input):
        body = {
            "model": "gpt-4o",
            "input": turn_input,
            "history_tokens": 80_000,
            "cache_state": "expired",
        }
        answer = recording_proxy.send("POST", ROUTE, body, headers)
        assert answer.status == 200
        data = json.loads(answer.body)
        assert data["action"] == "reroute"
        assert data["authorization_required"] is True and "tip_handoff_pak" not in data
        assert data["reroute_metadata"]["objective_status"] == "needs_selection"
        assert data["reroute_metadata"]["candidates"] == [task]
        assert task in data["seed_prompt"]
        assert "RESPONSES-RAW-TOOL-OUTPUT" not in json.dumps(data)
        saved = json.loads(Path(data["handoff_pak_path"]).read_text(encoding="utf-8"))
        assert task in saved["seed_prompt"]
        assert "RESPONSES-RAW-TOOL-OUTPUT" not in json.dumps(saved)


def test_a_question_replaces_only_what_no_live_request_of_its_session_wrote(recording_proxy, live):
    """In the names of earlier versions, these two sessions had the same file."""
    path = live(LONG, "a b")
    before = path.read_text(encoding="utf-8")
    for text in ("one", "two"):
        messages = [{"role": "user", "content": f"Complete Task {text} in docs/{text}.md"}]
        asked = {**LARGE, "session_id": "a_b", "messages": messages}
        answer = json.loads(recording_proxy.send("POST", ROUTE, asked).body)
        own = Path(answer["handoff_pak_path"])
        assert own != path and f"Task {text}" in own.read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == before


def test_a_question_without_a_session_gets_its_file(recording_proxy, live):
    """All requests without a session have one file, so nobody keeps it."""
    path = live(LONG, "")
    assert path.name == handoff_name("")
    answer = json.loads(recording_proxy.send("POST", ROUTE, LARGE).body)
    assert answer["handoff_pak_path"] == str(path)
    assert "Unrelated Kubernetes task" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("wrong", ["", "[]", "{}", '{"pak": null}', '{"pak": []}', "[" * 100_000])
def test_a_damaged_handoff_file_is_written_again(ask, tmp_path, wrong):
    _, answer = ask({"session_id": "mine"})
    path = Path(answer["handoff_pak_path"])
    path.write_text(wrong, encoding="utf-8")
    assert ask({"session_id": "mine"})[1]["handoff_pak_path"] == str(path)
    assert json.loads(path.read_text(encoding="utf-8"))["seed_prompt"]


def _refuse_handoffs(real, path, *args, **kwargs):
    if "handoffs" in path.parts:
        raise PermissionError(13, "Access is denied", str(path))
    return real(path, *args, **kwargs)


@pytest.mark.parametrize("write", ["0", "1"])
def test_a_folder_that_cannot_be_read_does_not_stop_the_pause(recording_proxy, monkeypatch, write):
    for name in ("stat", "exists", "open", "read_text", "write_text", "mkdir"):
        real = getattr(Path, name)
        monkeypatch.setattr(
            Path, name, lambda self, *a, _real=real, **k: _refuse_handoffs(_real, self, *a, **k)
        )
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", write)
    body = {"model": LARGE["model"], "max_tokens": 5, "messages": LONG}
    headers = {"x-api-key": "k", "X-Claude-Code-Session-Id": "mine"}
    answer = recording_proxy.send("POST", "https://api.anthropic.com/v1/messages", body, headers)
    assert answer.status == 402 and recording_proxy.received == []
    answer = recording_proxy.send("POST", ROUTE, {**LARGE, "session_id": "mine"})
    assert answer.status == 200 and json.loads(answer.body)["handoff_pak_path"] is None


def test_r8_b1_http_reroute_endpoint_gates_four_followup_pak_and_skips_autosave(
    recording_proxy, tmp_path, monkeypatch
):
    """Codex R8-B1(a)+(b): POST /v1/messages/reroute MUST omit raw tip_handoff_pak and
    skip auto-persisting an ungated portable Pak when requires_authorization_export() is True."""
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    body = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": "Migrate billing/ledger.py carefully."},
            {"role": "assistant", "content": "Starting migration."},
            {"role": "user", "content": "Also check shard 1."},
            {"role": "user", "content": "Also check shard 2."},
            {"role": "user", "content": "Also check shard 3."},
            {"role": "user", "content": "Also check shard 4."},
        ],
        "history_tokens": 85_000,
        "cache_state": "expired",
        "session_id": "r8-b1-http-4fu",
    }
    answer = recording_proxy.send("POST", ROUTE, body)
    assert answer.status == 200
    data = json.loads(answer.body)
    assert data["action"] == "reroute"
    assert data["authorization_required"] is True
    assert data["pak_omitted_reason"] == "authorization_export_gate_required"
    assert "tip_handoff_pak" not in data
    # Auto-save writes only a non-portable omission/control record (zero portable Pak fields).
    assert data["handoff_pak_path"] is not None
    saved = json.loads(Path(data["handoff_pak_path"]).read_text(encoding="utf-8"))
    assert saved["authorization_required"] is True
    assert saved["pak_omitted_reason"] == "authorization_export_gate_required"
    assert "pak_type" not in saved["pak"] and "authority" not in saved["pak"]


@pytest.fixture
def ask_tool(recording_proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{recording_proxy.port}")
    monkeypatch.setenv("TOKENPAK_PORT", str(recording_proxy.port))
    # These tests are about the answer. On a busy computer, the one to a long session can take
    # more than the 5 seconds that the tool waits, and then writes its file in the next test.
    monkeypatch.setattr(tools, "_proxy_post", partial(tools._proxy_post, timeout=25))
    return lambda **asked: json.loads(tools._handle_check_reroute(None, asked))


@pytest.mark.timeout(120)  # Long sessions: more than 30 seconds on a busy computer.
@pytest.mark.parametrize("emit", [True, False])
def test_the_mcp_tool_gets_what_it_asks_for(ask_tool, tmp_path, emit):
    log("mine", read=50_000)
    asked = {"session_id": "mine", "cache_warmth": "expired", "emit_handoff_pak": emit}
    answer = ask_tool(**asked, messages=LONG)
    assert (answer["session_id"], answer["cache_state"]) == ("mine", "expired"), answer
    assert answer["action"] == "reroute" and bool(answer["seed_prompt"]) == emit
    assert not answer.get("tip_handoff_pak")
    assert handoffs(tmp_path) == ([handoff_name("mine")] if emit else [])
