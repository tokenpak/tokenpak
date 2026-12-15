# SPDX-License-Identifier: Apache-2.0
"""Regression checks for coding context in agent frameworks, using no provider."""

import copy
import json
from types import SimpleNamespace

import pytest

from tokenpak.sdk.autogen import AgentContextConfig, TokenPakAssistant, TokenPakConversationHook
from tokenpak.sdk.autogen.assistant import TokenPakAssistant as WrappedAssistant
from tokenpak.sdk.autogen.groupchat import TokenPakGroupChat
from tokenpak.sdk.autogen.message import TokenPakMessage, compress_messages
from tokenpak.sdk.crewai import TokenPakContext, TokenPakCrew, TokenPakHandoff

CODE = "```python\ndef f():\n    return 42\n```"


def test_crew_never_repeats_work_after_an_internal_error():
    calls = []

    def task(inputs=None):
        calls.append(inputs)
        raise TypeError("task bug")

    with pytest.raises(TypeError, match="task bug"):
        TokenPakCrew(SimpleNamespace(kickoff=task)).kickoff({"file": "x.py"})
    assert calls == [{"file": "x.py"}]


def test_empty_inputs_reach_the_crew():
    crew = SimpleNamespace(kickoff=lambda inputs: inputs)
    assert TokenPakCrew(crew).kickoff({}) == {}


def test_global_context_includes_separators_and_re_registration_preserves_state():
    ctx = TokenPakContext(total_budget=9, avg_tokens_per_char=1)
    ctx.register_agent("a", 8)
    ctx.register_agent("b", 9)
    assert ctx.add_context("a", "abc")
    ctx.register_agent("a", 8)
    assert ctx.get_context("a") == "abc"
    assert not ctx.add_context("a", "defg")
    assert ctx.add_context("a", "def")
    assert ctx.get_usage("a") == {"budget": 8, "used": 8, "remaining": 0}
    assert not ctx.add_context("b", "xy")
    assert ctx.add_context("b", "x")
    assert ctx.get_usage("b")["remaining"] == 0
    assert not ctx.add_context("new", "z")


def test_handoff_reserves_structured_context_and_counts_truncation_mark():
    h = TokenPakHandoff(budget=24, avg_tokens_per_char=1)
    state = {"report": "r" * 80, "meta": {"id": 1}, "extra": "too much"}
    result = h.compress(state)
    assert result["meta"] == {"id": 1}
    assert (
        sum(
            len(v if isinstance(v, str) else json.dumps(v, separators=(",", ":")))
            for v in result.values()
        )
        <= 24
    )
    assert h.package("ok", {"file": "a"})["metadata"] == {"file": "a"}
    with pytest.raises(ValueError, match="budget"):
        h.compress({"bad": [1] * 30})


@pytest.mark.parametrize("rate", [0, -1, True, float("inf"), float("nan")])
def test_out_of_range_character_cost(rate):
    for cls in (TokenPakContext, TokenPakHandoff):
        with pytest.raises(ValueError, match="avg_tokens_per_char"):
            cls(avg_tokens_per_char=rate)
    with pytest.raises(ValueError, match="avg_tokens_per_char"):
        compress_messages([], avg_tokens_per_char=rate)
    with pytest.raises(ValueError, match="avg_tokens_per_char"):
        TokenPakMessage("user", "code", avg_tokens_per_char=rate)


def test_latest_user_and_system_survive_history_pressure():
    messages = [
        {"role": "system", "content": "policy"},
        {"role": "developer", "content": "test"},
        {"role": "user", "content": "trace" * 100},
        {"role": "user", "content": "fix it"},
    ]
    saved = copy.deepcopy(messages)
    expected = [messages[0], messages[1], messages[3]]
    assert compress_messages(messages, budget=16, avg_tokens_per_char=1) == expected
    assert compress_messages(messages, budget=5) == expected
    with pytest.raises(ValueError, match="budget"):
        compress_messages(messages, budget=1)
    assert messages == saved
    assert TokenPakMessage("user", "code", budget=0).token_count == 0


