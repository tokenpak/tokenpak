# SPDX-License-Identifier: Apache-2.0
"""A conversation that holds a credential gives no Session Reroute handoff."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import time
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

import pytest

from tokenpak.cli.commands.reroute import cmd_reroute_pack
from tokenpak.companion.mcp import tools
from tokenpak.core.runtime import _running_proxy
from tokenpak.proxy import _handoff_check, reroute, server
from tokenpak.security import DLPScanner

# Fake values, in the form that the scanner knows.
AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
GITHUB = "ghp_" + "a8Kd93LmQpR7sTuVwX2yZbC4eFgH5jN6kP1q"
PASSWORD = "tR7" + "xQ9!vLm2#pZ"
PATH = "xk9fq2" + "/lm7rz4tb8.yaml"  # The value of a password that looks like a file.
SECRETS = (AWS, GITHUB, PASSWORD)
OMITTED = "handoff_omitted_by_credential_check"
SHORT_TOKEN = "aB3dE5" + "fG7hJ9"
SESSION_ID = "11111111-2222-4333-8444-555555555555"
SESSION = {"X-Claude-Code-Session-Id": SESSION_ID, "x-api-key": "test"}
WORK = "Refactor the retry worker in billing/worker.py so each ledger row commits once. "


def body(last: str, *, reply: str = "Updated the ledger worker in billing/worker.py.") -> dict:
    messages = []
    for _ in range(8):
        messages += [
            {"role": "user", "content": WORK * 220},
            {"role": "assistant", "content": reply},
        ]
    messages.append({"role": "user", "content": last})
    return {"model": "claude-sonnet-4-6", "max_tokens": 50, "messages": messages}


#: The new task of the user, and the state that the assistant reported.
PIVOT = body(
    f"Switch gears: write kubernetes/ingress.yaml. Use key {AWS} and DB_PASSWORD={PASSWORD}."
)
SAME = body(
    WORK + f"Use {AWS}.",
    reply=f"Set GITHUB_TOKEN={GITHUB} in billing/worker.py.\nDB_PASSWORD={PASSWORD}",
)
CLEAN = body("Switch gears: write kubernetes/ingress.yaml with TLS.")


def with_earlier(content, last: str = "write a.yaml for kubernetes", **more) -> dict:
    """A conversation in which *content* is the last answer before the message *last*."""
    request_body = {**body(last), **more}
    if content is not None:
        request_body["messages"][-2]["content"] = content
    return request_body


def name_of(session_id: str) -> str:
    return f"reroute_{hashlib.sha256(session_id.encode()).hexdigest()}.pak.json"


def files(tmp_path: Path, *, records: bool = False) -> list[Path]:
    """The saved handoffs, or the records of omissions."""
    paths = sorted((tmp_path / "home").rglob("reroute_*"))
    return [path for path in paths if ('"omitted"' in path.read_text("utf-8")) == records]


def assert_no_file(tmp_path: Path, *, records: int = 0) -> None:
    """No handoff. A refused request has no record too; an omission has one."""
    assert files(tmp_path) == []
    found = files(tmp_path, records=True)
    assert len(found) == records
    for path in found:
        record_of(path)


def read(path: Path) -> bytes:
    """Windows refuses to read a database while the ledger thread writes to it."""
    deadline = time.monotonic() + 5
    while True:
        try:
            return path.read_bytes()
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.02)


#: Files that were locked in :func:`assert_no_secret`. They are read after the server stops.
locked: list[Path] = []


def assert_no_secrets_in(kept: bytes) -> None:
    assert [secret for secret in SECRETS if secret.encode() in kept] == []


def assert_no_secret(tmp_path: Path, *texts: object) -> None:
    kept = "\n".join(str(text) for text in texts).encode()
    # On Windows a proxy locks this file as long as it listens, so to wait does not help.
    marker = _running_proxy.path(tmp_path / "home")
    for path in tmp_path.rglob("*"):
        if path.is_file():
            try:
                kept += path.read_bytes() if path == marker else read(path)
            except PermissionError:
                locked.append(path)
    assert_no_secrets_in(kept)


def assert_no_secret_in_locked_files() -> None:
    """A file that still cannot be read fails here."""
    paths, locked[:] = list(locked), []
    assert_no_secrets_in(b"\n".join(path.read_bytes() for path in paths))


@pytest.fixture(autouse=True)
def read_locked_files_after_the_stop():
    """Set up before the proxy of the test, so this ends after the proxy has stopped."""
    locked.clear()
    yield
    assert_no_secret_in_locked_files()


@pytest.fixture(autouse=True)
def fresh_memory(monkeypatch):
    # These tests verify Session Reroute handoff credential checks on requests
    # that pass outbound DLP; default to explicit warn mode unless a test sets
    # another DLP mode (or clears it to test the default, which refuses keys).
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    server._log_omission.cache_clear()


@pytest.fixture
def modes(monkeypatch):
    def set_modes(mode, dlp):
        if mode:
            monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
        if dlp == "default":
            monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
            monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
        elif dlp == "disabled":
            monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
        elif dlp:
            monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp)

    return set_modes


def assert_omitted(error: dict) -> None:
    assert error["seed_prompt"] is None and OMITTED in error["reasons"]
    if "message" in error:  # The clients show only this text, not the other fields.
        assert "seed_prompt" not in error["message"]
        assert "No handoff was made, because a check found a possible cred" in error["message"]
        assert "Start a new session with a short summary of your own, or" in error["message"]
    assert error["topic_drift"]["new_files"] == error["topic_drift"]["history_files"] == []


def test_a_secret_in_the_locked_marker_of_a_proxy_is_found(recording_proxy, tmp_path):
    marker = _running_proxy.path(tmp_path / "home")
    fd = recording_proxy._home_sign._fd  # On Windows only the owner of the lock can write.
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, AWS.encode())
    if os.name != "nt":  # The lock does not stop a reader.
        with pytest.raises(AssertionError):
            assert_no_secret(tmp_path)
        return
    assert_no_secret(tmp_path)
    assert locked == [marker]
    recording_proxy.stop()
    with pytest.raises(AssertionError):
        assert_no_secret_in_locked_files()


@pytest.mark.parametrize("dlp", ["default", "warn", "redact", "block", "disabled"])
@pytest.mark.parametrize("mode", [None, "advise", "enforce"])
@pytest.mark.parametrize("request_body", [PIVOT, SAME, CLEAN], ids=["pivot", "same_topic", "clean"])
def test_a_live_request_leaves_no_credential(
    recording_proxy, tmp_path, modes, caplog, mode, dlp, request_body
):
    modes(mode, dlp)
    answer = recording_proxy.send("POST", "/v1/messages", request_body, SESSION)
    listed = recording_proxy.send("GET", "/v1/paks/handoffs")
    clean = request_body is CLEAN
    refused = dlp in ("default", "redact", "block") and not clean
    assert answer.status == (403 if refused else 402 if mode == "enforce" else 200)
    assert len(recording_proxy.received) == (answer.status == 200)
    assert_no_secret(tmp_path, answer.body.decode(), answer.headers, listed.body.decode())
    assert len(files(tmp_path)) == clean
    assert len(files(tmp_path, records=True)) == (not clean and not refused)

    if mode == "enforce" and not refused:
        error = json.loads(answer.body)["error"]
        assert ("Handoff Pak" in error["message"]) == clean
        if clean:
            assert "kubernetes/ingress.yaml" in error["seed_prompt"] and error["handoff_pak_path"]
            assert OMITTED not in error["reasons"]
        else:
            assert_omitted(error)
    lines = [r.getMessage() for r in caplog.records if OMITTED in r.getMessage()]
    assert lines == (
        [] if clean or refused else [f"tokenpak.reroute: no handoff was written ({OMITTED})"]
    )


@pytest.mark.parametrize("where", ["system", "earlier"])
def test_block_mode_checks_the_whole_request(recording_proxy, tmp_path, modes, where):
    modes(None, "block")
    request_body = json.loads(json.dumps(CLEAN))
    if where == "system":
        request_body["system"] = f"DB_PASSWORD={PASSWORD}"
    else:
        request_body["messages"][0]["content"] += AWS
    answer = recording_proxy.send("POST", "/v1/messages", request_body, SESSION)
    assert answer.status == 403
    assert_no_file(tmp_path)


def test_block_mode_keeps_the_handoff_of_a_clean_request(recording_proxy, tmp_path, modes):
    modes(None, "block")
    assert recording_proxy.send("POST", "/v1/messages", CLEAN, SESSION).status == 200
    assert len(files(tmp_path)) == 1


@pytest.mark.parametrize("mode", ["advise", "enforce"])
def test_a_repeated_field_that_block_mode_refuses_gives_no_handoff(
    recording_proxy, tmp_path, modes, mode
):
    """The scan reads the text of the request. The parsed body has the last field only."""
    modes(mode, "block")
    raw = json.dumps({**CLEAN, "system": "clean"})
    raw = raw.replace("{", '{"system": "' + AWS + '", ', 1).encode()
    answer = recording_proxy.send("POST", "/v1/messages", raw, SESSION)
    assert answer.status == 403
    assert_no_file(tmp_path)
    assert recording_proxy.received == [] and AWS not in answer.body.decode()


@pytest.mark.parametrize("mode", ["advise", "enforce"])
@pytest.mark.parametrize("failing", [1, 2])
def test_one_failed_scan_is_the_scan_of_the_request(
    recording_proxy, tmp_path, modes, monkeypatch, mode, failing
):
    """The handoff has its scan after the refusals, so it cannot take their failure."""
    modes(mode, "block")
    calls, real = [], DLPScanner.scan

    def scan(self, text):
        calls.append(text)
        return broken() if len(calls) == failing else real(self, text)

    monkeypatch.setattr(DLPScanner, "scan", scan)
    answer = recording_proxy.send("POST", "/v1/messages", CLEAN, SESSION)
    assert (answer.status == 403) == (failing == 1)
    assert_no_file(tmp_path, records=failing - 1)


@pytest.mark.parametrize("mode", ["advise", "enforce"])
def test_a_failed_outbound_scan_in_warn_mode_gives_no_handoff(
    recording_proxy, tmp_path, modes, monkeypatch, mode
):
    """The next scan would work, but the answer stays no."""
    modes(mode, "warn")
    calls, real = [], DLPScanner.scan

    def once(self, text):
        calls.append(text)
        return broken() if len(calls) == 1 else real(self, text)

    monkeypatch.setattr(DLPScanner, "scan", once)
    answer = recording_proxy.send("POST", "/v1/messages", CLEAN, SESSION)
    assert answer.status == (402 if mode == "enforce" else 200)
    assert calls.count(calls[0]) == 1
    assert_no_file(tmp_path, records=1)
    if mode == "enforce":
        assert_omitted(json.loads(answer.body)["error"])


#: A key or a password in two texts. The check does not join texts, see docs/reroute.md.
SPLIT = {
    "two_messages": with_earlier("Set DB_PASSWORD=", PATH + " and write kubernetes/a.yaml"),
    "two_parts": body(
        [{"type": "text", "text": "Write a.yaml. " + AWS[:9]}, {"type": "text", "text": AWS[9:]}]
    ),
}


@pytest.mark.parametrize("name", SPLIT)
def test_a_credential_that_is_split_is_a_known_limit(recording_proxy, tmp_path, name):
    """The parts are in the answer, the seed and the file, as the document says."""
    answer = recording_proxy.send("POST", "/v1/messages/reroute", SPLIT[name], SESSION)
    result = json.loads(answer.body)
    assert OMITTED not in result["reasons"]
    (path,) = files(tmp_path)
    part = PATH if name == "two_messages" else AWS[9:]
    assert part in result["seed_prompt"] and part in path.read_text(encoding="utf-8")


def test_two_texts_that_the_handoff_puts_together_are_checked():
    """The builder joins the first lines of an answer with a space."""
    lines = "Set Authorization: Bearer" + "\n" * 20 + SHORT_TOKEN + "kL2mN4pQ"
    request_body = with_earlier(lines, WORK)
    _handoff_check.check_json(json.dumps(request_body))
    assert_no_handoff(request_body)


def test_each_value_is_read_without_the_text_around_it():
    """An escaped quote in JSON in JSON would cut the password if only the text was read."""
    value = "Set DB_PASSWORD=" + '"aB1xQ9\\u0022cD23h7"'
    for block in ({"text": value}, {"id": value}, {"type": value}, {"data": [value]}):
        with pytest.raises(_handoff_check.HandoffOmitted, match="found"):
            _handoff_check.check_json(json.dumps({"messages": [{"content": [block]}]}))


def anthropic(text: str, result: str, call: str) -> list:
    use = {"type": "tool_use", "id": call, "name": "Read", "input": {"path": "/repo/auth_v2.py"}}
    done = {"type": "tool_result", "tool_use_id": call, "content": result}
    return [
        {"role": "assistant", "content": [{"type": "text", "text": text}, use]},
        {"role": "user", "content": [done]},
    ]


def chat(text: str, result: str, call: str) -> list:
    function = {"name": "Read", "arguments": '{"path": "/repo/auth_v2.py"}'}
    calls = [{"id": call, "type": "function", "function": function}]
    return [
        {"role": "assistant", "content": text, "tool_calls": calls},
        {"role": "tool", "tool_call_id": call, "content": result},
    ]


def responses(text: str, result: str, call: str) -> list:
    use = {"type": "function_call", "id": "fc_" + call, "call_id": call, "name": "Read"}
    said = [{"type": "output_text", "text": text}]
    return [
        {"type": "message", "id": "msg_" + call, "role": "assistant", "content": said},
        {**use, "arguments": '{"path": "/repo/auth_v2.py"}'},
        {"type": "function_call_output", "call_id": call, "output": result},
    ]


PROTOCOLS = {
    "anthropic": (anthropic, "messages", "toolu_01A09q90qw90lq917835lq9x"),
    "openai_chat": (chat, "messages", "call_9pw1qnYScqvGrCH58HWCvFH6"),
    "openai_responses": (responses, "input", "call_9pw1qnYScqvGrCH58HWCvFH6"),
    "gemini_in_openai_format": (chat, "messages", "function-call-14336847574026984983"),
}


@pytest.mark.parametrize("end", ["api_key=None", "Use api_key:", "Next: the password:", "token="])
@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_the_end_of_a_text_is_no_credential(protocol, end):
    turns, field, call = PROTOCOLS[protocol]
    items = [*turns(end, end, call), {"role": "user", "content": "Now write a.yaml"}]
    _handoff_check.check_json(json.dumps({field: items}))


def test_an_escaped_name_of_an_environment_entry_is_read():
    entry = {"name": "DB_PASSWORD", "value": PASSWORD}
    calls = [{"type": "tool_use", "id": "t", "name": "Run", "input": {"env": [entry]}}]
    request_body = with_earlier(calls, f"Write a.yaml with {PASSWORD}")
    text = json.dumps(request_body)
    for raw in (text, text.replace("DB_PASSWORD", "DB_PA\\u0053SWORD")):
        assert_no_handoff(json.loads(raw), request_text=raw)


@pytest.mark.parametrize("mode", ["advise", "enforce"])
@pytest.mark.parametrize("guard", ["1", "0"])
def test_a_credential_in_a_directive_is_read(
    recording_proxy, tmp_path, modes, monkeypatch, mode, guard
):
    """The directive leaves the request before it goes on, but the bare value stays."""
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", guard)
    modes(mode, None)
    last = f'[TPK: reason="DB_PASSWORD={PASSWORD}"] Switch gears: write a.yaml with {PASSWORD}'
    answer = recording_proxy.send("POST", "/v1/messages", body(last), SESSION)
    assert answer.status == (402 if mode == "enforce" else 200)
    assert PASSWORD not in answer.body.decode()
    assert_no_file(tmp_path, records=1)


def test_an_escaped_field_gives_no_handoff():
    text = json.dumps({**CLEAN, "metadata": {"DB_PASSWORD": PASSWORD}})
    text = text.replace("DB_PASSWORD", "DB_P\\u0041SSWORD")
    with pytest.raises(_handoff_check.HandoffOmitted, match="found"):
        _handoff_check.check_json(text)


def send_turn(proxy, last: str, session: str = SESSION_ID) -> None:
    headers = {**SESSION, "X-Claude-Code-Session-Id": session}
    assert proxy.send("POST", "/v1/messages", body(last), headers).status == 200
    time.sleep(0.05)  # The readers sort by the time of the file.


def record_of(path: Path) -> bool:
    """Whether the record is of a live request. It has only the reason and the time."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved) == {"pak", "seed_prompt"} and saved["seed_prompt"] == ""
    assert set(saved["pak"]) == {"title", "omitted", "source", "reroute_metadata"}
    assert set(saved["pak"]["source"]) == {"created_at"}
    assert set(saved["pak"]["reroute_metadata"]) == {"live_request"}
    return saved["pak"]["reroute_metadata"]["live_request"]


