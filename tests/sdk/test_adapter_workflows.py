"""Realistic framework aliases, transport outcomes and provider token receipts."""

import json
from unittest.mock import Mock, patch

import pytest
import requests

from tokenpak.sdk import (
    AnthropicAdapter,
    LangChainAdapter,
    LiteLLMAdapter,
    OpenAIAdapter,
    SpendGuardBlockedError,
    TokenPakAdapterError,
    TokenPakConfigError,
)
from tokenpak.sdk.claude_cli import ClaudeCLIAdapter
from tokenpak.sdk.generic import GenericAdapter
from tokenpak.sdk.langchain.adapter import LangChainAdapter as NestedAdapter

BASE = "http://proxy.example.invalid"
MESSAGES = [{"role": "user", "content": "Fix the test."}]
PROVIDERS = [OpenAIAdapter, AnthropicAdapter, ClaudeCLIAdapter, GenericAdapter]
BRIDGES = [LangChainAdapter, LiteLLMAdapter]


def _response(body, status=200, headers=None):
    response = Mock(ok=status < 400, status_code=status, headers=headers or {})
    response.json.return_value = body
    return response


def test_langchain_public_imports_are_the_same_adapter():
    assert NestedAdapter is LangChainAdapter


@pytest.mark.parametrize("bridge", BRIDGES)
def test_interleaved_requests_preserve_explicit_route_and_hide_internal_tags(bridge):
    adapter = bridge(BASE, "fixture")
    common = dict(messages=MESSAGES, max_tokens=64)
    if bridge is LangChainAdapter:
        first = dict(common, model="project-model", provider="anthropic")
        second = dict(common, model="claude-alias", provider="openai")
    else:
        first = dict(common, model="anthropic/project-model")
        second = dict(common, model="openai/claude-alias")
    a, b = adapter.prepare_request(first), adapter.prepare_request(second)
    with patch(
        "requests.post", return_value=_response({"content": [], "stop_reason": "end_turn"})
    ) as post:
        adapter.send(dict(a))
        adapter.send(b)
        adapter.send(a)
    assert [call.args[0] for call in post.call_args_list] == [
        BASE + "/v1/messages",
        BASE + "/v1/chat/completions",
        BASE + "/v1/messages",
    ]
    payloads = [json.loads(call.kwargs["data"]) for call in post.call_args_list]
    assert [body["model"] for body in payloads] == [
        "project-model",
        "claude-alias",
        "project-model",
    ]
    assert all(not any(k.startswith("_tokenpak") for k in body) for body in payloads)
    assert a.get("_tokenpak_source") == adapter.provider_name
    assert "_tokenpak_source" not in first


@pytest.mark.parametrize("adapter_cls", [*PROVIDERS, *BRIDGES])
def test_current_session_metadata_is_forwarded_and_reset(adapter_cls):
    adapter = adapter_cls(BASE, "fixture", session_id="feature", agent_id="editor")
    with patch("requests.post") as post:
        post.side_effect = [
            _response(
                {"choices": []},
                headers={"X-TokenPak-Request-ID": "a", "X-TokenPak-Reroute": "reroute"},
            ),
            _response({"choices": []}),
        ]
        request = dict(model="gpt-4o", messages=MESSAGES, max_tokens=20)
        adapter.call(request)
        headers = post.call_args.kwargs["headers"]
        assert headers["X-TokenPak-Session"] == "feature"
        assert headers["X-TokenPak-Agent"] == "editor"
        assert adapter.last_request_id == "a"
        assert adapter.last_reroute.should_reroute
        adapter.call(request)
        assert adapter.last_request_id is None and adapter.last_reroute is None


@pytest.mark.parametrize("adapter_cls", PROVIDERS)
def test_adapter_402_typing_and_invalid_json_shape(adapter_cls):
    adapter = adapter_cls(BASE, "fixture")
    with patch(
        "requests.post",
        return_value=_response({"error": {"type": "tokenpak_spend_guard_pending"}}, 402),
    ):
        with pytest.raises(SpendGuardBlockedError):
            adapter.send({})
    with patch("requests.post", return_value=_response([])):
        with pytest.raises(TokenPakAdapterError, match="object"):
            adapter.send({})


@pytest.mark.parametrize("adapter_cls", PROVIDERS)
def test_no_billable_send_for_stream_or_bad_text(adapter_cls):
    adapter = adapter_cls(BASE, "fixture")
    with patch("requests.post") as post:
        with pytest.raises(TokenPakConfigError, match="stream"):
            adapter.send({"stream": True})
        with pytest.raises(TokenPakConfigError, match="content"):
            adapter.send({"messages": [{"role": "user", "content": "\ud800"}]})
        post.assert_not_called()


@pytest.mark.parametrize("adapter_cls", PROVIDERS)
def test_no_stale_decision_on_transport_error(adapter_cls):
    adapter = adapter_cls(BASE, "fixture")
    adapter.last_request_id = "old"
    with patch("requests.post", side_effect=requests.exceptions.ConnectionError("offline")):
        with pytest.raises(TokenPakAdapterError):
            adapter.send({})
    assert adapter.last_request_id is None


BAD = [True, -1, 1.5, float("nan"), float("inf"), 10**400, "unknown", [], {}]


@pytest.mark.parametrize("bad", [None, *BAD])
def test_invalid_usage_is_not_presented_as_a_charge(bad):
    for cls in PROVIDERS:
        adapter = cls(BASE, "fixture")
        fields = (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
        if cls is OpenAIAdapter:
            fields = ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")
            for key in ("input_tokens_details", "prompt_tokens_details"):
                with pytest.raises(TokenPakAdapterError, match="cached_tokens"):
                    adapter.extract_tokens({"usage": {key: {"cached_tokens": bad}}})
        for field in fields:
            with pytest.raises(TokenPakAdapterError, match=field):
                adapter.extract_tokens({"usage": {field: bad}})
        assert adapter.extract_tokens({"usage": None})["total"] == 0


@pytest.mark.parametrize(
    "bad", [True, 0, -1, float("inf"), float("nan"), 10**400, "unknown", [], {}]
)
def test_invalid_timeout_fails_before_transport(bad):
    with pytest.raises(TokenPakConfigError, match="timeout_s"):
        OpenAIAdapter(BASE, "fixture", timeout_s=bad)


@pytest.mark.parametrize("bad", [None, False, [], {}, "\ud800", " ", ""])
def test_invalid_model_name_is_actionable(bad):
    for cls in [OpenAIAdapter, AnthropicAdapter, *BRIDGES]:
        with pytest.raises(TokenPakConfigError, match="model"):
            cls(BASE, "fixture").prepare_request(dict(model=bad, messages=MESSAGES, max_tokens=4))


@pytest.mark.parametrize("bad", [None, 0, *BAD])
def test_explicit_output_limit_must_be_a_positive_count(bad):
    for cls in [AnthropicAdapter, OpenAIAdapter]:
        with pytest.raises(TokenPakConfigError, match="max_tokens"):
            cls(BASE, "fixture").prepare_request(
                dict(model="code", messages=MESSAGES, max_tokens=bad)
            )
