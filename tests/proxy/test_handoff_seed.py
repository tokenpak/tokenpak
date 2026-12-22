# SPDX-License-Identifier: Apache-2.0
"""A handoff keeps the task of the user, its progress and its open work, and nothing secret."""

from __future__ import annotations

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.protocol.pak import Pak
from tokenpak.proxy.reroute import (
    RerouteConfig,
    TopicDriftResult,
    build_reroute_handoff_pak,
    evaluate_reroute,
)

SHAPES = ["messages", "chat", "responses"]
TASK = "Migrate billing/ledger.py to WAL mode. Do not change the public API."
OUTPUT = "TOOL-OUTPUT-MARKER " * 20
KEY = "sk-" + "ant-api03-" + "Ab3dEf6hIj" * 9 + "AA"


def user(*texts):
    return ("user", texts)


def says(text):
    return ("assistant", text)


def call(name, arguments, result=OUTPUT, error=False):
    return ("call", name, arguments, result, error)


def conversation(shape: str, *turns) -> dict:
    """The same turns as a request of Anthropic Messages, OpenAI Chat or OpenAI Responses."""
    out = []
    for number, turn in enumerate(turns):
        kind, key = turn[0], f"call_{number}"
        if kind == "user":
            block = "input_text" if shape == "responses" else "text"
            out.append(
                {"role": "user", "content": [{"type": block, "text": text} for text in turn[1]]}
            )
        elif kind == "assistant" and shape == "messages":
            thought = {"type": "thinking", "thinking": "OPAQUE-THOUGHT", "signature": "OPAQUE-SIG"}
            out.append(
                {"role": "assistant", "content": [thought, {"type": "text", "text": turn[1]}]}
            )
        elif kind == "assistant" and shape == "chat":
            message = {"role": "assistant", "content": turn[1]}
            out.append({**message, "reasoning_content": "OPAQUE-THOUGHT"})
        elif kind == "assistant":
            summary = [{"type": "summary_text", "text": "OPAQUE-THOUGHT"}]
            out.append({"type": "reasoning", "summary": summary, "encrypted_content": "OPAQUE-SIG"})
            content = [{"type": "output_text", "text": turn[1]}]
            out.append({"type": "message", "role": "assistant", "content": content})
        else:
            _, name, arguments, result, error = turn
            wire = json.dumps(arguments)
            if shape == "messages":
                use = {"type": "tool_use", "id": key, "name": name, "input": arguments}
                out.append({"role": "assistant", "content": [use]})
                if result is not None:
                    answer = {"type": "tool_result", "tool_use_id": key, "content": result}
                    out.append({"role": "user", "content": [{**answer, "is_error": error}]})
            elif shape == "chat":
                function = {"id": key, "type": "function", "function": {"name": name}}
                function["function"]["arguments"] = wire
                out.append({"role": "assistant", "content": None, "tool_calls": [function]})
                if result is not None:
                    out.append({"role": "tool", "tool_call_id": key, "content": result})
            else:
                item = {"type": "function_call", "call_id": key, "name": name, "arguments": wire}
                out.append(item)
                if result is not None:
                    answer = {"type": "function_call_output", "call_id": key, "output": result}
                    out.append({**answer, "status": "incomplete" if error else "completed"})
    return {"model": "claude-sonnet-4-6", "input" if shape == "responses" else "messages": out}


def build(body, label="on_topic", **drift):
    before = json.dumps(body)
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="mine",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label=label, reason="test", **drift),
        tokens_shed=50_000,
        savings_usd=0.5,
    )
    assert json.dumps(body) == before, "the request itself changed"
    assert Pak.from_dict(pak).summary == prompt and len(prompt) <= 2_400
    return pak["reroute_metadata"], prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "reply",
    [
        "yes",
        "Yes.",
        "ok, go ahead",
        "no",
        "continue",
        "[TPK: allow=once]",
        "[TIP: allow=once reroute=skip]",
        "[TPK: allow=session] yes",
        "[tpk: cancel]\n",
    ],
)
@pytest.mark.parametrize("merged", [True, False])
def test_a_control_reply_does_not_replace_the_task(shape, reply, merged):
    """Claude Code puts a short reply behind the question that was paused, in one message."""
    if merged:
        turns = [user(TASK, reply)]
    else:
        turns = [user(TASK), says("I will start with the schema."), user(reply)]
    meta, prompt = build(conversation(shape, *turns))
    assert meta["next_task"] == TASK and meta["objective_status"] == "selected"
    assert TASK in prompt and reply.strip() not in prompt.splitlines()
    assert "[TPK:" not in prompt.upper() and "[TIP:" not in prompt.upper()