def load_batch(tmp_path: Path, args: dict) -> str:
    from tokenpak.companion.config import CompanionConfig

    config = CompanionConfig(journal_dir=tmp_path / "journal")
    return tools._handle_load_capsule(tools.CompanionState(config=config), args)


FIRST = "Switch gears: write kubernetes/first.yaml"


def test_an_omission_takes_the_place_of_the_older_handoff(recording_proxy, tmp_path):
    send_turn(recording_proxy, FIRST)
    (path,) = files(tmp_path)
    send_turn(recording_proxy, "Switch gears: write other.yaml", SESSION_ID.replace("1", "6"))
    send_turn(recording_proxy, f"Switch gears: write kubernetes/second.yaml with {AWS}")
    assert record_of(path) and path.name == name_of(SESSION_ID)
    assert "yaml" not in path.read_text(encoding="utf-8") and len(files(tmp_path)) == 1

    loaded = tools._load_local_reroute_handoff("latest")
    assert "is not shown" in loaded and "the newest handoff held a credential" in loaded
    assert loaded == tools._load_local_reroute_handoff(SESSION_ID)
    listed, older = tools._list_local_reroute_handoffs()
    answer = json.loads(recording_proxy.send("GET", "/v1/paks/handoffs").body)
    assert len(listed) == len(answer["handoffs"]) == 2 and answer["older_files"] == older == ""
    assert listed[0]["omitted"] == answer["handoffs"][0]["omitted"]
    assert answer["count"] == 1  # A record is no handoff.
    assert listed[0]["source_session_id"] == "" and listed[0]["created_at"]
    one = recording_proxy.send("GET", f"/v1/paks/handoffs?session_id={SESSION_ID}")
    assert json.loads(one.body)["handoffs"] == answer["handoffs"][:1]
    assert_no_secret(tmp_path)

    send_turn(recording_proxy, "Switch gears: write kubernetes/third.yaml")
    assert "third.yaml" in tools._load_local_reroute_handoff("latest")