def test_tool_call_and_result_are_kept_together():
    history = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call1"}]},
        {"role": "tool", "tool_call_id": "call1", "content": "success"},
        {"role": "user", "content": "next"},
    ]
    assert compress_messages(history, budget=3) == history[-1:]
    assert compress_messages(history, budget=100) == history


def test_reply_only_receives_selected_messages():
    calls = []
    agent = SimpleNamespace(generate_reply=lambda **kw: calls.append(kw) or "ok")
    messages = [
        {"role": "system", "content": "test"},
        {"role": "user", "content": "x" * 90},
        {"role": "user", "content": "now"},
    ]
    wrapper = WrappedAssistant(agent, budget=2)
    assert wrapper.generate_reply(messages=messages, sender="dev") == "ok"
    assert calls == [{"messages": [messages[0], messages[2]], "sender": "dev"}]
    chat = TokenPakGroupChat(SimpleNamespace(messages=messages), object(), budget=2)
    assert chat.get_compressed_history() == calls[0]["messages"]


class Agent:
    name = "coder"

    def __init__(self):
        self.context = {
            "system_prompt": "Retain tests",
            "messages": [
                {"role": "system", "content": "follow project rules"},
                {"role": "user", "content": "old trace\n" * 400},
                {"role": "user", "content": CODE},
            ],
            "tools": [
                {
                    "name": "read",
                    "parameters": {"properties": {"path": {"description": "local  file\nname"}}},
                }
            ],
        }

    def get_context(self):
        return self.context


def test_hook_is_reversible_and_respects_budget_without_mutating_tools():
    agent, second = Agent(), Agent()
    original = copy.deepcopy(agent.context)
    hook = TokenPakConversationHook()
    config = AgentContextConfig(max_tokens=110, preserve_recent_messages=1)
    for a in (agent, second, agent):
        hook.compress_agent(a, config)
    assert len(hook.agents_patched) == 2
    for a in (agent, second):
        result = a.get_context()
        assert result["messages"] == [original["messages"][0], original["messages"][-1]]
        assert (
            result["tools"][0]["parameters"]["properties"]["path"]["description"]
            == "local file name"
        )
        assert hook.get_report(a.name).compressed_tokens <= 110
        assert a.context == original
        hook.restore_agent(a)
        assert "get_context" not in vars(a)
        assert a.get_context.__func__ is Agent.get_context
        assert a.get_context() is a.context
    assert not hook.agents_patched


@pytest.mark.asyncio
async def test_async_agent_and_code_normalization():
    class AsyncAgent(Agent):
        async def get_context(self):
            return {"system_prompt": CODE, "messages": [{"role": "user", "content": CODE}]}

    hook = TokenPakConversationHook()
    agent = AsyncAgent()
    hook.compress_agent(agent, AgentContextConfig(preserve_recent_messages=0))
    result = await agent.get_context()
    assert result["system_prompt"] == CODE == result["messages"][0]["content"]


def test_incompatible_or_oversized_context_is_explicit():
    hook = TokenPakConversationHook()
    with pytest.raises(TypeError, match="get_context"):
        hook.compress_agent(SimpleNamespace(name="missing"))
    agent = Agent()
    hook.compress_agent(agent, AgentContextConfig(max_tokens=1))
    with pytest.raises(ValueError, match="max_tokens"):
        agent.get_context()


def test_assistant_never_returns_overbudget_history_as_a_fallback():
    assistant = TokenPakAssistant("reviewer", budget=1)
    assistant.receive_message("mandatory context is too long")
    with pytest.raises(ValueError, match="budget"):
        assistant.get_messages(compress=True)