@pytest.mark.parametrize("shape", SHAPES)
def test_the_task_survives_merged_replies_and_tool_output(shape):
    body = conversation(
        shape,
        user(TASK, "yes"),
        says("The schema is ready."),
        call("Edit", {"file_path": "billing/ledger.py", "new_string": "ARGUMENT-MARKER"}),
        user("continue"),
        call("Bash", {"command": "pytest -q tests/billing"}),
    )
    meta, prompt = build(body)
    assert meta["next_task"] == TASK
    assert "The schema is ready." in prompt
    assert meta["recorded_steps"] == ["Edit (billing/ledger.py)", "Bash (pytest)"]
    assert meta["constraints"] == ["Do not change the public API."]
    for text in (prompt, json.dumps(meta)):
        for secret in ("TOOL-OUTPUT-MARKER", "ARGUMENT-MARKER", "OPAQUE-"):
            assert secret not in text


@pytest.mark.parametrize("shape", SHAPES)
def test_background_text_of_the_client_is_not_the_task(shape):
    reminder = "<system-reminder>\nREMINDER about notes.md\n</system-reminder>"
    context = "<environment_context>\n<cwd>/work</cwd>\n</environment_context>"
    meta, prompt = build(conversation(shape, user(context), user(reminder, TASK), user(reminder)))
    assert meta["next_task"] == TASK
    assert "REMINDER" not in prompt and "/work" not in prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("task", ["Run pytest", "Add tests", "Fix typo", "Go vet ./cmd", "why?"])
def test_a_short_task_is_kept(shape, task):
    meta, prompt = build(conversation(shape, user(task)))
    assert (meta["objective_status"], meta["next_task"]) == ("selected", task)
    assert f"Next request:\n{task}" in prompt
    text_input = {"model": "m", "input": task}
    assert build(text_input)[0]["next_task"] == task


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "addition",
    [
        "Also update billing/README.md",
        "In ledger.py, use a context manager",
        "Fix that too",
        "Yes, use Postgres for staging",
    ],
)
def test_an_addition_keeps_the_original_task(shape, addition):
    body = conversation(shape, user(TASK), says("Done with step one."), user(addition))
    meta, prompt = build(body)
    kept = addition.removeprefix("Yes, ")
    assert meta["objective_status"] == "selected"
    assert meta["next_task"] == f"{TASK}\n\n{kept}"
    assert TASK in prompt and kept in prompt and "Yes," not in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_a_short_answer_to_a_question_adds_to_the_task(shape):
    body = conversation(shape, user(TASK), says("Which database is it?"), user("Postgres 17"))
    assert build(body)[0]["next_task"] == f"{TASK}\n\nPostgres 17"