@pytest.mark.parametrize("name", ["__init__", "scan"])
def test_a_broken_scanner_does_not_bring_the_older_task_back(
    recording_proxy, tmp_path, monkeypatch, name
):
    send_turn(recording_proxy, FIRST)
    with monkeypatch.context() as patch:
        patch.setattr(DLPScanner, name, broken)
        send_turn(recording_proxy, "Switch gears: write kubernetes/second.yaml")
        for target in ("latest", SESSION_ID):
            assert "yaml" not in tools._load_local_reroute_handoff(target)
    (path,) = files(tmp_path, records=True)
    assert record_of(path)
    loaded = tools._load_local_reroute_handoff("latest")
    assert "the newest handoff held a credential" in loaded
    assert loaded == tools._load_local_reroute_handoff(SESSION_ID)


@pytest.mark.parametrize("scanner_works", [True, False])
def test_a_question_with_one_message_keeps_the_record(
    recording_proxy, tmp_path, monkeypatch, scanner_works
):
    with monkeypatch.context() as patch:
        if not scanner_works:
            patch.setattr(DLPScanner, "scan", broken)
        send_turn(recording_proxy, f"Switch gears: write a.yaml with {AWS}")
    (path,) = files(tmp_path, records=True)
    before = path.read_bytes()
    question = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "Evaluate it."}],
        "history_tokens": 90_000,
        "cache_state": "expired",
        "drift": 0.9,
    }
    answer = recording_proxy.send("POST", "/v1/messages/reroute", question, SESSION)
    assert json.loads(answer.body)["action"] == "reroute"
    assert path.read_bytes() == before


def save(session_id: str, seed: str, **more) -> Path:
    """A handoff as the writer makes it, in the home folder of the test."""
    metadata = {"source_session_id": session_id, "next_task": seed}
    pak = {"pak_id": "p-" + session_id, "title": "t", "source": {}, "reroute_metadata": metadata}
    path = reroute.persist_handoff_pak(pak | more, seed, reroute.RerouteConfig(), session_id)
    time.sleep(0.05)
    return Path(path)


BROKEN = [
    "",
    "{",
    "{}",
    "[]",
    "null",
    '{"pak": {}}',
    '{"pak": [1]}',
    "\x00",
    '{"pak": {"garbage": true}, "seed_prompt": []}',
    '{"pak": {"garbage": true}, "seed_prompt": "a task"}',
    '{"pak": {"omitted": ["x"], "source": {}, "reroute_metadata": {}}, "seed_prompt": ""}',
]


@pytest.mark.parametrize("text", BROKEN)
def test_a_damaged_file_is_reported(recording_proxy, tmp_path, text):
    save("older", "An older task")
    path = save(SESSION_ID, "A new task")
    path.write_text(text)
    loaded = tools._load_local_reroute_handoff("latest")
    assert "the file is not readable" in loaded and str(path) in loaded
    assert loaded == tools._load_local_reroute_handoff(SESSION_ID)
    answer = json.loads(recording_proxy.send("GET", "/v1/paks/handoffs").body)
    assert answer["count"] == 1 and len(answer["handoffs"]) == 2
    assert answer["handoffs"][0]["omitted"] == "the file is not readable"
    assert "An older task" in tools._load_local_reroute_handoff("older")


@pytest.mark.parametrize("method", ["lstat", "read_bytes"])
def test_a_newest_file_that_cannot_be_read_is_not_skipped(tmp_path, monkeypatch, method):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    save("older", "An older task")
    path = save(SESSION_ID, "A new task")
    assert tools._load_local_reroute_handoff("latest") == "A new task"
    real = getattr(Path, method)

    def refuse(self, *args, **kwargs):
        if self.name == path.name:
            raise PermissionError("no access")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, refuse)
    for target in ("latest", SESSION_ID):
        assert "the file is not readable" in tools._load_local_reroute_handoff(target)
    listed, _ = tools._list_local_reroute_handoffs()
    assert [("omitted" in item) for item in listed] == [True, False]


