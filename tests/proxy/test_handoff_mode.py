# SPDX-License-Identifier: Apache-2.0
"""``reroute.handoff_mode``: setup, validation, status and the 402 of a held request."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
from types import SimpleNamespace

import pytest
import yaml

from tests.proxy.test_handoff_transfer import (
    AWS_FAKE,
    TASK,
    _approval_count,
    _hold_row,
    _large_request,
    guarded_loopback_proxy,  # noqa: F401
)
from tests.proxy.test_transfer_cli import NO_TASK
from tokenpak._cli_core import build_parser
from tokenpak.config import check
from tokenpak.core._handoff_mode import HANDOFF_VARIABLE, resolve_handoff_mode
from tokenpak.proxy import held_route, reroute
from tokenpak.proxy.tokenpak_guard.contracts import GuardOutcome
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.sdk.client import parse_control_plane_error

# The file that `tokenpak setup` of version 1.38.0 wrote with all of its options:
# --profile balanced --port 8791 --reroute-mode MODE, and a provider key in the environment.
SETUP_1_38_0 = """\
proxy:
  port: 8791
  host: localhost
  provider: anthropic
api_keys: {{}}
profile: balanced
reroute:
  mode: {mode}
"""
NEW = ("actions", "handoff")


@pytest.fixture(autouse=True)
def no_variables(monkeypatch):
    for name in (HANDOFF_VARIABLE, "TOKENPAK_REROUTE_MODE", "TOKENPAK_REROUTE_ENABLED"):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# One place decides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("written", "effective", "valid"),
    [
        ({}, "not_set", True),
        ({"handoff_mode": None}, "not_set", True),
        ({"handoff_mode": "advise"}, "advise", True),
        ({"handoff_mode": " Confirm "}, "confirm", True),
        ({"handoff_mode": "auto"}, "confirm", True),
        ({"handoff_mode": "always"}, "advise", False),
        ({"handoff_mode": ""}, "advise", False),
        ({"handoff_mode": False}, "advise", False),
        ({"handoff_mode": ["auto"]}, "advise", False),
    ],
)
@pytest.mark.parametrize("policy", ["off", "advise", "enforce"])
def test_the_mode_matrix(tmp_path, written, effective, valid, policy):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"reroute": {"mode": policy, **written}}), encoding="utf-8")
    found = reroute.load_reroute_config(path).handoff
    assert found.effective == ("off" if policy == "off" else effective)
    assert found.valid is valid and found.effective != "auto"
    assert "always" not in json.dumps(found.to_dict())
    problems = [p for p in check.check_settings(yaml.safe_load(path.read_text())) if p.error]
    assert [p.name for p in problems] == ([] if valid else ["reroute.handoff_mode"])


def test_the_variable_wins_and_is_checked():
    section = {"handoff_mode": "auto"}
    assert resolve_handoff_mode(section, {HANDOFF_VARIABLE: "advise"}).effective == "advise"
    assert resolve_handoff_mode(section, {HANDOFF_VARIABLE: ""}).configured == "auto"
    wrong = resolve_handoff_mode(section, {HANDOFF_VARIABLE: "sometimes"})
    assert (wrong.effective, wrong.valid) == ("advise", False)
    assert "sometimes" not in wrong.reason
    names = [p.name for p in check.check_variables({HANDOFF_VARIABLE: "sometimes"}) if p.error]
    assert names == [HANDOFF_VARIABLE]
    assert not check.check_variables({HANDOFF_VARIABLE: "auto"}, names=True)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "not_set (not set, as before)"),
        ("confirm", "confirm (set in reroute.handoff_mode)"),
        ("auto", "auto is not available in this version, so confirm applies"),
    ],
)
def test_status_shows_the_mode_and_the_reason(tmp_path, monkeypatch, capsys, value, text):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"reroute": {"handoff_mode": value}}), encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    for more in ((), ("--json",)):
        args = build_parser().parse_args(["reroute", "status", "--db", str(tmp_path / "x"), *more])
        assert args.func(args) == 0
        shown = capsys.readouterr().out
        if more:
            state = json.loads(shown)["config"]["handoff_mode"]
            assert state["configured"] == value and state["auto_available"] is False
        else:
            assert text in shown


# ---------------------------------------------------------------------------
# Setup: only a new file gets the default
# ---------------------------------------------------------------------------


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_PORT", raising=False)

    def run(before=None, *more):
        path = home / "config.yaml"
        if before is not None:
            home.mkdir(parents=True, exist_ok=True)
            path.write_text(before, encoding="utf-8")
        args = build_parser().parse_args(["setup", "--profile", "balanced", "--yes", *more])
        assert args.func(args) in (0, None)
        return yaml.safe_load(path.read_text(encoding="utf-8")).get("reroute")

    return run


@pytest.mark.parametrize("policy", [None, "off", "advise", "enforce"])
def test_a_new_setup_gets_confirm(setup, policy):
    written = setup(None, *(("--reroute-mode", policy) if policy else ()))
    assert written == {**({"mode": policy} if policy else {}), "handoff_mode": "confirm"}


@pytest.mark.parametrize("policy", ["off", "advise", "enforce"])
def test_setup_over_a_file_of_1_38_0_adds_nothing(setup, policy):
    before = SETUP_1_38_0.format(mode=f"'{policy}'")
    assert setup(before, "--reroute-mode", policy) == {"mode": policy}
    assert setup(before) is None
    assert setup("reroute: [damaged", "--reroute-mode", policy) == {"mode": policy}


def test_setup_keeps_a_written_preference(setup):
    before = SETUP_1_38_0.format(mode="advise") + "  handoff_mode: advise\n"
    assert setup(before) == {"handoff_mode": "advise"}


# ---------------------------------------------------------------------------
# The 402 of the proxy
# ---------------------------------------------------------------------------


@pytest.fixture
def proxy(guarded_loopback_proxy, tmp_path):  # noqa: F811
    server = guarded_loopback_proxy
    path = tmp_path / "config.json"
    data = json.loads(path.read_text(encoding="utf-8"))

    def configure(base=None, **section):
        now = {**(base or {}), "spend_guard": data["spend_guard"]}
        now["reroute"] = {**now.get("reroute", {}), **section}
        path.write_text(json.dumps(now), encoding="utf-8")

    def hold(body=None, session="source", **section):
        if section:
            configure(**section)
        answer = server.send_messages(body or _large_request(), session_id=session)
        assert answer.status == 402, answer.body
        return json.loads(answer.body)["error"], answer.body

    def say(text, session="source"):
        body = {**_large_request(), "messages": [{"role": "user", "content": text}]}
        return server.send_messages(body, session_id=session)

    server.configure, server.hold, server.say = configure, hold, say
    return server


def run_command(line, capsys, transfers=None):
    words = shlex.split(line, posix=os.name != "nt")
    assert words[:3] == ["tokenpak", "reroute", "transfer"]
    more = ("--transfer-dir", str(transfers)) if transfers else ()
    args = build_parser().parse_args([*words[1:], *more])
    capsys.readouterr()
    code = args.func(args)
    return SimpleNamespace(code=code, **capsys.readouterr()._asdict())


@pytest.mark.parametrize("policy", ["off", "advise", "enforce"])
def test_an_upgrade_of_1_38_0_changes_no_byte(proxy, monkeypatch, policy):
    """Each answer is the one of a proxy without the new code."""
    proxy.configure(yaml.safe_load(SETUP_1_38_0.format(mode=f"'{policy}'")))
    written = []
    original = held_route._with_handoff

    def recorded(outcome):
        written.append((outcome.response_body, original(outcome).response_body))
        return original(outcome)

    monkeypatch.setattr(held_route, "_with_handoff", recorded)
    task = "[TPK: reroute=skip] " + TASK if policy == "enforce" else TASK
    body = _large_request()
    body["messages"][-1]["content"] = task
    error, raw = proxy.hold(body)
    assert not set(NEW) & set(error) and "new session" not in error["message"]
    assert raw == _hold_row(proxy.audit_db, error["pending_id"])["block_response"]
    assert proxy.say("maybe later").status == 402
    assert proxy.say("no").status == 200
    assert len(written) >= 3 and all(before == after for before, after in written)
    assert proxy.received == []


@pytest.mark.parametrize("value", ["advise", "confirm", "auto", "always"])
def test_reroute_off_wins(proxy, value):
    error, _raw = proxy.hold(mode="off", handoff_mode=value)
    assert not set(NEW) & set(error) and "reroute transfer" not in error["message"]


def check_choices(error, *, once="yes"):
    """Structured output and plain text offer the same three actions."""
    send, cancel, fresh = error["actions"]
    assert (send["reply"], cancel["reply"], fresh["id"]) == (once, "no", "reroute")
    message = error["message"]
    assert f"'{once}'" in message and "'no'" in message
    assert fresh["preview_command"] in message
    assert ("command" in fresh) is ("--confirm" in message)
    if "command" in fresh:
        assert fresh["command"] in message
    # No text of the request, neither quoted nor in a field.
    assert "billing" not in json.dumps(error) and "ledger" not in json.dumps(error)
    # The parser of the SDK knows each action.
    parsed = parse_control_plane_error(402, {"error": error})
    if parsed is not None:
        assert len(parsed._retained_actions) == 3 and not parsed._skipped_action_ids
    return fresh


@pytest.mark.parametrize("value", ["advise", "always"])
def test_advise_offers_a_preview_only(proxy, capsys, monkeypatch, value):
    def never(*_args, **_kwargs):
        raise AssertionError("made a forecast")

    monkeypatch.setattr(held_route, "_forecast", never)
    error, _raw = proxy.hold(handoff_mode=value)
    fresh = check_choices(error)
    assert "command" not in fresh and error["handoff"]["effective"] == "advise"
    assert ("so advise applies" in error["message"]) is (value == "always")
    shown = run_command(fresh["preview_command"], capsys)
    assert shown.code == 0 and TASK in shown.out
    assert _hold_row(proxy.audit_db, error["pending_id"])["status"] == "pending"


@pytest.mark.parametrize("value", ["confirm", "auto"])
def test_one_confirmation_starts_the_transfer(proxy, capsys, value):
    error, _raw = proxy.hold(handoff_mode=value)
    hold_id = error["pending_id"]
    fresh = check_choices(error)
    handoff = error["handoff"]
    assert handoff["recommended"] and handoff["has_task"] and handoff["messages"] == 3
    assert handoff["auto_available"] is False and handoff["effective"] == "confirm"
    assert ("auto is not available" in error["message"]) is (value == "auto")
    # The answer itself did nothing.
    assert _hold_row(proxy.audit_db, hold_id)["status"] == "pending"
    assert proxy.received == [] and _approval_count(proxy.audit_db) == 0
    assert not proxy.transfer_dir.exists()

    done = run_command(fresh["command"], capsys, proxy.transfer_dir)
    assert done.code == 0 and TASK in done.out
    assert _hold_row(proxy.audit_db, hold_id)["status"] == "transferred"
    assert proxy.received == []


@pytest.mark.parametrize("value", ["advise", "confirm", "auto"])
def test_send_once_and_cancel_work_as_before(proxy, value):
    error, _raw = proxy.hold(handoff_mode=value)
    unclear = proxy.say("maybe later")
    assert unclear.status == 402
    again = json.loads(unclear.body)["error"]
    assert again["pending_id"] == error["pending_id"] and len(again["actions"]) == 3
    assert proxy.received == []
    assert proxy.say("yes").status == 200 and len(proxy.received) == 1
    assert TASK.encode() in proxy.received[0].content

    second, _raw = proxy.hold(session="other")
    assert second["pending_id"] != error["pending_id"]
    assert proxy.say("no", "other").status == 200 and len(proxy.received) == 1
    assert _hold_row(proxy.audit_db, second["pending_id"])["status"] == "discarded"


def test_confirm_without_a_recommendation_offers_the_preview(proxy):
    error, _raw = proxy.hold(handoff_mode="confirm", min_savings_usd=1000)
    assert "command" not in check_choices(error)
    assert error["handoff"]["recommended"] is False


def test_a_choice_to_continue_here_is_respected(proxy):
    proxy.configure(handoff_mode="confirm")
    body = _large_request()
    body["messages"][-1]["content"] = "[TPK: reroute=skip] " + TASK
    error, _raw = proxy.hold(body)
    assert "command" not in check_choices(error)


def test_a_large_request_gets_no_automatic_preview(proxy, monkeypatch):
    size = len(json.dumps(_large_request()))
    monkeypatch.setattr(held_route, "_MAX_AUTOMATIC_PREVIEW_BYTES", size - 100)
    error, _raw = proxy.hold(handoff_mode="confirm")
    assert "command" not in check_choices(error)
    assert error["handoff"]["recommended"] is False


def test_a_handoff_without_a_task_has_no_confirm_command(proxy):
    error, _raw = proxy.hold(NO_TASK, handoff_mode="confirm")
    assert "command" not in check_choices(error)
    assert error["handoff"]["has_task"] is False and "no task" in error["message"]


@pytest.mark.parametrize("failure", ["credential", "forecast"])
def test_a_failure_keeps_the_answer_of_today(proxy, monkeypatch, failure):
    body = _large_request(f"Use the key {AWS_FAKE}.") if failure == "credential" else None
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    if failure == "forecast":
        monkeypatch.setattr(held_route, "_forecast", lambda *_a: 1 / 0)
    error, raw = proxy.hold(body, handoff_mode="confirm")
    assert raw == _hold_row(proxy.audit_db, error["pending_id"])["block_response"]
    assert AWS_FAKE.encode() not in raw


def test_the_enforced_pause_of_a_held_request(proxy, capsys):
    error, _raw = proxy.hold(mode="advise", handoff_mode="confirm")
    proxy.configure(mode="enforce", handoff_mode="confirm")
    answer = proxy.say("yes")
    paused = json.loads(answer.body)["error"]
    assert answer.status == 402 and paused["type"] == "tokenpak_reroute_recommended"
    combined = "[TPK: allow=once reroute=skip] continue"
    fresh = check_choices({**paused, "topic_drift": {}}, once=combined)
    assert paused["seed_prompt"] is None and proxy.received == []
    assert run_command(fresh["command"], capsys, proxy.transfer_dir).code == 0
    assert _hold_row(proxy.audit_db, error["pending_id"])["status"] == "transferred"


@pytest.mark.parametrize("value", [None, "confirm"])
def test_the_enforced_pause_of_a_new_request_stays(proxy, value):
    error, _raw = proxy.hold(mode="enforce", handoff_mode=value)
    assert error["type"] == "tokenpak_reroute_recommended"
    assert not set(NEW) & set(error) and TASK in error["seed_prompt"]
    assert "reroute transfer" not in error["message"]


@pytest.mark.parametrize("change", ["kind", "no approval"])
def test_a_hard_stop_offers_nothing(proxy, change):
    """Also not when its hold is open."""
    error, _raw = proxy.hold(handoff_mode="auto")
    plain = {"message": "m", "requires_approval": change == "kind"}
    outcome = GuardOutcome(
        "hard_block" if change == "kind" else "block",
        response_body=json.dumps({"error": plain}).encode(),
        http_status=402,
        pending_id=error["pending_id"],
    )
    assert held_route._with_handoff(outcome) is outcome


@pytest.mark.parametrize("end", ["expired", "cancelled", "sent", "unknown"])
def test_an_ended_hold_gets_no_choices(proxy, end):
    error, raw = proxy.hold(handoff_mode="confirm")
    hold_id = error["pending_id"]
    store = PendingStore(str(proxy.audit_db))
    if end == "expired":
        with sqlite3.connect(proxy.audit_db) as conn:
            conn.execute("UPDATE pending_requests SET expires_at = 5")
    elif end == "cancelled":
        assert proxy.say("no").status == 200
    elif end == "sent":
        assert store.consume(hold_id) is not None
    else:
        hold_id = "tpg_0123456789abcdef"
    plain = json.dumps({"error": {"message": "m", "requires_approval": True}}).encode()
    outcome = GuardOutcome("block", response_body=plain, http_status=402, pending_id=hold_id)
    assert held_route._with_handoff(outcome) is outcome