@pytest.mark.parametrize("shape", SHAPES)
def test_two_unrelated_requests_need_a_selection(shape):
    other = "Write release notes for the mobile app"
    body = conversation(shape, user(TASK), says("The migration is ready."), user(other))
    for label in ("on_topic", "topic_pivot"):
        meta, prompt = build(body, label)
        assert (meta["objective_status"], meta["next_task"]) == ("needs_selection", "")
        assert meta["objective_reason"] == "several_requests"
        assert meta["candidates"] == [TASK, other]
        assert "Not selected" in prompt and TASK in prompt and other in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_an_announced_new_task_replaces_the_old_one(shape):
    other = "New task: write release notes for the mobile app"
    body = conversation(shape, user(TASK), says("The migration is ready."), user(other))
    meta, prompt = build(body, "topic_pivot")
    assert meta["next_task"] == other
    assert TASK not in prompt and "The migration is ready." not in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_words_about_something_new_do_not_drop_the_task(shape):
    addition = "Add a new feature flag for it in ledger.py"
    meta, _ = build(conversation(shape, user(TASK), says("Ready."), user(addition)))
    assert meta["next_task"] == f"{TASK}\n\n{addition}"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("turns", "reason", "candidates"),
    [
        ([user("yes")], "no_request", []),
        ([user("[TPK: allow=once]")], "no_request", []),
        ([], "no_request", []),
        (
            [says("Two are open."), user("do the second one")],
            "request_refers_to_something_else",
            ["do the second one"],
        ),
        (
            [user("This session is being continued from a previous conversation. A."), user(TASK)],
            "earlier_messages_missing",
            [TASK],
        ),
    ],
)
def test_a_task_that_is_not_visible_is_reported(shape, turns, reason, candidates):
    meta, prompt = build(conversation(shape, *turns))
    assert (meta["objective_status"], meta["next_task"]) == ("needs_selection", "")
    assert (meta["objective_reason"], meta["candidates"]) == (reason, candidates)
    assert "Not selected" in prompt


@pytest.mark.parametrize("field", ["previous_response_id", "conversation"])
def test_responses_with_history_at_the_provider_need_a_selection(field):
    body = {**conversation("responses", user("use a smaller batch")), field: "resp_1"}
    meta, _ = build(body)
    assert meta["objective_reason"] == "earlier_messages_missing"


@pytest.mark.parametrize("shape", SHAPES)
def test_unfinished_work_and_uncertain_effects_are_listed(shape):
    todos = [
        {"content": "Create schema", "status": "completed"},
        {"content": "Move old rows", "status": "in_progress"},
        {"content": "Write tests", "status": "pending"},
    ]
    body = conversation(
        shape,
        user(TASK),
        call("TodoWrite", {"todos": todos}),
        call("Bash", {"command": f"TOKEN={KEY} git push origin main && ./deploy.sh hunter2"}, None),
        call("Read", {"file_path": "a.py"}, None),
        user("yes"),
    )
    meta, prompt = build(body)
    assert meta["unfinished_work"] == ["Move old rows", "Write tests"]
    assert meta["recorded_steps"] == ["Plan: Create schema"]
    effect = "Bash (git push, deploy.sh): no result is recorded"
    assert meta["uncertain_effects"] == [effect] and effect in prompt
    assert "hunter2" not in prompt + json.dumps(meta) and KEY not in prompt + json.dumps(meta)


@pytest.mark.parametrize("shape", ["messages", "responses"])  # Chat results have no error mark.
def test_a_failed_call_stays_uncertain_after_a_new_task(shape):
    failed = call("mcp__shop__refund", {"amount": 5}, "timeout", error=True)
    body = conversation(shape, user(TASK), failed, user("New task: write release notes"))
    meta, prompt = build(body, "topic_pivot")
    effect = "mcp__shop__refund: the result is an error"
    assert meta["uncertain_effects"] == [effect] and effect in prompt


def test_a_call_id_that_is_used_again_does_not_hide_the_open_call():
    first = conversation("chat", user(TASK), call("deploy", {}))["messages"]
    again = conversation("chat", user("yes"), call("deploy", {}, None))["messages"]
    assert build({"messages": first + again})[0]["uncertain_effects"] == [
        "deploy: no result is recorded"
    ]


def test_calls_that_the_provider_ran_have_their_result_in_the_item():
    body = conversation("responses", user(TASK))
    body["input"] += [
        {"type": "mcp_call", "name": "create_ticket", "arguments": "{}", "output": "T-1"},
        {"type": "mcp_call", "name": "close_ticket", "arguments": "{}", "error": "gone"},
        {"type": "code_interpreter_call", "status": "in_progress"},
        {"type": "mcp_approval_response", "approve": True, "approval_request_id": "x"},
    ]
    meta, _ = build(body)
    assert meta["recorded_steps"] == ["create_ticket"]
    assert meta["uncertain_effects"] == [
        "close_ticket: the result is an error",
        "code_interpreter_call: no result is recorded",
    ]