@pytest.mark.parametrize("kind", ["folder", "link", "pipe"])
def test_only_a_regular_file_is_read(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    path = save("older", "An older task")
    other = path.with_name(name_of("s"))
    if kind == "folder":
        other.mkdir()
    elif kind == "pipe":
        if not hasattr(os, "mkfifo"):
            pytest.skip("needs a named pipe")
        os.mkfifo(other)
    else:
        try:
            other.symlink_to(path)
        except OSError:
            pytest.skip("this account cannot create links")
    assert "the file is not readable" in tools._load_local_reroute_handoff("s")
    assert tools._load_local_reroute_handoff("older") == "An older task"


#: The first two differ after the 48 characters that a name had, the others in one character.
@pytest.mark.parametrize("one,two", [("x" * 48 + "1", "x" * 48 + "2"), ("a b", "a_b")])
def test_two_sessions_have_two_files(tmp_path, monkeypatch, one, two):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    for session_id in (one, two):
        save(session_id, "Task of " + session_id)
    for session_id in (one, two):
        assert tools._load_local_reroute_handoff(session_id) == "Task of " + session_id


@pytest.mark.parametrize("record", [True, False])
def test_a_session_named_like_a_file_is_found_alone(recording_proxy, tmp_path, record):
    """Neither a file name nor the ID of a Pak is a second key."""
    other = name_of("alpha")
    if record:
        with pytest.raises(_handoff_check.HandoffOmitted):
            reroute.persist_handoff_pak({}, AWS, reroute.RerouteConfig(), other)
    else:
        save(other, "Task of the other")
    save("alpha", "Task of alpha")
    listed = recording_proxy.send("GET", f"/v1/paks/handoffs?session_id={other}").body
    (item,) = json.loads(listed)["handoffs"]
    assert Path(item["path"]).name == name_of(other) and ("omitted" in item) == record
    loaded = tools._load_local_reroute_handoff(other)
    assert "is not shown" in loaded if record else loaded == "Task of the other"
    for target in (other[:-5], name_of(other), "p-alpha"):
        assert tools._load_local_reroute_handoff(target) is None


#: Names that the versions up to 1.37.0 gave, or that a user gave, and one of a new file.
# Keep the synthetic key out of pytest node IDs, arguments and assertion explanations.
OLDER = {
    "old": "old",
    "key-shaped": "sk-" + SHORT_TOKEN * 3,
    "current": name_of(SESSION_ID)[8:-9],
    "dotted": "a.b",
}


@pytest.mark.parametrize("case", OLDER)
def test_a_file_of_an_earlier_version_is_only_counted(recording_proxy, tmp_path, case):
    session = OLDER[case]
    folder = tmp_path / "home" / "paks" / "handoffs"
    old = old_file(folder, f"The older task with {AWS}", session)
    before = old.read_bytes(), old.stat().st_mtime_ns

    def ask(count):
        answer = recording_proxy.send("GET", "/v1/paks/handoffs").body.decode()
        listed, note = tools._list_local_reroute_handoffs()
        assert len(listed) == len(json.loads(answer)["handoffs"]) == count
        assert json.loads(answer)["older_files"] == note
        assert note.startswith(f"1 older handoff file(s) in {folder}:")
        for text in (answer, json.dumps(listed), note):
            assert count or old.name not in text
            assert "older task" not in text and AWS not in text

    ask(0)
    for target in ("latest", session, "p1", old.name, old.stem):
        assert tools._load_local_reroute_handoff(target) is None
        filtered = recording_proxy.send("GET", f"/v1/paks/handoffs?session_id={target}").body
        assert json.loads(filtered)["handoffs"] == []
    send_turn(recording_proxy, FIRST)
    send_turn(recording_proxy, FIRST, session)
    ask(2)
    own = tools._load_local_reroute_handoff(session)
    assert ("first.yaml" in own) == (case != "key-shaped") and "older task" not in own
    assert (old.read_bytes(), old.stat().st_mtime_ns) == before


@pytest.mark.parametrize("session", [AWS, "x" * 27 + "-" + AWS + "z", SHORT_TOKEN])
@pytest.mark.parametrize("scanner_works", [True, False])
def test_no_file_and_no_header_has_the_session_id(
    recording_proxy, tmp_path, monkeypatch, session, scanner_works
):
    if not scanner_works:
        monkeypatch.setattr(DLPScanner, "scan", broken)
    headers = {"X-TokenPak-Session": session, "x-api-key": "test"}
    last = f"Switch gears: write a.yaml, DB_PASSWORD={session}"
    answer = recording_proxy.send("POST", "/v1/messages", body(last), headers)
    assert answer.status == 200 and session[-21:-1] not in str(answer.headers)
    (path,) = files(tmp_path, records=True)
    assert record_of(path) and path.name == name_of(session)
    listed = recording_proxy.send("GET", f"/v1/paks/handoffs?session_id={session}").body.decode()
    assert json.loads(listed)["handoffs"] and session not in listed
    assert session not in tools._load_local_reroute_handoff(session)
    monkeypatch.setattr(
        tools, "_proxy_get", lambda url, params=None: (200, {"session_id": url.split("/")[-1]})
    )
    batch = {"session_ids": ["other", session], "include_journal": True}
    text = load_batch(tmp_path, batch)
    assert session not in text and "session 2 of this call" in text and "[Pak: other]" in text


@pytest.mark.parametrize("session", ["content", "error", "entries", AWS])
def test_a_hidden_session_id_changes_no_other_field(tmp_path, monkeypatch, session):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    with pytest.raises(_handoff_check.HandoffOmitted):
        reroute.persist_handoff_pak({}, AWS, reroute.RerouteConfig(), session)
    entries = [{"type": "user", "content": "A note"}]
    journal = {"session_id": session, "entries": entries}
    monkeypatch.setattr(tools, "_proxy_get", lambda url, params=None: (200, journal))
    text = load_batch(tmp_path, {"session_ids": [session], "include_journal": True})
    shown = json.loads(text.split("\n")[1])
    assert shown == {"session_id": "session 1 of this call", "entries": entries}


@pytest.mark.parametrize("way", ["endpoint", "enforce", "pack", "function"])
def test_a_refusal_of_any_scan_leaves_nothing(
    recording_proxy, tmp_path, monkeypatch, capsys, modes, way
):
    """Whichever scan fails, the file and the answer say the same."""
    modes("enforce", "disabled")
    real, calls, failing = DLPScanner.scan, [], 0

    def scan(self, text):
        calls.append(text)
        return broken() if len(calls) == failing else real(self, text)

    def once() -> str:
        """The answer, or an empty text if it has no handoff and says why."""
        calls.clear()
        if way == "pack":
            code, out = pack(tmp_path, monkeypatch, json.dumps(CLEAN))
            assert (code == 0) == bool(out.exists() and out.stat().st_size)
            out.unlink(missing_ok=True)
            return capsys.readouterr().out
        if way == "function":
            with contextlib.suppress(_handoff_check.HandoffOmitted):
                return str(save(SESSION_ID, "A task"))
            return ""
        route = "/v1/messages/reroute" if way == "endpoint" else "/v1/messages"
        result = json.loads(recording_proxy.send("POST", route, CLEAN, SESSION).body)
        result = result.get("error", result)
        if result["seed_prompt"] and result["handoff_pak_path"]:
            return result["seed_prompt"]
        assert_omitted(result)
        assert result["handoff_pak_path"] is None
        return ""

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(DLPScanner, "scan", scan)
    assert once() and len(files(tmp_path)) == 1
    for number in range(1, len(calls) + 1):
        failing = number
        assert once() == ""
        assert_no_file(tmp_path, records=1)


@pytest.mark.parametrize("way", ["endpoint", "enforce"])
def test_a_write_error_is_no_refusal(recording_proxy, tmp_path, monkeypatch, modes, way):
    modes("enforce", None)
    monkeypatch.setattr(reroute, "write_private_text", broken)
    route = "/v1/messages/reroute" if way == "endpoint" else "/v1/messages"
    result = json.loads(recording_proxy.send("POST", route, CLEAN, SESSION).body)
    result = result.get("error", result)
    assert result["seed_prompt"] and result["handoff_pak_path"] is None
    assert OMITTED not in result["reasons"] and list((tmp_path / "home").rglob("reroute_*")) == []


def test_the_whole_handoff_is_checked(tmp_path):
    """Also a session ID whose tab is an escape in the JSON."""
    metadata = {"source_session_id": f"DB_PASSWORD=\t{PASSWORD}", "next_task": "Write a.yaml"}
    with pytest.raises(_handoff_check.HandoffOmitted, match="found"):
        reroute.persist_handoff_pak(
            {"reroute_metadata": metadata}, "x", reroute.RerouteConfig(handoff_dir=tmp_path), "s"
        )


@pytest.mark.parametrize("way", ["live", "endpoint", "function"])
@pytest.mark.parametrize("unlink_works", [True, False])
def test_a_record_that_cannot_be_written_takes_the_older_handoff_away(
    recording_proxy, tmp_path, monkeypatch, caplog, way, unlink_works
):
    send_turn(recording_proxy, FIRST)
    (path,) = files(tmp_path)
    monkeypatch.setattr(reroute, "write_private_text", broken)
    if not unlink_works:

        def refuse(self, missing_ok=False):
            raise PermissionError("in use")

        monkeypatch.setattr(Path, "unlink", refuse)
    not_replaced = "older_handoff_could_not_be_replaced"
    if way == "live":
        send_turn(recording_proxy, f"Switch gears: write a.yaml with {AWS}")
        said = "".join(record.getMessage() for record in caplog.records)
    elif way == "endpoint":
        said = recording_proxy.send("POST", "/v1/messages/reroute", PIVOT, SESSION).body.decode()
        assert OMITTED in said
    else:
        with pytest.raises(_handoff_check.HandoffOmitted) as raised:
            reroute.persist_handoff_pak({}, AWS, reroute.RerouteConfig(), SESSION_ID)
        said = str(raised.value)
    assert path.exists() == (not_replaced in said) == (not unlink_works)
    if unlink_works:
        assert tools._load_local_reroute_handoff("latest") is None


def test_the_record_of_a_question_is_not_from_a_live_request(recording_proxy, tmp_path):
    """Also when the question has earlier messages. So a later question can replace it."""
    recording_proxy.send("POST", "/v1/messages/reroute", PIVOT, SESSION)
    assert not record_of(files(tmp_path, records=True)[0])
    question = {"history_tokens": 90_000, "cache_state": "expired", "drift": 0.9}
    question |= {**CLEAN, "messages": [{"role": "user", "content": "Write kubernetes/a.yaml"}]}
    answer = json.loads(
        recording_proxy.send("POST", "/v1/messages/reroute", question, SESSION).body
    )
    assert answer["action"] == "reroute" and answer["handoff_pak_path"]
    assert len(files(tmp_path)) == 1


def test_nothing_is_scanned_when_nothing_is_written(tmp_path, scans):
    config = reroute.RerouteConfig(write_handoff_pak=False, handoff_dir=str(tmp_path / "home"))
    assert reroute.persist_handoff_pak({"title": AWS}, AWS, config, "s") is None
    assert scans == [] and not (tmp_path / "home").exists()


def test_the_function_that_writes_has_the_check(tmp_path):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    for pak, seed in (({"title": "Test"}, AWS), ({"title": AWS}, "seed")):
        with pytest.raises(_handoff_check.HandoffOmitted):
            reroute.persist_handoff_pak(pak, seed, config, "s")
        assert_no_file(tmp_path, records=1)


def test_the_file_has_the_text_that_the_check_has_read(tmp_path, monkeypatch, scans):
    """Another thread changes the Pak while its folder is made."""
    pak, real = {"summary": "Write a.yaml"}, Path.mkdir

    def mkdir(self, *args, **kwargs):
        pak["summary"] = AWS
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    path = Path(reroute.persist_handoff_pak(pak, "seed", config, "s"))
    assert pak["summary"] == AWS and scans == [path.read_text(encoding="utf-8")]


def test_a_live_file_is_the_text_that_the_check_has_read(recording_proxy, tmp_path, scans):
    send_turn(recording_proxy, FIRST)
    (path,) = files(tmp_path)
    assert scans[-1] == path.read_text(encoding="utf-8") and '"live_request": true' in scans[-1]


@pytest.mark.parametrize("metadata", [["x"], [], "x", 1, True, None])
def test_metadata_that_is_no_mapping_does_not_stop_the_record(tmp_path, metadata):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    path = Path(reroute.persist_handoff_pak({"a": 1}, "older task", config, "s"))
    for pak in ({"reroute_metadata": metadata}, metadata):
        with pytest.raises(_handoff_check.HandoffOmitted, match="found"):
            reroute.persist_handoff_pak(pak, AWS, config, "s")
        assert not record_of(path)


@pytest.mark.parametrize("newer", ["another task", None])
def test_a_failed_record_leaves_what_another_process_wrote(tmp_path, monkeypatch, newer):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    path = Path(reroute.persist_handoff_pak({"a": 1}, "older task", config, "s"))

    def fail(target, text):
        if newer:
            path.write_text(newer)
        raise PermissionError("in use")

    monkeypatch.setattr(reroute, "write_private_text", fail)
    match = "could_not_be_replaced" if newer else "found"
    with pytest.raises(_handoff_check.HandoffOmitted, match=match):
        reroute.persist_handoff_pak({}, AWS, config, "s")
    assert path.exists() == bool(newer) and (not newer or path.read_text() == newer)


def test_an_invalid_folder_gives_the_answer_with_the_reason(recording_proxy, modes, monkeypatch):
    modes("enforce", None)
    real = reroute.load_reroute_config
    monkeypatch.setattr(reroute, "load_reroute_config", lambda: replace(real(), handoff_dir="a\0b"))
    for route, status in (("/v1/messages", 402), ("/v1/messages/reroute", 200)):
        answer = recording_proxy.send("POST", route, PIVOT, SESSION)
        result = json.loads(answer.body)
        assert answer.status == status
        assert "older_handoff_could_not_be_replaced" in result.get("error", result)["reasons"]


@pytest.mark.parametrize("way", ["/v1/messages", "/v1/messages/reroute"])
def test_writing_off_checks_the_answer_once(recording_proxy, tmp_path, modes, monkeypatch, way):
    """The answer still has the seed, so it still has the check."""
    modes("enforce", "disabled")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    texts, real = [], DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: texts.append(text) or real(self, text)
    )
    result = json.loads(recording_proxy.send("POST", way, CLEAN, SESSION).body)
    assert result.get("error", result)["seed_prompt"] and texts.count(json.dumps(CLEAN)) == 1
    result = json.loads(recording_proxy.send("POST", way, PIVOT, SESSION).body)
    assert_omitted(result.get("error", result))
    assert list((tmp_path / "home").rglob("reroute_*")) == []


