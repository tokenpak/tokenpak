"""Verify the context a coding agent sends through LiteLLM before any model call."""

import asyncio
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tokenpak import count_tokens
from tokenpak.sdk.integrations.litellm import ProxyHandler, TokenPakMiddleware, compile_pack

RULE = "Retain the public signature."
REQUEST = "Fix the failing test."
HISTORY = [{"role": "system", "content": RULE}, {"role": "user", "content": REQUEST}]


def _pack():
    return {
        "blocks": [
            {"ref": "log", "type": "log", "content": "trace " * 1500},
            {"ref": "rules", "type": "instructions", "content": "Run tests."},
            {
                "ref": "api",
                "type": "code",
                "priority": "critical",
                "content": "    def add(x, y): pass",
            },
        ]
    }


@pytest.mark.parametrize("hook", [True, False])
def test_strict_context_protects_existing_rules_and_counts_wire_overhead(hook):
    mw = TokenPakMiddleware(budget=250, strict=True)
    data = {"messages": deepcopy(HISTORY), "tokenpak": _pack(), "max_tokens": 10}
    original = deepcopy(data)
    if hook:
        result = mw.pre_call_hook(None, None, data, "completion")
        assert result["_tokenpak_meta"]["budget"] == 250
    else:
        result = mw.wrap_kwargs(**data)
    assert data == original
    system, user = result["messages"]
    assert user == HISTORY[1]
    assert system["content"].startswith(RULE)
    assert "Run tests." in system["content"]
    assert "    def add(x, y): pass" in system["content"]
    assert "trace " not in system["content"]
    assert sum(count_tokens(m["content"]) for m in result["messages"]) <= 250
    assert result["max_tokens"] == 10
    assert "tokenpak" not in result


def test_strict_no_compaction_and_impossible_budget_fail_explicitly():
    with pytest.raises(ValueError, match="budget"):
        compile_pack(_pack(), budget=4, existing_messages=HISTORY, strict=True)
    mw = TokenPakMiddleware(budget=250, strict=True, compaction="none")
    with pytest.raises(ValueError, match="budget"):
        mw.wrap_kwargs(tokenpak=_pack())
    with pytest.raises(ValueError, match="budget"):
        mw.wrap_kwargs(tokenpak=_pack(), tokenpak_budget=0)
    result = mw.wrap_kwargs(tokenpak=_pack(), tokenpak_budget=250, tokenpak_compaction="balanced")
    assert "trace " not in result["messages"][0]["content"]


def test_strict_object_pack_and_repeated_calls_read_once_per_invocation():
    reads = []

    def list_blocks():
        reads.append(True)
        return iter([SimpleNamespace(path="src/a.py", content="    return 3")])

    mw = TokenPakMiddleware(strict=True)
    data = {"tokenpak": SimpleNamespace(list_blocks=list_blocks)}
    first = mw.pre_call_hook(None, None, data, "completion")
    assert len(reads) == 1
    assert "    return 3" in first["messages"][0]["content"]
    assert mw.wrap_kwargs(**data)["messages"] == first["messages"]
    assert len(reads) == 2


def test_legacy_balanced_mode_stops_when_budget_is_exhausted():
    blocks = [{"ref": str(i), "content": "ok", "tokens": 1} for i in range(500)]
    wire = compile_pack({"blocks": blocks}, budget=2)[0]["content"]
    assert "BLOCKS: 2\n" in wire


def test_middleware_uses_configured_compaction_when_no_override():
    mw = TokenPakMiddleware(compaction="none")
    result = mw.pre_call_hook(None, None, {"tokenpak": _pack()}, "completion")
    assert result["_tokenpak_meta"]["compaction"] == "none"


@pytest.mark.parametrize("dictionary", [False, True])
def test_user_history_does_not_create_fake_savings(dictionary):
    mw = TokenPakMiddleware()
    data = {
        "tokenpak": {"blocks": [{"ref": "a", "content": "return x"}]},
        "messages": [{"role": "user", "content": "intent " * 1000}],
    }
    prepared = mw.pre_call_hook(None, None, data, "completion")
    response = (
        {"usage": {"prompt_tokens": 2000}}
        if dictionary
        else SimpleNamespace(usage=SimpleNamespace(prompt_tokens=2000))
    )
    result = mw.post_call_success_hook(prepared, None, response)
    stats = result["tokenpak_stats"] if dictionary else result.tokenpak_stats
    assert stats["prompt_tokens"] == 2000
    assert stats["savings_pct"] == 0
    assert stats["source_tokens"] < stats["system_tokens"]
    assert "_tokenpak_meta" not in prepared


def test_unavailable_baseline_is_not_a_savings_claim():
    mw = TokenPakMiddleware()
    legacy = {
        "_tokenpak_meta": {
            "system_tokens": 10,
            "budget": 400,
            "compaction": "none",
            "compile_ms": 1,
        }
    }
    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1000))
    assert mw.post_call_success_hook(legacy, None, response).tokenpak_stats["savings_pct"] is None


@pytest.mark.parametrize(
    "bad", [None, False, 1.1, float("nan"), float("inf"), 10**400, [], {}, "unknown"]
)
def test_missing_or_invalid_declared_priority_in_strict_mode(bad):
    pack = _pack()
    pack["blocks"][2]["priority"] = bad
    with pytest.raises(ValueError, match="priority"):
        compile_pack(pack, budget=250, strict=True)


@pytest.mark.parametrize("bad", [None, [], {}, True, "\ud800"])
def test_non_text_existing_turns_cannot_be_silently_omitted(bad):
    with pytest.raises(ValueError, match="content"):
        compile_pack(_pack(), strict=True, existing_messages=[{"role": "system", "content": bad}])


@pytest.mark.parametrize(
    "body,path",
    [
        ({"model": "\ud800"}, "model"),
        ({"messages": [{"role": "\ud800"}]}, "messages[0].role"),
        ({"messages": [{"content": "\ud800"}]}, "messages[0].content"),
        (
            {"messages": [{"content": [{"type": "text", "text": "\ud800"}]}]},
            "messages[0].content[0].text",
        ),
    ],
)
def test_proxy_rejects_broken_utf8_before_dispatch(monkeypatch, body, path):
    async def unexpected(**kwargs):
        pytest.fail("malformed request reached LiteLLM")

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=unexpected))
    result = asyncio.run(ProxyHandler().handle({"tokenpak": _pack(), **body}))
    assert result["error"]["status"] == 400
    assert path in result["error"]["message"]


@pytest.mark.parametrize("dictionary", [False, True])
def test_proxy_enforces_strict_budget_and_reports_rendered_text(monkeypatch, dictionary):
    calls = []

    async def respond(**kwargs):
        calls.append(kwargs)
        if dictionary:
            return {"usage": {"prompt_tokens": 238}}
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=238))

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=respond))
    request = {"tokenpak": _pack(), "messages": HISTORY}
    fail = asyncio.run(ProxyHandler(strict=True, budget=5).handle(request))
    assert not calls and fail["error"]["status"] == 400
    assert "budget" in fail["error"]["message"]

    result = asyncio.run(ProxyHandler(strict=True, budget=250).handle(request))
    assert len(calls) == 1 and "strict" not in calls[0]
    system, user = calls[0]["messages"]
    assert RULE in system["content"] and "    def add" in system["content"]
    assert user == HISTORY[1]
    stats = result["tokenpak_stats"] if dictionary else result.tokenpak_stats
    assert stats["prompt_tokens"] == 238
    assert stats["system_tokens"] == count_tokens(system["content"])
    assert stats["system_tokens"] + count_tokens(REQUEST) <= 250
