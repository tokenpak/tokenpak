"""Consumer workflows including real dispatch through injected objects."""

import asyncio
from types import SimpleNamespace

import pytest
from tokenpak_agents.autogen import TokenPakAssistant, TokenPakGroupChat
from tokenpak_agents.crewai import TokenPakCrew, TokenPakHandoff
from tokenpak_agents.semantic_kernel import TokenPakMemory


def test_agent_delegates_once_and_keeps_the_actual_prompt():
    calls = []

    def reply(*, messages):
        calls.append(messages)
        return "ran unit tests"

    assistant = TokenPakAssistant("alice", budget=6, agent=SimpleNamespace(generate_reply=reply))
    assistant.receive_message("old " * 100)
    assert assistant.generate_reply("verify queue") == "ran unit tests"
    assert calls == [[{"role": "user", "content": "verify queue"}]]
    assert len(assistant.get_messages(compress=False)) == 1


def test_preview_is_explicit_without_an_executor():
    with pytest.warns(RuntimeWarning, match="simulation"):
        TokenPakAssistant("preview").generate_reply()
    with pytest.warns(RuntimeWarning, match="simulation"):
        report = TokenPakCrew([], []).kickoff()
    assert report["simulated"] is True


def test_injected_crew_receives_inputs_sync_and_async():
    async def run(inputs):
        return inputs["file"]

    injected = SimpleNamespace(kickoff=lambda inputs: inputs["file"], kickoff_async=run)
    crew = TokenPakCrew([], [], crew=injected)
    assert crew.kickoff(file="queue.py") == "queue.py"
    assert asyncio.run(crew.akickoff(file="queue.py")) == "queue.py"


def test_group_chat_and_assistant_retain_the_latest_long_turn_within_budget():
    latest = "parse the queue " * 100
    group = TokenPakGroupChat([], budget=6)
    group.add_message({"role": "user", "content": latest})
    agent = TokenPakAssistant("editor", budget=6)
    agent.receive_message(latest, sender_name="user")
    assert group._compress_history() == agent.get_messages()
    assert 0 < len(group._compress_history()[0]["content"]) <= 24


def test_crew_handoff_obeys_limits_and_zero_recent():
    h = TokenPakHandoff(budget=8, keep_recent=1)
    state = {"trace": "noise" * 60, "task": "repair queue"}
    assert "task: repair queue" in h._compress_state(state)
    assert len(h._compress_state(state)) <= 32
    assert TokenPakHandoff(keep_recent=0).prepare_handoff_dict(state) == {}


@pytest.mark.asyncio
async def test_collection_matches_coding_identifiers_and_isolates_metadata():
    memory = TokenPakMemory()
    meta = {"tags": ["code"]}
    await memory.save_information("code", "def load_queue(items):", "file", meta)
    meta["tags"].clear()
    result = await memory.get_information("code", "load_queue", min_relevance_score=1)
    assert result[0]["metadata"] == {"tags": ["code"]}
    result[0]["metadata"]["tags"].clear()
    assert (await memory.get_information("code", "load_queue"))[0]["metadata"]["tags"] == ["code"]


@pytest.mark.asyncio
async def test_exact_memory_fit_and_fifo_update_order():
    memory = TokenPakMemory(budget=2, max_entries=2)
    await memory.save_information("x", "ok", "1")
    assert memory.to_prompt() == "[x/1] ok"
    await memory.save_information("x", "a", "2")
    await memory.save_information("x", "b", "1")
    await memory.save_information("y", "c", "3")
    assert [r["id"] for r in await memory.get_information("x", "")] == ["1"]
    with pytest.raises(ValueError, match="max_entries"):
        TokenPakMemory(max_entries=-1)


async def test_whole_records_skip_large_entries_and_keep_smaller_code():
    with pytest.raises(ValueError, match="compaction_mode"):
        TokenPakMemory(compaction_mode="not-a-mode")
    memory = TokenPakMemory(budget=3, compaction_mode="whole")
    await memory.save_information("x", "too long" * 4, "1")
    await memory.save_information("x", "a = 1", "2")
    assert memory.to_prompt() == "[x/2] a = 1"
    with pytest.raises(ValueError, match="limit"):
        await memory.get_information("x", "a", limit=1.5)
    with pytest.raises(ValueError, match="min_relevance_score"):
        await memory.get_information("x", "a", min_relevance_score=float("nan"))


def test_context_replacement_respects_global_budget():
    from tokenpak_agents.crewai import TokenPakContext

    ctx = TokenPakContext(total_budget=10, per_agent_budget=12)
    assert ctx.allocate_budget("a") == 10
    ctx.record_usage("a", 7)
    assert ctx.allocate_budget("b") == 3
    ctx.record_usage("b", 3)
    assert ctx.allocate_budget("a") == 7
    assert ctx.allocate_budget("c") == 0
    ctx.reset_usage()
    assert ctx.allocate_budget("c") == 10
    assert TokenPakContext(per_agent_budget=0).allocate_budget("a") == 0


def test_exact_content_ceiling_is_available_to_legacy_callers():
    from tokenpak_agents.autogen import TokenPakMessage

    msg = {"role": "user", "content": "hello"}
    assert TokenPakMessage.compress_message(msg, 1, strict=True)["content"] == "h..."
    assert TokenPakMessage.compress_content("hello", 0, strict=True) == ""
    assert msg["content"] == "hello"


def test_native_explicit_inputs_never_double_nest():
    crew = TokenPakCrew([], [], crew=SimpleNamespace(kickoff=lambda inputs: inputs))
    assert crew.kickoff(inputs={"file": "cart.py"}) == {"file": "cart.py"}
    assert asyncio.run(crew.akickoff(file="cart.py")) == {"file": "cart.py"}
    with pytest.raises(ValueError, match="budget"):
        TokenPakCrew([], [], budget=-1)
    from tokenpak_agents.crewai import TokenPakContext

    with pytest.raises(ValueError, match="tokens_used"):
        TokenPakContext().record_usage("reader", 0.5)