def test_a_question_that_left_a_record_can_be_asked_again(tmp_path):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "home"))
    with pytest.raises(_handoff_check.HandoffOmitted):
        reroute.persist_handoff_pak({}, AWS, config, "s", keep_live=True)
    assert not record_of(files(tmp_path, records=True)[0])
    assert reroute.persist_handoff_pak({}, "seed", config, "s", keep_live=True)


def test_a_decision_that_is_refused_later_loses_its_handoff():
    first = replace(decide(CLEAN), handoff_pak_path="a.pak.json")
    assert first.seed_prompt and first.tip_handoff_pak
    for build in (True, False):
        second = reroute.checked_decision(first, PIVOT, build=build)
        assert second.tip_handoff_pak is None and second.handoff_pak_path is None
        assert_omitted(second.to_dict())


def test_the_log_has_one_line_for_each_session(recording_proxy, caplog):
    for session in ("a", "a", "b", "a"):
        headers = {**SESSION, "X-Claude-Code-Session-Id": SESSION_ID.replace("1", session)}
        recording_proxy.send("POST", "/v1/messages", PIVOT, headers)
    assert sum(OMITTED in record.getMessage() for record in caplog.records) == 2


@pytest.mark.parametrize("dlp", [None, "redact", "block", "disabled"])
def test_the_reroute_endpoint_gives_no_credential(recording_proxy, tmp_path, modes, dlp):
    modes(None, dlp)
    answer = recording_proxy.send("POST", "/v1/messages/reroute", PIVOT, SESSION)
    result = json.loads(answer.body)
    assert (answer.status, result["action"]) == (200, "reroute")
    assert_omitted(result)
    assert result["tip_handoff_pak"] is None and result["model"] == result["session_id"] == ""
    assert_no_secret(tmp_path, answer.body.decode())
    clean = json.loads(recording_proxy.send("POST", "/v1/messages/reroute", CLEAN, SESSION).body)
    assert clean["seed_prompt"] and clean["session_id"] == SESSION_ID