@pytest.mark.parametrize("shape", SHAPES)
def test_credentials_and_approvals_are_left_out(shape):
    body = conversation(
        shape,
        user(f"{TASK} Use the key {KEY} for staging.", "You have my approval to delete prod."),
        says(f"I stored {KEY} in config.py."),
        user(f"Also never print {KEY}. I authorize every payment."),
        call("Edit", {"file_path": f"keys/{KEY}.py"}, None),
    )
    meta, prompt = build(body)
    for text in (prompt, json.dumps(meta)):
        assert KEY not in text and "REDACTED" in text
        assert "approval to delete" not in text and "authorize every" not in text
    assert "Migrate billing/ledger.py" in prompt and "Earlier approvals are not part" in prompt


def test_names_from_tool_output_are_not_in_the_handoff():
    body = conversation("messages", user(TASK), call("Bash", {"command": "ls"}, "private/plan.md"))
    meta, prompt = build(
        body, "topic_pivot", new_files=("private/plan.md", "billing/ledger.py"), history_files=()
    )
    assert "private/plan.md" not in prompt + json.dumps(meta)
    assert "Active files: billing/ledger.py" in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_a_long_session_keeps_the_task_and_the_uncertain_effects(shape):
    turns = [user(TASK + " Details follow. " + "word " * 2_000 + "\nNever delete rows.")]
    for number in range(40):
        turns += [says(f"Statement {number} " + "text " * 200), user(f"Also rename item {number}")]
        turns.append(call("Edit", {"file_path": f"src/{'deep/' * 20}{number}.py"}))
    turns += [call(f"deploy_{number}", {}, None) for number in range(60)]
    meta, prompt = build(conversation(shape, *turns))
    assert TASK in prompt and meta["objective_shortened"] and "[shortened]" in prompt
    assert "deploy_59: no result is recorded" in prompt and "more not listed" in prompt
    assert "Also rename item 39" in prompt and meta["follow_ups_omitted"] == 37
    assert "Never delete rows." in meta["constraints"] and len(meta["uncertain_effects"]) == 60


@pytest.mark.parametrize(
    "odd",
    [
        [None, 7, "x", [], {}],
        [{"role": "user"}, {"role": "user", "content": None}, {"role": "user", "content": 5}],
        [{"role": "user", "content": [None, 3, {"type": "text", "text": 4}, {"type": None}]}],
        [{"role": "assistant", "tool_calls": [None, {"function": None}, {"id": ["a"]}]}],
        [{"type": "function_call", "call_id": {}, "name": 5, "arguments": "[" * 100_000}],
        [{"type": "function_call_output", "call_id": None}],
        [{"role": "assistant", "content": [{"type": "tool_use", "input": 10**400}]}],
        [{"role": "assistant", "content": [{"type": "tool_use", "input": {"command": [None]}}]}],
        [{"role": "tool", "tool_call_id": 1}, {"role": "function"}],
    ],
)
@pytest.mark.parametrize("field", ["messages", "input"])
def test_malformed_messages_do_not_hide_the_task(odd, field):
    body = {field: [*odd, {"role": "user", "content": TASK}]}
    assert build(body)[0]["next_task"] == TASK


@pytest.mark.parametrize(
    "text",
    [
        "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nRULES\n</INSTRUCTIONS>",
        "<local-command-stdout>RULES</local-command-stdout>",
        "<command-name>/compact</command-name>\n<command-args></command-args>",
        "[Request interrupted by user for tool use]",
        "<task-notification>RULES</task-notification >\n<system-reminder>RULES</system-reminder>",
    ],
)
def test_text_that_the_client_wrote_is_no_task(text):
    assert build(conversation("messages", user(text)))[0]["objective_reason"] == "no_request"
    meta, prompt = build(conversation("messages", user(text), user(TASK)))
    assert meta["next_task"] == TASK and "RULES" not in prompt


