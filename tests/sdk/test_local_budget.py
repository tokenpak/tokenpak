"""Local workflows should preserve instructions, evidence order and the user's turn."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.sdk.local import (
    Block,
    TokenPak,
    TokenPakLMStudio,
    TokenPakOllama,
    TokenPakOpenAICompat,
)
from tokenpak.sdk.local.auto_budget import auto_budget


def sample_pack(budget=None):
    pack = TokenPak(budget, "Keep API")
    for text, quality in [("noise" * 60, 0.2), ("first", 0.8), ("last", 1.0)]:
        pack.add(Block(content=text, quality=quality))
    return pack


def test_local_compilation_selects_evidence_without_mutating_input():
    pack = sample_pack(15)
    original = pack.total_tokens
    compiled = pack.compile()
    assert compiled is not pack
    assert compiled.total_tokens < original == pack.total_tokens
    assert compiled.to_messages() == pack.to_messages()
    content = compiled.to_messages()[0]["content"]
    assert content == "Keep API\n\n[EVIDENCE]\nfirst\n\n[EVIDENCE]\nlast"
    assert len(content) <= 15 * 4
    pack.budget = 200
    assert pack.compile() is pack
    assert "noise" in pack.to_messages()[0]["content"]


def test_quality_decides_what_fits_and_instructions_are_never_cut():
    pack = sample_pack(8)
    content = pack.to_messages()[0]["content"]
    assert "last" in content and "first" not in content
    assert content.startswith("Keep API")
    pack.budget = 1
    with pytest.raises(ValueError, match="instructions"):
        pack.to_messages()


def test_respects_an_explicit_token_count_and_protects_instruction_blocks():
    pack = TokenPak(10)
    pack.add(Block(content="expensive", tokens=100))
    pack.add(Block(type="instructions", content="never cut", quality=0))
    assert "expensive" not in pack.to_messages()[0]["content"]
    assert "never cut" in pack.to_messages()[0]["content"]
    pack.add(Block(type="system", content="x" * 100))
    with pytest.raises(ValueError, match="instructions"):
        pack.compile()


@pytest.mark.parametrize(
    "invalid",
    [
        True,
        False,
        -1,
        0.5,
        10**400,
        "5",
        [],
        {},
        object(),
        float("inf"),
        float("-inf"),
        float("nan"),
    ],
)
@pytest.mark.parametrize("field", ["budget", "context_length", "minimum"])
def test_invalid_budget_fields(invalid, field):
    with pytest.raises(ValueError, match=field):
        if field == "budget":
            sample_pack(invalid).compile()
        else:
            auto_budget("m", **{field: invalid})


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        -1,
        1.5,
        10**400,
        [],
        {},
        object(),
        "0.5",
        float("inf"),
        float("-inf"),
        float("nan"),
    ],
)
def test_bad_output_fraction(value):
    with pytest.raises(ValueError, match="output_fraction"):
        auto_budget("m", output_fraction=value)


def test_minimum_cannot_overcommit_a_small_context_window():
    assert auto_budget("tiny", context_length=64) == 48
    assert auto_budget("m", output_fraction=1) == 0
    with pytest.raises(ValueError, match="context_length"):
        auto_budget("m", context_length=0)


@pytest.mark.parametrize("cls", [TokenPakOpenAICompat, TokenPakLMStudio])
def test_compatible_servers_reserve_room_for_messages_and_resize_reused_pack(cls):
    client = cls.__new__(cls)
    client._context_length_override = 256
    client._output_fraction = 0.25
    client._client = Mock()
    pack = sample_pack()
    client.complete("m", tokenpak=pack, user_message="Review")
    assert (
        "noise" in client._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    )
    client._context_length_override = 128
    history = [{"role": "user", "content": "x" * 120}]
    client.complete("m", tokenpak=pack, messages=history, user_message="Review")
    sent = client._client.chat.completions.create.call_args.kwargs["messages"]
    assert "noise" not in sent[0]["content"]
    assert "last" in sent[0]["content"]
    assert sent[1:] == history + [{"role": "user", "content": "Review"}]
    assert pack.budget == 96
    pack.budget = 8
    client.complete("m", tokenpak=pack, user_message="review")
    assert pack.budget == 8
    assert (
        "first"
        not in client._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    )


@pytest.mark.parametrize(
    "info,source",
    [
        ({"parameters": "num_ctx 128"}, "ollama"),
        ({"parameters": {"num_ctx": 128}}, "ollama"),
        (SimpleNamespace(context_length=128), "ollama"),
        ({"context_length": []}, "registry"),
        ({"context_length": -5}, "registry"),
        ({}, "registry"),
    ],
)
def test_ollama_reserves_prompt_space_and_reports_budget_source(info, source):
    client = TokenPakOllama.__new__(TokenPakOllama)
    client._auto_detect = True
    client._output_fraction = 0.25
    client._context_cache = {}
    client._detected = set()
    client._client = Mock()
    client._client.show.return_value = info
    budget = client.budget_info("m")
    assert budget["source"] == source
    assert budget["context_length"] == (128 if source == "ollama" else 4096)
    pack = sample_pack()
    prompt = "x" * 100
    client.generate("m", tokenpak=pack, prompt=prompt)
    rendered = client._client.generate.call_args.kwargs["prompt"]
    assert rendered.endswith(prompt)
    assert ("noise" in rendered) == (source == "registry")
    client.chat("m", tokenpak=pack, messages=[{"role": "user", "content": prompt}])
    messages = client._client.chat.call_args.kwargs["messages"]
    assert messages[-1]["content"] == prompt
    assert ("noise" in messages[0]["content"]) == (source == "registry")
    client._client.show.assert_called_once()


def test_request_too_large_for_model_stops_before_provider():
    client = TokenPakOpenAICompat.__new__(TokenPakOpenAICompat)
    client._client = Mock()
    client._context_length_override = 64
    client._output_fraction = 0.25
    with pytest.raises(ValueError, match="messages"):
        client.complete("m", tokenpak=sample_pack(), user_message="x" * 256)
    client._client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
def test_compat_reserves_requested_reply_and_tool_schema(field):
    client = TokenPakOpenAICompat.__new__(TokenPakOpenAICompat)
    client._context_length_override = 256
    client._output_fraction = 0.25
    client._client = Mock()
    pack = sample_pack()
    client.complete("m", tokenpak=pack, user_message="Review", **{field: 192})
    request = client._client.chat.completions.create.call_args.kwargs
    assert request[field] == 192 and pack.budget == 64
    assert "noise" not in request["messages"][0]["content"]
    assert request["messages"][-1]["content"] == "Review"
    tools = [{"type": "function", "function": {"name": "read", "description": "a" * 380}}]
    client.complete("m", tokenpak=pack, tools=tools, user_message="Review")
    request = client._client.chat.completions.create.call_args.kwargs
    assert request["tools"] == tools
    assert "noise" not in request["messages"][0]["content"]
    client.complete("m", tokenpak=pack, user_message="Review")
    assert (
        "noise" in client._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    )


@pytest.mark.parametrize(
    "options", [{"num_ctx": 256, "num_predict": 192}, SimpleNamespace(num_ctx=256, num_predict=192)]
)
def test_ollama_request_override_only_applies_to_that_turn(options):
    client = TokenPakOllama.__new__(TokenPakOllama)
    client._auto_detect = True
    client._output_fraction = 0.25
    client._context_cache = {}
    client._detected = set()
    client._client = Mock()
    client._client.show.return_value = {"context_length": 4096}
    pack = sample_pack()
    client.chat("m", tokenpak=pack, messages=[{"role": "user", "content": "Read"}], options=options)
    sent = client._client.chat.call_args.kwargs
    assert sent["options"] is options and "noise" not in sent["messages"][0]["content"]
    assert pack.budget == 64
    client.generate("m", tokenpak=pack, prompt="Read", options=options)
    assert "noise" not in client._client.generate.call_args.kwargs["prompt"]
    client._client.show.assert_not_called()
    client.generate("m", tokenpak=pack, prompt="Read")
    assert "noise" in client._client.generate.call_args.kwargs["prompt"]
    client._client.show.assert_called_once()


def test_unusable_reply_limit_does_not_overwrite_pack_or_call_server():
    client = TokenPakOpenAICompat.__new__(TokenPakOpenAICompat)
    client._context_length_override = 256
    client._output_fraction = 0.25
    client._client = Mock()
    pack = sample_pack()
    for limit in [True, 1.5, -1, 257]:
        with pytest.raises(ValueError, match="max_tokens"):
            client.complete("m", tokenpak=pack, user_message="review", max_tokens=limit)
    assert pack.budget is None
    client._client.chat.completions.create.assert_not_called()


def test_block_exports_are_detached():
    source = Block(content="hi", provenance={"refs": ["a"]}, metadata={"tags": ["first"]})
    exported = source.to_dict()
    exported["provenance"]["refs"].clear()
    exported["metadata"]["tags"].append("other")
    assert source.provenance["refs"] == ["a"] and source.metadata["tags"] == ["first"]