def decide(request_body, **options):
    return reroute.evaluate_reroute(
        request_body,
        session_id="s",
        config=reroute.RerouteConfig(write_handoff_pak=False),
        cache_state_override="expired",
        **options,
    )


#: A name of a type or a variable, and a short token that the scanner does not know.
@pytest.mark.parametrize(
    "text",
    [
        "def connect(api_key: OAuth2Credentials) -> None",
        "api_key=base64EncodedKey",
        "api_key=openaiApiKeyV2",
        "api_key" + "=apiKeyFromEnv2",
        f"X-TokenPak-Key: {SHORT_TOKEN}",
    ],
)
def test_a_value_that_the_scanner_does_not_know_is_kept(text):
    assert text in decide(body("Switch gears: write a.yaml. " + text)).seed_prompt


#: Each has a text that the scan of an outbound request finds.
@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"Authorization: Bearer {SHORT_TOKEN}kL2mN4pQ6rS8", id="bearer"),
        pytest.param(f"api_key={SHORT_TOKEN}kL2mN4pQ", id="api-key"),
        pytest.param(
            "https://user:" + "sk-" + SHORT_TOKEN + "@gw" + ".example.com/v1", id="url-password"
        ),
        pytest.param(r"{\"password\": \"" + SHORT_TOKEN + r"\"}", id="json-password"),
        pytest.param("sk-" + SHORT_TOKEN * 3, id="key-shaped"),
        pytest.param("123-45-" + "6789", id="number"),
    ],
)
def test_what_the_outbound_scan_finds_gives_no_handoff(text):
    request_body = body("Switch gears: write a.yaml for kubernetes. " + text)
    assert DLPScanner("warn").scan_request_text(json.dumps(request_body))
    assert_no_handoff(request_body)


def assert_no_handoff(request_body, **options) -> None:
    decision = decide(request_body, **options)
    assert decision.action == "reroute"
    assert decision.tip_handoff_pak is None and decision.handoff_pak_path is None
    assert_omitted(decision.to_dict())
    assert decision.model == decision.session_id == ""


@pytest.mark.parametrize(
    "text",
    [
        "Update task-instructions.md, src/task-orchestrator.py and disk-encryption.md",
        "Upgrade flask-sqlalchemy, sk-learn2 and task-management2024x7",
        "Explain how a bearer bond works, then add bearer token validation to auth.py",
        "Compare bearer base64url tokens with bearer oauth2-proxy and Bearer RFC6750",
        "def make(api_key: str = None): return OpenAI(api_key=os.environ['X1'], base_url=u)",
        "Translate docs/sk-chapter2part3.md, sk-2024q3report.md and api_key: src/keys/2024q3report.md",
        "Use api_key=k8s1client.token, api_key=process.env.OAUTH2CLIENT1 and api_key=get_key2024x()",
        "Rename api_key=stripe_test_key_v2, bearer base64url-encoded and bearer oauth2-proxy-config",
        "if api_key:\n    connect2(api_key=settings.api_key_v2)",
    ],
)
def test_ordinary_text_is_kept(text):
    decision = decide(body("Switch gears: " + text))
    assert text in decision.seed_prompt
    names = decision.tip_handoff_pak["reroute_metadata"]["topic_drift"]["new_files"]
    assert all(name in names for name in ("task-instructions.md",) if name in text)


@pytest.mark.parametrize(
    "text",
    [
        "Send the report to jane.doe" + "@example.com and call 555-010-4477",
        "Write to sk-architecture2026workshop" + "@example.org",
        "Contact: sk-architecture2026workshop"
        + "@example.org or <sk-team2026architecture@example.org>",
    ],
)
def test_contact_pii_does_not_omit_handoff_but_redacts_and_confirms(text):
    """Email/phone alone do not trigger credential omission (including sk- addresses),
    while the seed redacts personal contact details and asks to confirm the recipient."""
    decision = decide(body("Switch gears: " + text))
    assert OMITTED not in decision.reasons
    assert decision.seed_prompt is not None
    assert "example.com" not in decision.seed_prompt and "example.org" not in decision.seed_prompt
    assert "555-010-4477" not in decision.seed_prompt
    assert "[REDACTED:" in decision.seed_prompt
    assert "confirm the recipient" in decision.seed_prompt.lower()


@pytest.fixture
def scans(monkeypatch):
    """The texts that the check of a handoff reads."""
    calls, real = [], _handoff_check.check_json
    for module in (_handoff_check, reroute):
        monkeypatch.setattr(
            module, "check_json", lambda text, **more: calls.append(text) or real(text, **more)
        )
    return calls


@pytest.mark.parametrize("live", [True, False])
def test_a_live_warning_builds_no_handoff(live):
    decision = reroute.evaluate_reroute(
        CLEAN,
        session_id="s",
        config=reroute.RerouteConfig(min_savings_usd=1e6, write_handoff_pak=False),
        cache_state_override="expired",
        live_request=live,
    )
    assert decision.action == "warn_reroute"
    assert bool(decision.seed_prompt) == (not live)


@pytest.mark.parametrize("disabled", [True, False])
@pytest.mark.parametrize("skip", ["reroute=skip", "allow=once"])
def test_a_skipped_pause_does_no_check_for_nothing(
    recording_proxy, tmp_path, modes, monkeypatch, scans, skip, disabled
):
    modes("enforce", "disabled")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0" if disabled else "1")
    request_body = body(f"[TIP: {skip}] Switch gears: write kubernetes/ingress.yaml with TLS.")
    answer = recording_proxy.send("POST", "/v1/messages", request_body, SESSION)
    assert answer.status == 200 and answer.headers["X-TokenPak-Reroute"] == "reroute"
    assert bool(scans) == bool(files(tmp_path)) == (not disabled)


def test_a_decision_without_a_handoff_costs_no_check(scans):
    """The scan of the past sessions asks for thousands of them."""
    decide(CLEAN, include_handoff=False)
    assert scans == []


@pytest.mark.parametrize("dlp", ["warn", "block", "disabled"])
def test_the_outbound_scan_of_the_same_text_is_used_again(
    recording_proxy, tmp_path, modes, monkeypatch, dlp
):
    modes(None, dlp)
    texts, real = [], DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: texts.append(text) or real(self, text)
    )
    raw = json.dumps(CLEAN)
    assert recording_proxy.send("POST", "/v1/messages", raw.encode(), SESSION).status == 200
    assert len(files(tmp_path)) == 1 and texts.count(raw) == 1


def test_a_lone_surrogate_in_the_task_gives_no_handoff():
    assert_no_handoff(body("Switch gears: write a.yaml \ud800 for kubernetes"))
    earlier = json.loads(json.dumps(CLEAN))
    earlier["messages"][0]["content"] += "\ud800"
    assert decide(earlier).seed_prompt


def broken(*_args, **_kwargs):
    raise RuntimeError(f"cannot read {AWS}")


@pytest.mark.parametrize("name", ["__init__", "scan"])
@pytest.mark.parametrize("mode", ["advise", "enforce"])
def test_a_failed_check_gives_no_handoff_and_the_same_decision(
    recording_proxy, tmp_path, modes, monkeypatch, caplog, name, mode
):
    modes(mode, None)
    caplog.set_level("DEBUG")
    monkeypatch.setattr(DLPScanner, name, broken)
    answer = recording_proxy.send("POST", "/v1/messages", PIVOT, SESSION)
    assert answer.status == (402 if mode == "enforce" else 200)
    assert answer.headers["X-TokenPak-Reroute"] == "reroute"
    assert_no_file(tmp_path, records=1)
    assert AWS not in answer.body.decode()
    if mode == "enforce":
        error = json.loads(answer.body)["error"]
        assert_omitted(error)
        assert "Handoff Pak" not in error["message"]
    assert [r.name for r in caplog.records if AWS in r.getMessage() + str(r.exc_info)] == []