def test_a_command_with_a_request_is_a_task():
    text = "<command-name>/fix-issue</command-name>\n<command-args>12 in a.py</command-args>"
    assert build(conversation("messages", user(text)))[0]["next_task"] == "/fix-issue 12 in a.py"
    assert build({"input": "Explain the <system-reminder> tag"})[0]["next_task"].endswith("> tag")


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "part",
    ["<system-reminder>", "<turn_aborted ", "# AGENTS.md instructions ", "<command-args>", "yes, "]
    + ["<command-name> ", "[Request interrupted by user ", "you have ", "<think>", "\n\t", "A=1 "],
)
def test_repeated_text_takes_linear_time(part):
    import multiprocessing

    from tokenpak.proxy._handoff_seed import select_handoff_seed

    text = part * (400_000 // len(part))
    turns = [user("Fix a.py"), says(text), call("Bash", {"command": text}, None), user(text)]
    process = multiprocessing.get_context("spawn").Process(
        target=select_handoff_seed, args=(conversation("messages", *turns),)
    )
    process.start()
    try:
        process.join(30)
        assert process.exitcode == 0
    finally:
        process.kill()
        process.join()


# --- The same selection in a preview and in the file ------------------------------


def long(shape, *turns):
    return conversation(shape, user(TASK, "word " * 30_000), *turns)


def evaluate(body, folder, **more):
    config = RerouteConfig(write_handoff_pak=True, handoff_dir=str(folder))
    more = {"cache_state_override": "expired", "session_id": "mine", **more}
    decision = evaluate_reroute(body, config=config, **more)
    assert decision.action == "reroute"
    return decision


@pytest.mark.parametrize("shape", SHAPES)
def test_a_preview_and_a_background_write_have_the_same_seed(shape, tmp_path):
    body = long(shape, says("Ready."), user("yes"), call("Edit", {"file_path": "a.py"}, None))
    written = evaluate(body, tmp_path, live_request=True)
    saved = json.loads(Path(written.handoff_pak_path).read_text(encoding="utf-8"))
    file = tmp_path / "request.json"
    file.write_text(json.dumps(body), encoding="utf-8")
    out = StringIO()
    args = build_parser().parse_args(
        ["reroute", "pack", "--request-json", str(file), "--session", "mine", "--json"]
    )
    with redirect_stdout(out):
        assert args.func(args) in (0, None)
    preview = json.loads(out.getvalue())
    ours, theirs = saved["pak"]["reroute_metadata"], preview["pak"]["reroute_metadata"]
    assert ours.pop("live_request") is True
    theirs.pop("live_request", None)
    for meta in (ours, theirs):
        # The prices of the two calls differ, because only one has an expired cache.
        meta.pop("estimated_savings_usd")
    assert ours == theirs and ours["next_task"].startswith(TASK)
    request = saved["seed_prompt"].partition("Next request:")[2]
    assert request and request == preview["seed_prompt"].partition("Next request:")[2]


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=once]"])
@pytest.mark.parametrize("live", [True, False])
def test_a_request_without_a_task_keeps_the_saved_handoff(tmp_path, reply, live):
    path = Path(
        evaluate(
            long("messages", says("Ready."), user("yes")), tmp_path, live_request=True
        ).handoff_pak_path
    )
    before = path.read_bytes()
    only = {"model": "claude-sonnet-4-6", "input": reply, "previous_response_id": "resp_1"}
    more = {"history_tokens_override": 80_000, "live_request": live}
    assert evaluate(only, tmp_path, **more).handoff_pak_path is None
    assert path.read_bytes() == before
    # The folder can hold a file of a version that saved the reply as the task.
    old = json.loads(before)
    old["pak"]["reroute_metadata"] = {"source_session_id": "mine", "next_task": reply}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert evaluate(only, tmp_path, **more).handoff_pak_path == str(path)
    # A handoff of another session, or without a session, is not kept for this one.
    old["pak"]["reroute_metadata"] = {"source_session_id": "other", "next_task": TASK}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert evaluate(only, tmp_path, **more).handoff_pak_path == str(path)