def test_hook_counts_only_changed_or_removed_sections():
    code = "if ok:\n  run()\n  run()"
    agent = Agent()
    agent.context = {
        "messages": [{"role": "user", "content": code}, {"role": "user", "content": "try   it"}],
        "tools": [{"description": "unchanged"}],
    }
    hook = TokenPakConversationHook()
    hook.compress_agent(agent, AgentContextConfig(preserve_recent_messages=0))
    result = agent.get_context()
    assert result["messages"][0]["content"] == code
    assert result["messages"][1]["content"] == "try it"
    assert hook.get_report(agent.name).tools_compressed == 0
    assert hook.get_report(agent.name).messages_compressed == 1


@pytest.mark.asyncio
async def test_model_context_preserves_whole_tool_exchanges_and_restores_the_provider():
    class Message:
        def __init__(self, kind, content):
            self.type = kind
            self.content = content

        def model_dump_json(self):
            return json.dumps(vars(self), separators=(",", ":"))

    messages = [
        Message("SystemMessage", "Keep the failing test."),
        Message("UserMessage", "Old " * 500),
        Message("AssistantMessage", [{"id": "a", "name": "test"}]),
        Message("FunctionExecutionResultMessage", [{"call_id": "a", "content": "failed"}]),
        Message("UserMessage", "Fix the assertion."),
    ]

    class ModelContext:
        async def get_messages(self):
            return messages

    ctx = ModelContext()
    agent = SimpleNamespace(model_context=ctx, name="editor")
    config = AgentContextConfig(max_tokens=100, preserve_recent_messages=2)
    hook = TokenPakConversationHook()
    hook.compress_agent(agent, config)
    hook.compress_agent(agent, config)
    with pytest.raises(ValueError, match="already attached"):
        hook.compress_agent(SimpleNamespace(model_context=ctx), config)
    result = await ctx.get_messages()
    assert result == [messages[0], *messages[2:]]
    size = len("[" + ",".join(x.model_dump_json() for x in result) + "]")
    report = hook.get_report("editor")
    assert report.compressed_tokens == (size + 3) // 4
    assert report.messages_compressed == 1
    config.max_tokens = 12
    with pytest.raises(ValueError, match="max_tokens"):
        await ctx.get_messages()
    assert hook.get_report("editor") is None
    hook.restore_agent(agent)
    assert "get_messages" not in vars(ctx)
    assert await ctx.get_messages() is messages


def test_dictionary_model_context_keeps_current_turn_and_honors_no_compression():
    history = [{"role": "user", "content": "old" * 500}, {"role": "user", "content": "test"}]
    ctx = SimpleNamespace(get_messages=lambda: history)
    agent = SimpleNamespace(model_context=ctx)
    config = AgentContextConfig(max_tokens=30, preserve_recent_messages=0)
    hook = TokenPakConversationHook()
    hook.compress_agent(agent, config)
    assert ctx.get_messages() == history[-1:]
    config.compress_history = False
    with pytest.raises(ValueError):
        ctx.get_messages()

    def other():
        return []

    ctx.get_messages = other
    hook.restore_agent(agent)
    assert ctx.get_messages is other


@pytest.mark.parametrize("value", [None, ["invalid record"]])
def test_invalid_native_context_is_explicit(value):
    ctx = SimpleNamespace(get_messages=lambda: value)
    hook = TokenPakConversationHook()
    hook.compress_agent(SimpleNamespace(model_context=ctx))
    with pytest.raises(TypeError):
        ctx.get_messages()


def test_bundled_crew_distinguishes_native_inputs_controls_and_named_arguments():
    calls = []

    def native(inputs=None, input_files=None):
        calls.append((inputs, input_files))
        return inputs

    crew = TokenPakCrew(SimpleNamespace(kickoff=native))
    assert crew.kickoff(file="cart.py", input_files={}) == {"file": "cart.py"}
    assert crew.kickoff(inputs={}, input_files={"diff": "body"}) == {}
    assert crew.kickoff() is None
    assert calls == [({"file": "cart.py"}, {}), ({}, {"diff": "body"}), (None, None)]
    custom = TokenPakCrew(SimpleNamespace(kickoff=lambda **variables: variables))
    assert custom.kickoff(file="cart.py") == {"file": "cart.py"}