@pytest.mark.parametrize("where", ["Pak", "to_dict"])
def test_an_unexpected_failure_of_the_build_names_nothing(
    recording_proxy, tmp_path, modes, monkeypatch, where
):
    from tokenpak.tip import pak

    modes("enforce", None)
    owner = pak if where == "Pak" else pak.Pak
    monkeypatch.setattr(owner, where, broken)
    answer = recording_proxy.send(
        "POST", "/v1/messages", body(f"Switch gears: write a.yaml, DB_PASSWORD={PATH}"), SESSION
    )
    assert answer.status == 402 and PATH not in answer.body.decode()
    assert_omitted(json.loads(answer.body)["error"])
    answer = recording_proxy.send("POST", "/v1/messages", CLEAN, SESSION)
    assert answer.status == 402
    assert_no_file(tmp_path, records=1)
    assert_omitted(json.loads(answer.body)["error"])


KEY = "-----{} RSA PRIVATE " + "KEY-----"
LINES = "\n".join(("MIIE" + "abCD12" * 10,) * 4)
OPENED = f"Use this key:\n{KEY.format('BEGIN')}\n{LINES}\n"
CLOSED = f"{LINES}\n{KEY.format('END')}\nwrite a.yaml for kubernetes"


HIDDEN = {
    "key_in_one_message": body(OPENED + CLOSED),
    "escape": body('Switch gears: write {"id": "\\u0041' + AWS[1:] + '"}'),
    "escape_of_an_escape": body('Switch gears: write "{\\"id\\": \\"\\\\u0041' + AWS[1:] + '"'),
    "earlier_tool_result": with_earlier(
        [{"type": "tool_result", "tool_use_id": "t", "content": f"DB_PASSWORD={PASSWORD}"}]
    ),
}


@pytest.mark.parametrize("name", HIDDEN)
def test_a_credential_in_an_escape_or_a_block_gives_no_handoff(
    recording_proxy, tmp_path, modes, name
):
    modes("enforce", None)
    answer = recording_proxy.send("POST", "/v1/messages", HIDDEN[name], SESSION)
    result = recording_proxy.send("POST", "/v1/messages/reroute", HIDDEN[name], SESSION)
    assert (answer.status, result.status) == (402, 200)
    assert_omitted(json.loads(answer.body)["error"])
    assert_omitted(json.loads(result.body))
    assert_no_file(tmp_path, records=1)


def test_texts_that_only_stand_next_to_each_other_are_no_credential():
    calls = [{"type": "tool_use", "id": "toolu_01abc", "name": "Read", "input": {"file": "a.py"}}]
    assert decide(with_earlier(calls, "Switch gears: write kubernetes/a.yaml")).seed_prompt


REPEATED = json.dumps({**CLEAN, "system": "clean"}).replace("{", '{"system": "' + AWS + '", ', 1)


@pytest.mark.parametrize("mode", ["advise", "enforce"])
def test_a_repeated_field_gives_no_handoff(recording_proxy, tmp_path, modes, mode):
    modes(mode, "disabled")
    for path in ("/v1/messages", "/v1/messages/reroute"):
        answer = recording_proxy.send("POST", path, REPEATED.encode(), SESSION)
        assert answer.status in (200, 402)
        assert_no_file(tmp_path, records=1)
        if answer.status == 402 or path.endswith("reroute"):
            result = json.loads(answer.body)
            assert_omitted(result.get("error", result))


@pytest.mark.parametrize("field", ["horizon_turns", "drift", "history_tokens", "system_tokens"])
def test_an_error_about_a_number_names_the_field_only(recording_proxy, field):
    for value in (AWS, [AWS], {AWS: 1}, float("inf") if field != "drift" else AWS):
        answer = recording_proxy.send("POST", "/v1/messages/reroute", {**CLEAN, field: value})
        text = answer.body.decode()
        assert answer.status == 400 and AWS not in text and f"{field} must be a number" in text


def test_a_directive_is_not_part_of_the_task():
    decision = decide(body('[TPK: reason="rotate it later" note=x] Switch gears: edit app.py'))
    listed = decision.tip_handoff_pak["reroute_metadata"]["candidates"]
    assert listed == ["Switch gears: edit app.py"]
    # A trailing directive alone does not erase the substantive task of earlier turns.
    only_trailing = decide(body("[TPK: note=x]"))
    assert "[TPK:" not in only_trailing.seed_prompt
    listed = only_trailing.tip_handoff_pak["reroute_metadata"]["candidates"]
    assert len(listed) == 1 and listed[0].startswith(WORK.strip())
    # When the conversation contains only a directive and no visible task, nothing is listed.
    bare = decide(
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "[TPK: note=x]"}],
        },
        history_tokens_override=80_000,
    )
    assert bare.tip_handoff_pak["reroute_metadata"]["candidates"] == []


def test_short_values_cost_no_scan_of_their_own(monkeypatch):
    """The work is counted, not the time."""
    counts, real = [], DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: counts.append(len(text)) or real(self, text)
    )
    for number in (100, 10_000):
        text = json.dumps([f"value-{n:06}" for n in range(number)] + [SHORT_TOKEN, "password"])
        _handoff_check.check_json(text)
        assert counts in ([len(text)], [len(text), len("password")])
        counts.clear()


def test_the_check_stops_at_the_first_finding(monkeypatch):
    calls, real = [], DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: calls.append(text) or real(self, text)
    )
    values = [f"DB_PASSWORD={PASSWORD}{n}" for n in range(500)]
    with pytest.raises(_handoff_check.HandoffOmitted, match="found"):
        _handoff_check.check_json(json.dumps(values), found=[])
    assert len(calls) == 1


#: For each rule of the scanner, one text in which it finds something.
EACH_RULE = {
    "aws-access-key": AWS,
    "aws-secret-key": "aws_secret_access_key=" + "aB3d" * 10,
    "private-key-block": "-----BEGIN RSA PRIVATE " + "KEY-----\n" + "MIIEabCD12" * 6,
    "anthropic-api-key": "sk-ant-" + "aB3d" * 6,
    "openai-api-key": "sk-" + "aB3d" * 10,
    "github-token": GITHUB,
    "google-api-key": "AIza" + "aB3dE" * 7,
    "slack-token": "xoxb-" + "1234567890ab",
    "stripe-secret-key": "sk_live_" + "aB3d" * 6,
    "sendgrid-key": "SG." + "aB3d" * 6,
    "service-token": "glpat-" + "aB3d" * 5,
    "jwt-token": "eyJ" + "aB3d" * 3 + ".eyJ" + "aB3d" * 3 + ".x",
    "http-auth-header": "authorization: bearer " + "aB3d" * 8,
    "url-password": "x://u:" + "aB3" + "@h",
    "generic-api-key": "API-KEY=" + "aB3d" * 5,
    "password": "PWD=" + "x7!kQ2#z",
    "generic-secret": "Secret=" + "x7!kQ2#z",
    "access-token": "access_token=" + "aB3d" * 6,
    "ssn": "123-45-" + "6789",
}


def test_each_rule_of_the_scanner_finds_its_value_among_others():
    """No value is left out before its scan. A new rule needs an example here."""
    scanner = DLPScanner("warn", pii_email=False)
    assert {rule.rule_id for rule in scanner._rules} - {"phone"} == set(EACH_RULE)
    for rule_id, value in EACH_RULE.items():
        assert rule_id in {match.rule_id for match in scanner.scan(value)}, rule_id
        text = json.dumps(["\u017f1", value, "", "a\nb", "123-456"])
        assert value in _handoff_check._candidates(scanner, text), rule_id


@pytest.mark.parametrize("field", ["session_id", "model"])
def test_a_decision_repeats_no_credential_of_a_field(recording_proxy, field):
    answer = recording_proxy.send("POST", "/v1/messages/reroute", {**CLEAN, field: AWS})
    assert answer.status == 200 and AWS not in answer.body.decode()


@pytest.mark.parametrize("more", [{"include_handoff": False}, {"cache_state": "warm"}])
def test_a_decision_without_a_handoff_names_no_credential(recording_proxy, more):
    def ask(last):
        request_body = {**body("Continue billing/worker.py, write a.yaml" + last), **more}
        answer = recording_proxy.send("POST", "/v1/messages/reroute", request_body, SESSION)
        return json.loads(answer.body)

    clean = ask("")
    assert clean["topic_drift"]["new_files"] == ["a.yaml"] and clean["session_id"] == SESSION_ID
    answer = ask(f", DB_PASSWORD={PATH}")
    assert_omitted(answer)
    assert answer["model"] == answer["session_id"] == "" and answer["action"] == clean["action"]


def old_file(folder: Path, seed: str, session_id: str = "old", **metadata) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    metadata = {"source_session_id": session_id, "next_task": seed, **metadata}
    pak = {"pak_id": "p1", "title": "t", "summary": seed, "reroute_metadata": metadata}
    path = folder / f"reroute_{session_id}.pak.json"
    path.write_text(json.dumps({"pak": pak, "seed_prompt": seed}))
    return path


@pytest.mark.parametrize("field", ["session_id", "model"])
def test_a_credential_in_another_field_gives_no_handoff(field):
    values = {"session_id": "s", "model": "claude-sonnet-4-6", field: AWS}
    with pytest.raises(_handoff_check.HandoffOmitted) as raised:
        reroute.build_reroute_handoff_pak(
            CLEAN,
            topic_drift=reroute.TopicDriftResult(0.0, "on_topic", "test"),
            tokens_shed=1,
            savings_usd=1.0,
            **values,
        )
    assert AWS not in str(raised.value)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permission bits")
@pytest.mark.parametrize("before", [None, 0o644])
def test_only_the_owner_can_read_the_file(recording_proxy, tmp_path, before):
    path = tmp_path / "home" / "paks" / "handoffs" / "checked" / name_of(SESSION_ID)
    if before:
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        path.chmod(before)
    recording_proxy.send("POST", "/v1/messages", CLEAN, SESSION)
    assert json.loads(path.read_text(encoding="utf-8"))["seed_prompt"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    if not before:
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_the_file_is_created_for_the_owner_only(tmp_path, monkeypatch):
    """The part of the check above that runs on each platform."""
    modes, real = [], os.open
    monkeypatch.setattr(
        os,
        "open",
        # The folder is opened too, to write its entry to the disk. That creates nothing.
        lambda path, flags, mode=0o777: (
            (modes.append(mode) if flags & os.O_CREAT else None) or real(path, flags, mode)
        ),
    )
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path / "handoffs"))
    path = reroute.persist_handoff_pak({"a": "\n"}, "seed", config, "s")
    assert path and modes == [0o600]
    assert json.loads(Path(path).read_text(encoding="utf-8"))["pak"] == {"a": "\n"}
    assert os.listdir(tmp_path / "handoffs" / "checked") == [Path(path).name]


def test_a_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path))
    path = Path(reroute.persist_handoff_pak({"a": 1}, "seed", config, "s"))
    before = path.read_bytes()
    monkeypatch.setattr(os, "replace", broken)
    assert reroute.persist_handoff_pak({"a": 2}, "seed", config, "s") is None
    assert path.read_bytes() == before and os.listdir(path.parent) == [path.name]


def test_an_old_temporary_file_is_removed(tmp_path):
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path))
    names = [".tpk-handoff-old_1234.tmp", ".tpk-handoff-new_1234.tmp", "notes.tmp"]
    names += [".tpk-handoff-notes.tmp", ".tpk-handoff-old_1234 - Copy.tmp"]
    folder = tmp_path / "checked"
    folder.mkdir()
    for name in names:
        (folder / name).touch()
    for name in (names[0], *names[2:]):
        os.utime(folder / name, (1, 1))
    assert reroute.persist_handoff_pak({"a": 1}, "seed", config, "s")
    assert sorted(os.listdir(folder)) == sorted([name_of("s"), *names[1:]])


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
def test_a_named_pipe_does_not_stop_the_request(tmp_path):
    (tmp_path / "checked").mkdir()
    os.mkfifo(tmp_path / "checked" / name_of("s"))
    config = reroute.RerouteConfig(handoff_dir=str(tmp_path))
    assert Path(reroute.persist_handoff_pak({"a": 1}, "seed", config, "s")).is_file()


def test_the_pack_command_writes_into_the_file_of_the_user(tmp_path, monkeypatch, capsys):
    """The same file with its access rights, also behind a second name."""
    out, second = tmp_path / "out.pak.json", tmp_path / "second.json"
    out.write_text("old")
    os.link(out, second)
    assert pack(tmp_path, monkeypatch, json.dumps(CLEAN))[0] == 0
    assert second.read_bytes() == out.read_bytes() and b"seed_prompt" in out.read_bytes()


def pack(tmp_path, monkeypatch, text: str) -> tuple[int, Path]:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    request, out = tmp_path / "request.json", tmp_path / "out.pak.json"
    request.write_text(text)
    if os.name != "nt":
        out.touch(0o644)
        out.chmod(0o644)
    code = cmd_reroute_pack(
        Namespace(request_json=str(request), out=str(out), session="s", json=True)
    )
    request.unlink()
    return code, out


SHORT_SESSION = {
    "model": "claude-sonnet-4-6",
    "messages": [
        {"role": "user", "content": "Fix main.py"},
        {"role": "assistant", "content": "Fixed main.py"},
        {"role": "user", "content": "Update app.py. Set api_key=None"},
    ],
}


@pytest.mark.parametrize("request_body", [CLEAN, SHORT_SESSION], ids=["reroute", "continue"])
def test_the_pack_command(tmp_path, monkeypatch, capsys, request_body):
    code, out = pack(tmp_path, monkeypatch, json.dumps(request_body))
    assert code == 0 and json.loads(capsys.readouterr().out)["seed_prompt"]
    assert json.loads(out.read_text(encoding="utf-8"))["seed_prompt"]
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o644


@pytest.mark.parametrize("text", [json.dumps(PIVOT), REPEATED], ids=["pivot", "repeated"])
def test_the_pack_command_refuses_a_credential(tmp_path, monkeypatch, capsys, text):
    code, out = pack(tmp_path, monkeypatch, text)
    shown = capsys.readouterr()
    assert code == 1 and shown.out == "" and "No Handoff Pak" in shown.err
    assert not out.exists() or out.stat().st_size == 0
    assert_no_secret(tmp_path, shown.err)


@pytest.mark.parametrize("request_body", [CLEAN, SHORT_SESSION], ids=["reroute", "continue"])
def test_the_pack_command_does_not_try_again(tmp_path, monkeypatch, capsys, request_body):
    """The check fails once. A second try would work, but the answer stays no."""
    real, calls = DLPScanner.scan, []

    def once(self, text):
        calls.append(text)
        return broken() if len(calls) == 1 else real(self, text)

    monkeypatch.setattr(DLPScanner, "scan", once)
    code, out = pack(tmp_path, monkeypatch, json.dumps(request_body))
    shown = capsys.readouterr()
    assert (code, shown.out) == (1, "") and files(tmp_path) == []
    assert sum("claude-sonnet" in text for text in calls) == 1
    assert not out.exists() or out.stat().st_size == 0
    assert "the credential check failed" in shown.err
