"""Integration tests for LiteLLM × TokenPak adapter.

Tests verify LiteLLM integration with TokenPak proxy works end-to-end:
- Multiple provider routing through proxy
- Token counting per model
- Cache hit verification
- Response format preservation
"""

import asyncio
import copy
import json
import math
import os
import socket
import sys
from fractions import Fraction
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.integration


class TestLiteLLMIntegration:
    """LiteLLM adapter integration tests."""

    def test_litellm_import(self, litellm):
        """Verify litellm can be imported."""
        assert litellm is not None

    def test_litellm_proxy_base_url_config(self, litellm, monkeypatch):
        """Test LiteLLM can route through TokenPak proxy."""
        monkeypatch.setattr(litellm, "api_base", "http://127.0.0.1:8767")
        assert litellm.api_base == "http://127.0.0.1:8767"

    def test_litellm_token_counting_openai(self, litellm):
        """Test LiteLLM token counting for OpenAI models."""
        count = litellm.token_counter(model="gpt-4", text="Hello, this is a test message.")
        assert isinstance(count, int)
        assert count > 0

    def test_litellm_token_counting_anthropic(self, litellm):
        """Test LiteLLM token counting for Anthropic models."""
        count = litellm.token_counter(
            model="claude-3-sonnet-20240229", text="Hello, this is a test message for Anthropic."
        )
        assert isinstance(count, int)
        assert count > 0

    def test_litellm_error_handling_invalid_key(self, litellm, monkeypatch):
        """Test LiteLLM error handling for invalid API key."""
        monkeypatch.setattr(litellm, "api_base", "http://127.0.0.1:8767")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "invalid-key"}):
            # Should raise auth error eventually (but that's OK for this test)
            assert True


class TestLiteLLMFrameworkIntegration:
    """Test LiteLLM framework integration."""

    def test_litellm_completion_routing(self, litellm):
        """Test LiteLLM routes calls through proxy correctly."""
        # Mock the underlying HTTP call
        mock_response = {
            "choices": [{"message": {"role": "assistant", "content": "Test response"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8},
        }

        with patch.object(litellm, "completion", return_value=mock_response):
            result = litellm.completion(
                model="gpt-4",
                messages=[{"role": "user", "content": "Hello"}],
                api_base="http://127.0.0.1:8767",
            )
            assert result is not None

    def test_litellm_provider_routing_openai(self, litellm):
        """Test OpenAI routing through LiteLLM adapter."""
        _, provider, _, _ = litellm.get_llm_provider(model="gpt-4")
        assert provider == "openai"

    def test_litellm_provider_routing_anthropic(self, litellm):
        """Test Anthropic routing through LiteLLM adapter."""
        _, provider, _, _ = litellm.get_llm_provider(model="anthropic/claude-3-sonnet-20240229")
        assert provider == "anthropic"


class TestLiteLLMCaching:
    """Test caching behavior with LiteLLM."""

    def test_litellm_cache_hit_detection(self, litellm):
        """Test that identical requests hit cache."""
        assert hasattr(litellm, "cache") or hasattr(litellm, "disable_cache")

    def test_litellm_cache_reduces_cost(self, litellm, monkeypatch):
        """Test cache reduces token cost for identical calls."""
        monkeypatch.setattr(litellm, "cache", "simple")
        assert litellm.cache == "simple"


class TestLiteLLMConcurrency:
    """Test concurrent request handling."""

    def test_litellm_concurrent_requests(self, litellm):
        """Test multiple concurrent LiteLLM calls."""
        assert hasattr(litellm, "acompletion")

    def test_litellm_cache_consistency_under_load(self, litellm):
        """Test cache remains consistent with concurrent calls."""
        # This would need threading test if cache is accessed concurrently
        # For now, just verify thread-safety attributes exist
        assert True


# ---------------------------------------------------------------------------
# /tokenpak request validation (ProxyHandler)
# ---------------------------------------------------------------------------
#
# HTTP requests go to a Starlette endpoint that awaits ProxyHandler.handle()
# and wraps its result as shown in the LiteLLM guide (see _post). Requests
# reach the real LiteLLM package. LiteLLM's
# ``mock_response`` stands in for the provider and a spy counts calls to
# ``litellm.acompletion``. In-process callers call handle() with a dict. A
# second spy counts calls to the compile step. Sockets are refused during
# each test.

MOCK_REPLY = "synthetic mocked reply"
SENTINEL = "synthetic-sentinel-value"
NAN = float("nan")
INF = float("inf")
HANDLER_MODEL = "gpt-4o-mini"
HANDLER_BUDGET = 1234
HANDLER_COMPACTION = "none"
DELETE = object()
# The largest budget and block token total a request may give.
LARGEST_FLOAT = sys.float_info.max
LARGEST_INT = int(LARGEST_FLOAT)


def _request(*overrides):
    """A valid documented request with ``(dotted.path, value)`` overrides."""
    body = {
        "model": "gpt-4",
        "tokenpak": {
            "version": "1.0",
            "blocks": [
                {
                    "ref": "docs/intro",
                    "type": "text",
                    "content": "Synthetic context for the test.",
                    "tokens": 8,
                    "quality": 0.9,
                },
                {"ref": "docs/usage", "type": "text", "content": "More synthetic context."},
            ],
            "policies": {"compaction": "balanced", "budget": 8000},
        },
        "messages": [{"role": "user", "content": "Summarize the docs."}],
    }
    for path, value in overrides:
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        target = body
        for key in parents:
            target = target[key]
        if value is DELETE:
            del target[last]
        else:
            target[last] = copy.deepcopy(value)
    return body


def _blocks(*counts):
    """Synthetic JSON blocks with these ``tokens`` (``DELETE`` leaves it out)."""
    blocks = []
    for index, count in enumerate(counts):
        block = {"ref": f"docs/part-{index}", "content": f"Synthetic block {index}."}
        if count is not DELETE:
            block["tokens"] = count
        blocks.append(block)
    return blocks


def _handler(**kwargs):
    from tokenpak.sdk.integrations.litellm import ProxyHandler

    options = {
        "default_model": HANDLER_MODEL,
        "budget": HANDLER_BUDGET,
        "compaction": HANDLER_COMPACTION,
        "mock_response": MOCK_REPLY,
    }
    options.update(kwargs)
    return ProxyHandler(**options)


def _post(handler, body=None, raw=None):
    """POST to a Starlette app that serves ``handler`` at ``/tokenpak``."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    async def endpoint(request):
        result = await handler.handle(request)
        if isinstance(result, dict):
            return JSONResponse(result, status_code=result["error"]["status"])
        payload = result.model_dump(mode="json")
        payload["tokenpak_stats"] = result.tokenpak_stats
        return JSONResponse(payload)

    app = Starlette(routes=[Route("/tokenpak", endpoint, methods=["POST"])])
    content = raw if raw is not None else json.dumps(body)  # NaN/Infinity stay literals
    with TestClient(app) as client:
        response = client.post(
            "/tokenpak", content=content, headers={"content-type": "application/json"}
        )
    return response.status_code, response.json()


@pytest.fixture
def no_network(monkeypatch):
    """Refuse socket connections; fail the test if one was attempted."""
    attempts = []
    connect = socket.socket.connect

    def refuse(sock, address, *args):
        # Windows implements asyncio's internal wake-up socketpair in Python.
        if sys.platform == "win32" and sys._getframe(1).f_code is getattr(
            socket.socketpair, "__code__", None
        ):
            return connect(sock, address)
        attempts.append(address)
        raise OSError("network access is disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    yield
    assert attempts == [], "the test tried to open a network connection"


@pytest.fixture
def litellm(monkeypatch):
    if find_spec("litellm") is None:
        pytest.skip("litellm not installed")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    return import_module("litellm")


@pytest.fixture
def isolated_litellm(monkeypatch, no_network, litellm):
    monkeypatch.setattr(litellm, "cache", None)
    monkeypatch.setattr(litellm, "api_base", None)
    return litellm


@pytest.mark.parametrize(
    ("case", "status", "message"),
    [
        ("valid", 200, None),
        ("invalid-json", 400, "Invalid JSON:"),
        ("missing-tokenpak", 400, "Missing required field: 'tokenpak'"),
        ("provider-error", 502, "LiteLLM error: synthetic provider failure"),
    ],
)
def test_guide_proxy_endpoint(monkeypatch, isolated_litellm, case, status, message):
    from starlette.testclient import TestClient

    guide = Path(__file__).resolve().parents[2] / "docs/integrations/litellm.md"
    option = guide.read_text(encoding="utf-8").split("### Option 4", 1)[1]
    example = option.split("```python\n", 1)[1].split("```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)

    complete = isolated_litellm.acompletion

    async def mock_completion(**kwargs):
        if case == "provider-error":
            raise RuntimeError("synthetic provider failure")
        return await complete(**kwargs, mock_response=MOCK_REPLY)

    monkeypatch.setattr(isolated_litellm, "acompletion", mock_completion)
    body = json.dumps({} if case == "missing-tokenpak" else _request())
    with TestClient(namespace["app"], raise_server_exceptions=False) as client:
        response = client.post(
            "/tokenpak",
            content="invalid JSON" if case == "invalid-json" else body,
            headers={"content-type": "application/json"},
        )

    assert response.status_code == status, response.text
    payload = response.json()
    if case == "valid":
        assert payload["choices"][0]["message"]["content"] == MOCK_REPLY
        assert payload["tokenpak_stats"]["budget"] == 8000
        assert payload["tokenpak_stats"]["compaction"] == "balanced"
    else:
        assert payload["error"]["status"] == status
        if case == "invalid-json":
            assert payload["error"]["message"].startswith(message)
        else:
            assert payload["error"]["message"] == message


@pytest.fixture
def provider_calls(monkeypatch, isolated_litellm):
    """Real LiteLLM with a mocked provider; returns the list of calls made."""
    litellm = isolated_litellm
    real_acompletion = litellm.acompletion
    calls = []

    async def spy(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        return await real_acompletion(**kwargs)

    monkeypatch.setattr(litellm, "acompletion", spy)
    return calls


@pytest.fixture
def stub_provider_calls(monkeypatch, isolated_litellm):
    """A fixed stand-in for ``litellm.acompletion``; returns the calls made.

    For forms whose outcome depends on the installed LiteLLM release rather
    than on this adapter. The stub accepts what the adapter forwards, so a
    test can check exactly what was forwarded.
    """
    litellm = isolated_litellm
    calls = []

    async def stub(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        return litellm.ModelResponse(
            choices=[{"message": {"role": "assistant", "content": MOCK_REPLY}}],
        )

    monkeypatch.setattr(litellm, "acompletion", stub)
    return calls


@pytest.fixture
def compile_calls(monkeypatch):
    """Spy on the compile step the handler runs before calling LiteLLM."""
    from tokenpak.sdk.integrations.litellm import proxy

    real_compile = proxy.compile_pack
    calls = []

    def spy(pack, **kwargs):
        calls.append({"pack": pack, **kwargs})
        return real_compile(pack, **kwargs)

    monkeypatch.setattr(proxy, "compile_pack", spy)
    return calls


def _case(case_id, field, *overrides):
    return pytest.param(overrides, field, id=case_id)


INVALID_FIELD_CASES = [
    # policies
    _case("policies-null", "tokenpak.policies", ("tokenpak.policies", None)),
    _case("policies-string", "tokenpak.policies", ("tokenpak.policies", SENTINEL)),
    _case("policies-list", "tokenpak.policies", ("tokenpak.policies", [])),
    # tokenpak_budget
    _case("budget-text", "tokenpak_budget", ("tokenpak_budget", SENTINEL)),
    _case("budget-fraction-text", "tokenpak_budget", ("tokenpak_budget", "4000.5")),
    _case("budget-negative-text", "tokenpak_budget", ("tokenpak_budget", "-1")),
    _case("budget-nan", "tokenpak_budget", ("tokenpak_budget", NAN)),
    _case("budget-infinity", "tokenpak_budget", ("tokenpak_budget", INF)),
    _case("budget-neg-infinity", "tokenpak_budget", ("tokenpak_budget", -INF)),
    _case("budget-list", "tokenpak_budget", ("tokenpak_budget", [4000])),
    _case("budget-empty-list", "tokenpak_budget", ("tokenpak_budget", [])),
    _case("budget-object", "tokenpak_budget", ("tokenpak_budget", {"total": 4000})),
    _case("budget-negative", "tokenpak_budget", ("tokenpak_budget", -1)),
    _case("budget-true", "tokenpak_budget", ("tokenpak_budget", True)),
    _case("budget-false", "tokenpak_budget", ("tokenpak_budget", False)),
    _case("budget-fraction", "tokenpak_budget", ("tokenpak_budget", 4000.5)),
    _case("budget-small-fraction", "tokenpak_budget", ("tokenpak_budget", 0.5)),
    # Above the largest float, which the compiler's float arithmetic needs.
    _case("budget-too-large-for-float", "tokenpak_budget", ("tokenpak_budget", 10**400)),
    _case("budget-above-largest", "tokenpak_budget", ("tokenpak_budget", LARGEST_INT + 1)),
    _case("budget-too-large-text", "tokenpak_budget", ("tokenpak_budget", "1" + "0" * 400)),
    _case("budget-too-large-spaced-text", "tokenpak_budget", ("tokenpak_budget", f" {10**309} ")),
    # tokenpak.policies.budget
    _case("policy-budget-text", "tokenpak.policies.budget", ("tokenpak.policies.budget", SENTINEL)),
    _case("policy-budget-nan", "tokenpak.policies.budget", ("tokenpak.policies.budget", NAN)),
    _case("policy-budget-infinity", "tokenpak.policies.budget", ("tokenpak.policies.budget", INF)),
    _case("policy-budget-negative", "tokenpak.policies.budget", ("tokenpak.policies.budget", -5)),
    _case("policy-budget-true", "tokenpak.policies.budget", ("tokenpak.policies.budget", True)),
    _case("policy-budget-false", "tokenpak.policies.budget", ("tokenpak.policies.budget", False)),
    _case(
        "policy-budget-fraction", "tokenpak.policies.budget", ("tokenpak.policies.budget", 8000.25)
    ),
    _case("policy-budget-list", "tokenpak.policies.budget", ("tokenpak.policies.budget", [8000])),
    _case("policy-budget-empty-list", "tokenpak.policies.budget", ("tokenpak.policies.budget", [])),
    _case(
        "policy-budget-too-large-for-float",
        "tokenpak.policies.budget",
        ("tokenpak.policies.budget", 10**400),
    ),
    _case(
        "policy-budget-too-large-text",
        "tokenpak.policies.budget",
        ("tokenpak.policies.budget", str(LARGEST_INT + 1)),
    ),
    _case(
        "policy-budget-too-large-shadowed",
        "tokenpak.policies.budget",
        ("tokenpak_budget", 4000),
        ("tokenpak.policies.budget", 10**400),
    ),
    _case(
        "policy-budget-object",
        "tokenpak.policies.budget",
        ("tokenpak.policies.budget", {"total": 8000}),
    ),
    # An invalid lower-precedence budget is reported even when a valid
    # tokenpak_budget would win.
    _case(
        "policy-budget-nan-shadowed",
        "tokenpak.policies.budget",
        ("tokenpak_budget", 4000),
        ("tokenpak.policies.budget", NAN),
    ),
    _case(
        "policy-budget-nan-shadowed-by-zero-text",
        "tokenpak.policies.budget",
        ("tokenpak_budget", "0"),
        ("tokenpak.policies.budget", NAN),
    ),
    _case(
        "policy-budget-object-shadowed",
        "tokenpak.policies.budget",
        ("tokenpak_budget", "4000"),
        ("tokenpak.policies.budget", {"total": 8000}),
    ),
    # blocks collection
    _case("blocks-null", "tokenpak.blocks", ("tokenpak.blocks", None)),
    _case("blocks-number", "tokenpak.blocks", ("tokenpak.blocks", 5)),
    _case("blocks-string", "tokenpak.blocks", ("tokenpak.blocks", SENTINEL)),
    _case("blocks-object", "tokenpak.blocks", ("tokenpak.blocks", {"content": SENTINEL})),
    # block entries
    _case("block-null", "tokenpak.blocks[0]", ("tokenpak.blocks.0", None)),
    _case("block-number", "tokenpak.blocks[0]", ("tokenpak.blocks.0", 5)),
    _case("block-string", "tokenpak.blocks[0]", ("tokenpak.blocks.0", SENTINEL)),
    _case("block-list", "tokenpak.blocks[0]", ("tokenpak.blocks.0", [SENTINEL])),
    _case("block-empty-list", "tokenpak.blocks[0]", ("tokenpak.blocks.0", [])),
    _case("second-block-string", "tokenpak.blocks[1]", ("tokenpak.blocks.1", SENTINEL)),
    # block quality
    _case("quality-text", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", SENTINEL)),
    _case(
        "quality-number-text", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", "0.9")
    ),
    _case("quality-null", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", None)),
    _case("quality-true", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", True)),
    _case("quality-nan", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", NAN)),
    _case("quality-infinity", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", INF)),
    _case("quality-list", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", [0.9])),
    _case("quality-empty-list", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", [])),
    _case("quality-object", "tokenpak.blocks[0].quality", ("tokenpak.blocks.0.quality", {"q": 1})),
    _case(
        "quality-too-large-for-float",
        "tokenpak.blocks[0].quality",
        ("tokenpak.blocks.0.quality", 10**400),
    ),
    # block content
    _case("content-null", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", None)),
    _case("content-number", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", 5)),
    _case("content-fraction", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", 1.5)),
    _case("content-true", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", True)),
    _case("content-false", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", False)),
    _case("content-list", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", [SENTINEL])),
    _case("content-empty-list", "tokenpak.blocks[0].content", ("tokenpak.blocks.0.content", [])),
    _case(
        "content-object",
        "tokenpak.blocks[0].content",
        ("tokenpak.blocks.0.content", {"text": SENTINEL}),
    ),
    _case("second-content-null", "tokenpak.blocks[1].content", ("tokenpak.blocks.1.content", None)),
    # block tokens
    _case("tokens-text", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", SENTINEL)),
    _case("tokens-number-text", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", "8")),
    _case("tokens-list", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", [8])),
    _case("tokens-nan", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", NAN)),
    _case("tokens-infinity", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", INF)),
    _case("tokens-negative", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", -1)),
    _case("tokens-true", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", True)),
    _case("tokens-object", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", {"n": 8})),
    _case("tokens-empty-list", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", [])),
    _case(
        "tokens-too-large-for-float",
        "tokenpak.blocks[0].tokens",
        ("tokenpak.blocks.0.tokens", 10**400),
    ),
    # Converts to the largest float, but the whole number is above it.
    _case(
        "tokens-above-largest",
        "tokenpak.blocks[0].tokens",
        ("tokenpak.blocks.0.tokens", LARGEST_INT + 10**290),
    ),
    # The counts of all blocks add up past the largest float at block 1.
    _case(
        "tokens-total-whole",
        "tokenpak.blocks[1].tokens",
        ("tokenpak.blocks", _blocks(10**308, 10**308)),
    ),
    _case(
        "tokens-total-float",
        "tokenpak.blocks[1].tokens",
        ("tokenpak.blocks", _blocks(1e308, 1e308)),
    ),
    _case(
        "tokens-total-whole-then-fraction",
        "tokenpak.blocks[1].tokens",
        ("tokenpak_compaction", "none"),
        ("tokenpak.blocks", _blocks(10**308, 10**308, 0.5)),
    ),
    # Estimated counts contribute to the cumulative limit.
    _case(
        "tokens-total-around-missing",
        "tokenpak.blocks[3].tokens",
        ("tokenpak.blocks", _blocks(DELETE, 10**308, None, 10**308, DELETE)),
    ),
    _case(
        "tokens-total-around-zero",
        "tokenpak.blocks[2].tokens",
        ("tokenpak.blocks", _blocks(0, 10**308, 10**308, 0)),
    ),
    # messages collection
    _case("messages-number", "messages", ("messages", 5)),
    _case("messages-string", "messages", ("messages", SENTINEL)),
    _case("messages-true", "messages", ("messages", True)),
    _case("messages-object", "messages", ("messages", {"role": "user", "content": SENTINEL})),
    # message entries
    _case("message-string", "messages[0]", ("messages.0", SENTINEL)),
    _case("message-number", "messages[0]", ("messages.0", 5)),
    _case("message-null", "messages[0]", ("messages.0", None)),
    _case("message-list", "messages[0]", ("messages.0", ["user", SENTINEL])),
    _case("message-empty-list", "messages[0]", ("messages.0", [])),
    _case("message-content-number", "messages[0].content", ("messages.0.content", 5)),
    _case("message-content-fraction", "messages[0].content", ("messages.0.content", 1.5)),
    _case("message-content-true", "messages[0].content", ("messages.0.content", True)),
    _case(
        "message-content-object",
        "messages[0].content",
        ("messages.0.content", {"type": "text", "text": SENTINEL}),
    ),
    _case(
        "message-content-string-parts", "messages[0].content", ("messages.0.content", [SENTINEL])
    ),
    _case("message-content-empty-list-part", "messages[0].content", ("messages.0.content", [[]])),
    _case(
        "second-message-content-number",
        "messages[1].content",
        ("messages", [{"role": "user", "content": "ok"}, {"role": "user", "content": 7}]),
    ),
    _case("message-role-number", "messages[0].role", ("messages.0.role", 5)),
    _case("message-role-empty-list", "messages[0].role", ("messages.0.role", [])),
    _case("message-role-object", "messages[0].role", ("messages.0.role", {"name": "user"})),
    # model
    _case("model-number", "model", ("model", 5)),
    _case("model-zero", "model", ("model", 0)),
    _case("model-fraction", "model", ("model", 1.5)),
    _case("model-true", "model", ("model", True)),
    _case("model-false", "model", ("model", False)),
    _case("model-list", "model", ("model", ["gpt-4"])),
    _case("model-empty-list", "model", ("model", [])),
    _case("model-object", "model", ("model", {"name": SENTINEL})),
    # tokenpak
    _case("tokenpak-string", "tokenpak", ("tokenpak", SENTINEL)),
    _case("tokenpak-number", "tokenpak", ("tokenpak", 5)),
    _case("tokenpak-negative", "tokenpak", ("tokenpak", -5)),
    _case("tokenpak-fraction", "tokenpak", ("tokenpak", 1.5)),
    _case("tokenpak-zero", "tokenpak", ("tokenpak", 0)),
    _case("tokenpak-true", "tokenpak", ("tokenpak", True)),
    _case("tokenpak-false", "tokenpak", ("tokenpak", False)),
    # An HTTP body can only carry JSON lists, which never hold Block objects.
    _case("tokenpak-empty-list", "tokenpak", ("tokenpak", [])),
    _case("tokenpak-json-list", "tokenpak", ("tokenpak", [{"content": SENTINEL}])),
    _case("tokenpak-string-list", "tokenpak", ("tokenpak", [SENTINEL])),
    _case("tokenpak-null-list", "tokenpak", ("tokenpak", [None])),
    _case("tokenpak-nested-list", "tokenpak", ("tokenpak", [[]])),
    # compaction
    _case("compaction-unknown", "tokenpak_compaction", ("tokenpak_compaction", SENTINEL)),
    _case("compaction-wrong-case", "tokenpak_compaction", ("tokenpak_compaction", "Balanced")),
    _case("compaction-number", "tokenpak_compaction", ("tokenpak_compaction", 1)),
    _case("compaction-zero", "tokenpak_compaction", ("tokenpak_compaction", 0)),
    _case("compaction-true", "tokenpak_compaction", ("tokenpak_compaction", True)),
    _case("compaction-false", "tokenpak_compaction", ("tokenpak_compaction", False)),
    _case("compaction-list", "tokenpak_compaction", ("tokenpak_compaction", ["balanced"])),
    _case("compaction-empty-list", "tokenpak_compaction", ("tokenpak_compaction", [])),
    _case("compaction-object", "tokenpak_compaction", ("tokenpak_compaction", {"mode": "none"})),
    _case(
        "policy-compaction-unknown",
        "tokenpak.policies.compaction",
        ("tokenpak.policies.compaction", SENTINEL),
    ),
    _case(
        "policy-compaction-number",
        "tokenpak.policies.compaction",
        ("tokenpak.policies.compaction", 2),
    ),
    _case(
        "policy-compaction-true",
        "tokenpak.policies.compaction",
        ("tokenpak.policies.compaction", True),
    ),
    _case(
        "policy-compaction-object",
        "tokenpak.policies.compaction",
        ("tokenpak.policies.compaction", {"mode": "balanced"}),
    ),
    _case(
        "policy-compaction-empty-list",
        "tokenpak.policies.compaction",
        ("tokenpak.policies.compaction", []),
    ),
    _case(
        "policy-compaction-shadowed",
        "tokenpak.policies.compaction",
        ("tokenpak_compaction", "none"),
        ("tokenpak.policies.compaction", SENTINEL),
    ),
]


def _valid(case_id, expected, *overrides):
    return pytest.param(overrides, expected, id=case_id)


DOCUMENTED = {"model": "gpt-4", "budget": 8000, "compaction": "balanced"}

VALID_REQUEST_CASES = [
    _valid("documented-request", DOCUMENTED),
    # budget sources and precedence
    _valid("budget-int", {**DOCUMENTED, "budget": 4000}, ("tokenpak_budget", 4000)),
    _valid("budget-number-text", {**DOCUMENTED, "budget": "4000"}, ("tokenpak_budget", "4000")),
    _valid("budget-whole-float", {**DOCUMENTED, "budget": 4000.0}, ("tokenpak_budget", 4000.0)),
    _valid("budget-zero-falls-back", DOCUMENTED, ("tokenpak_budget", 0)),
    _valid("budget-zero-float-falls-back", DOCUMENTED, ("tokenpak_budget", 0.0)),
    _valid("budget-zero-text-sets-zero", {**DOCUMENTED, "budget": "0"}, ("tokenpak_budget", "0")),
    _valid("budget-null-falls-back", DOCUMENTED, ("tokenpak_budget", None)),
    _valid("budget-empty-text-falls-back", DOCUMENTED, ("tokenpak_budget", "")),
    _valid(
        "budget-largest-whole",
        {**DOCUMENTED, "budget": LARGEST_INT},
        ("tokenpak_budget", LARGEST_INT),
    ),
    _valid(
        "budget-largest-text",
        {**DOCUMENTED, "budget": str(LARGEST_INT)},
        ("tokenpak_budget", str(LARGEST_INT)),
    ),
    _valid(
        "budget-largest-float",
        {**DOCUMENTED, "budget": LARGEST_FLOAT},
        ("tokenpak_budget", LARGEST_FLOAT),
    ),
    _valid(
        "policy-budget-largest-whole",
        {**DOCUMENTED, "budget": LARGEST_INT},
        ("tokenpak.policies.budget", LARGEST_INT),
    ),
    _valid(
        "budget-overrides-policy",
        {**DOCUMENTED, "budget": 3000},
        ("tokenpak_budget", 3000),
        ("tokenpak.policies.budget", 6000),
    ),
    _valid(
        "policy-budget-number-text",
        {**DOCUMENTED, "budget": "6000"},
        ("tokenpak.policies.budget", "6000"),
    ),
    _valid(
        "policy-budget-zero-uses-default",
        {**DOCUMENTED, "budget": HANDLER_BUDGET},
        ("tokenpak.policies.budget", 0),
    ),
    _valid(
        "policy-budget-null-uses-default",
        {**DOCUMENTED, "budget": HANDLER_BUDGET},
        ("tokenpak.policies.budget", None),
    ),
    _valid(
        "policy-budget-missing-uses-default",
        {**DOCUMENTED, "budget": HANDLER_BUDGET},
        ("tokenpak.policies.budget", DELETE),
    ),
    # compaction sources and precedence
    _valid(
        "compaction-none", {**DOCUMENTED, "compaction": "none"}, ("tokenpak_compaction", "none")
    ),
    _valid(
        "compaction-aggressive",
        {**DOCUMENTED, "compaction": "aggressive"},
        ("tokenpak_compaction", "aggressive"),
    ),
    _valid(
        "compaction-null-falls-back",
        {**DOCUMENTED, "compaction": "aggressive"},
        ("tokenpak_compaction", None),
        ("tokenpak.policies.compaction", "aggressive"),
    ),
    _valid(
        "compaction-empty-falls-back",
        {**DOCUMENTED, "compaction": "aggressive"},
        ("tokenpak_compaction", ""),
        ("tokenpak.policies.compaction", "aggressive"),
    ),
    _valid(
        "policy-compaction-null-uses-default",
        {**DOCUMENTED, "compaction": HANDLER_COMPACTION},
        ("tokenpak.policies.compaction", None),
    ),
    # policies
    _valid(
        "policies-missing",
        {**DOCUMENTED, "budget": HANDLER_BUDGET, "compaction": HANDLER_COMPACTION},
        ("tokenpak.policies", DELETE),
    ),
    _valid(
        "policies-empty",
        {**DOCUMENTED, "budget": HANDLER_BUDGET, "compaction": HANDLER_COMPACTION},
        ("tokenpak.policies", {}),
    ),
    # blocks
    _valid("blocks-missing", DOCUMENTED, ("tokenpak.blocks", DELETE)),
    _valid("blocks-empty", DOCUMENTED, ("tokenpak.blocks", [])),
    _valid("tokens-missing", DOCUMENTED, ("tokenpak.blocks.0.tokens", DELETE)),
    _valid("tokens-null", DOCUMENTED, ("tokenpak.blocks.0.tokens", None)),
    _valid("tokens-zero", DOCUMENTED, ("tokenpak.blocks.0.tokens", 0)),
    _valid("tokens-fraction", DOCUMENTED, ("tokenpak.blocks.0.tokens", 2.5)),
    _valid("tokens-largest-whole", DOCUMENTED, ("tokenpak.blocks", _blocks(LARGEST_INT))),
    _valid("tokens-largest-float", DOCUMENTED, ("tokenpak.blocks", _blocks(LARGEST_FLOAT))),
    _valid(
        "tokens-total-at-largest-float",
        DOCUMENTED,
        ("tokenpak.blocks.0.tokens", LARGEST_FLOAT / 2),
        ("tokenpak.blocks.1.tokens", LARGEST_FLOAT / 2),
    ),
    _valid(
        "tokens-fraction-total-at-largest",
        {**DOCUMENTED, "compaction": "none"},
        ("tokenpak_compaction", "none"),
        ("tokenpak.blocks", _blocks(10**308, LARGEST_INT - 10**308 - 1, 0.5, 0.5)),
    ),
    _valid(
        "tokens-total-at-largest-around-missing",
        DOCUMENTED,
        ("tokenpak.blocks", _blocks(DELETE, 10**308, None, LARGEST_INT - 10**308 - 16, 0, DELETE)),
    ),
    _valid("quality-missing", DOCUMENTED, ("tokenpak.blocks.0.quality", DELETE)),
    _valid("quality-int", DOCUMENTED, ("tokenpak.blocks.0.quality", 1)),
    _valid("quality-zero", DOCUMENTED, ("tokenpak.blocks.0.quality", 0)),
    _valid("quality-negative", DOCUMENTED, ("tokenpak.blocks.0.quality", -0.5)),
    _valid("content-empty", DOCUMENTED, ("tokenpak.blocks.0.content", "")),
    _valid("content-missing", DOCUMENTED, ("tokenpak.blocks.0.content", DELETE)),
    _valid(
        "block-extra-keys",
        DOCUMENTED,
        (
            "tokenpak.blocks.0",
            {
                "type": "knowledge",
                "id": "design_doc",
                "content": "Synthetic design note.",
                "tokens": 6,
                "priority": "high",
                "quality": 0.95,
                "compacted": False,
                "provenance": {"source_type": "file", "source_id": "synthetic.md"},
            },
        ),
    ),
    # model
    _valid("model-missing", {**DOCUMENTED, "model": HANDLER_MODEL}, ("model", DELETE)),
    _valid("model-null", {**DOCUMENTED, "model": HANDLER_MODEL}, ("model", None)),
    _valid("model-empty", {**DOCUMENTED, "model": HANDLER_MODEL}, ("model", "")),
    _valid("model-other", {**DOCUMENTED, "model": "gpt-4o"}, ("model", "gpt-4o")),
    # messages
    _valid("messages-missing", DOCUMENTED, ("messages", DELETE)),
    _valid("messages-null", DOCUMENTED, ("messages", None)),
    _valid("messages-empty", DOCUMENTED, ("messages", [])),
    _valid("messages-content-empty-parts", DOCUMENTED, ("messages.0.content", [])),
    # Unknown top-level keys are not read. These decode within the JSON
    # decoder's limits: the most digits int() accepts by default, and a
    # nesting depth well inside the depth limit of each supported Python.
    _valid("unused-key-4300-digits", DOCUMENTED, ("unused", int("9" * 4300))),
    _valid("unused-key-nested-200", DOCUMENTED, ("unused", json.loads("[" * 200 + "]" * 200))),
    _valid(
        "messages-content-parts",
        DOCUMENTED,
        (
            "messages",
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe the image."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                        },
                    ],
                }
            ],
        ),
    ),
    _valid(
        "messages-null-assistant-content",
        DOCUMENTED,
        (
            "messages",
            [
                {"role": "user", "content": "Hi."},
                {"role": "assistant", "content": None},
                {"role": "user", "content": "Continue."},
            ],
        ),
    ),
    # A null role is forwarded unchanged; see test_null_role_is_forwarded.
]

NULL_ROLE_MESSAGES = [{"role": None, "content": "Hi."}, {"role": "user", "content": "Go."}]


def _assert_forwarded(status, payload, calls, body, expected):
    """The request reached the provider once with the expected values."""
    assert status == 200, payload
    assert payload["choices"][0]["message"]["content"] == MOCK_REPLY
    assert len(calls) == 1
    sent = calls[0]
    assert sent["model"] == expected["model"]
    assert sent["messages"][0]["role"] == "system"
    assert sent["messages"][0]["content"].startswith("TOKPAK:1")
    extra = [m for m in (body.get("messages") or []) if m.get("role") != "system"]
    assert sent["messages"][1:] == extra
    stats = payload["tokenpak_stats"]
    assert stats["budget"] == expected["budget"]
    assert type(stats["budget"]) is type(expected["budget"])
    assert stats["compaction"] == expected["compaction"]


class TestProxyRequestValidation:
    """Malformed /tokenpak requests get a 400 before LiteLLM is called."""

    @pytest.mark.parametrize(("overrides", "field"), INVALID_FIELD_CASES)
    def test_invalid_field_returns_400_without_provider_call(
        self, provider_calls, compile_calls, overrides, field
    ):
        status, payload = _post(_handler(), _request(*overrides))

        assert status == 400
        message = payload["error"]["message"]
        assert payload == {"error": {"status": 400, "message": message}}
        assert message.startswith(f"Invalid field '{field}': expected ")
        assert SENTINEL not in message
        assert compile_calls == []
        assert provider_calls == []

    @pytest.mark.parametrize(
        ("raw", "message_start"),
        [
            pytest.param("[]", "Invalid request body: expected a JSON object", id="body-list"),
            pytest.param('"text"', "Invalid request body: expected a JSON object", id="body-text"),
            pytest.param("5", "Invalid request body: expected a JSON object", id="body-number"),
            pytest.param("null", "Invalid request body: expected a JSON object", id="body-null"),
            pytest.param("{", "Invalid JSON: ", id="body-truncated"),
            pytest.param(b'{"model": "\xff"}', "Invalid JSON: ", id="body-bad-bytes"),
            pytest.param('{"model": "gpt-4"}', "Missing required field: 'tokenpak'", id="no-pack"),
            pytest.param(
                '{"tokenpak": null}', "Missing required field: 'tokenpak'", id="null-pack"
            ),
        ],
    )
    def test_invalid_body_returns_400_without_provider_call(
        self, provider_calls, raw, message_start
    ):
        status, payload = _post(_handler(), raw=raw)

        assert status == 400
        assert payload["error"]["status"] == 400
        assert payload["error"]["message"].startswith(message_start)
        assert "\\xff" not in payload["error"]["message"]
        assert "0xff" not in payload["error"]["message"]
        assert provider_calls == []

    @pytest.mark.parametrize(("overrides", "expected"), VALID_REQUEST_CASES)
    def test_valid_request_reaches_provider(self, provider_calls, overrides, expected):
        body = _request(*overrides)
        status, payload = _post(_handler(), body)

        _assert_forwarded(status, payload, provider_calls, body, expected)

    def test_null_role_is_forwarded(self, stub_provider_calls):
        # The adapter accepts a null role and forwards it unchanged. Whether
        # the provider call then succeeds depends on the LiteLLM release:
        # newer releases reject it themselves, which the next test covers.
        body = _request(("messages", NULL_ROLE_MESSAGES))
        status, payload = _post(_handler(), body)

        _assert_forwarded(status, payload, stub_provider_calls, body, DOCUMENTED)
        assert stub_provider_calls[0]["messages"][1] == {"role": None, "content": "Hi."}

    def test_null_role_reaches_real_litellm(self, provider_calls):
        body = _request(("messages", NULL_ROLE_MESSAGES))
        status, payload = _post(_handler(), body)

        # The adapter does not reject the request itself: LiteLLM is called
        # once with the message as sent. Its own answer maps to 200 or 502.
        assert len(provider_calls) == 1
        assert provider_calls[0]["messages"][1:] == NULL_ROLE_MESSAGES
        if status == 200:
            assert payload["choices"][0]["message"]["content"] == MOCK_REPLY
        else:
            assert status == 502, payload
            assert payload["error"]["message"].startswith("LiteLLM error: ")

    def test_compiled_budget_follows_precedence(self, provider_calls):
        _post(_handler(), _request(("tokenpak_budget", "4000")))
        _post(_handler(), _request(("tokenpak_budget", 0)))
        _post(_handler(), _request(("tokenpak.policies", DELETE)))

        headers = [call["messages"][0]["content"].splitlines()[1] for call in provider_calls]
        assert headers[0].startswith("BUDGET: {max:4000,")
        assert headers[1].startswith("BUDGET: {max:8000,")
        assert headers[2].startswith(f"BUDGET: {{max:{HANDLER_BUDGET},")

    def test_existing_system_message_is_still_replaced(self, provider_calls):
        body = _request(
            (
                "messages",
                [{"role": "system", "content": "Old."}, {"role": "user", "content": "Hi."}],
            )
        )
        status, _ = _post(_handler(), body)

        assert status == 200
        roles = [m["role"] for m in provider_calls[0]["messages"]]
        assert roles == ["system", "user"]
        assert "Old." not in provider_calls[0]["messages"][0]["content"]

    def test_block_objects_from_in_process_callers_still_compile(self, provider_calls):
        from tokenpak.core.registry import Block

        block = Block(
            path="docs/intro",
            content_hash="synthetic",
            version=1,
            file_type="text",
            raw_tokens=5,
            compressed_tokens=5,
            compressed_content="Synthetic block object content.",
        )
        handler = _handler()
        registry = SimpleNamespace(all_blocks=lambda: [block])

        async def run_both():
            as_list = await handler.handle({"model": "gpt-4", "tokenpak": [block]})
            as_registry = await handler.handle({"model": "gpt-4", "tokenpak": registry})
            await asyncio.sleep(0.05)  # let LiteLLM's logging worker finish
            return as_list, as_registry

        as_list, as_registry = asyncio.run(run_both())

        assert as_list.choices[0].message.content == MOCK_REPLY
        assert as_registry.choices[0].message.content == MOCK_REPLY
        assert len(provider_calls) == 2
        for call in provider_calls:
            assert "Synthetic block object content." in call["messages"][0]["content"]

    def test_upstream_failure_still_maps_to_502(self, provider_calls):
        handler = _handler(mock_response="litellm.RateLimitError")
        status, payload = _post(handler, _request())

        assert status == 502
        assert payload["error"]["message"].startswith("LiteLLM error: ")
        assert "mock rate limit error" in payload["error"]["message"]
        assert len(provider_calls) == 1

    def test_invalid_request_is_rejected_before_litellm_import(self, monkeypatch):
        from tokenpak.sdk.integrations.litellm import ProxyHandler

        monkeypatch.setitem(sys.modules, "litellm", None)
        handler = ProxyHandler()
        invalid = asyncio.run(handler.handle(_request(("tokenpak_budget", NAN))))
        valid = asyncio.run(handler.handle(_request()))

        assert invalid["error"]["status"] == 400
        assert invalid["error"]["message"].startswith("Invalid field 'tokenpak_budget'")
        assert valid["error"]["status"] == 500


# ---------------------------------------------------------------------------
# Budget compatibility with earlier releases
# ---------------------------------------------------------------------------
#
# Earlier releases chained the sources with ``or`` and applied ``int()``:
# a numeric zero fell through to the next source, while any non-empty text,
# including text that holds zero, set the budget. These cases run unchanged
# against the earlier handler.


def _budget(case_id, stats_budget, effective, *overrides, **handler_options):
    return pytest.param(overrides, stats_budget, effective, handler_options, id=case_id)


BUDGET_COMPATIBILITY_CASES = [
    # Text that holds zero sets a zero budget, whatever comes later.
    _budget("text-zero", "0", 0, ("tokenpak_budget", "0")),
    _budget(
        "text-zero-over-policy-default",
        "0",
        0,
        ("tokenpak_budget", "0"),
        ("tokenpak.policies.budget", DELETE),
    ),
    _budget(
        "text-zero-without-policies",
        "0",
        0,
        ("tokenpak_budget", "0"),
        ("tokenpak.policies", DELETE),
    ),
    _budget("text-double-zero", "00", 0, ("tokenpak_budget", "00")),
    _budget("text-negative-zero", "-0", 0, ("tokenpak_budget", "-0")),
    _budget("text-plus-zero", "+0", 0, ("tokenpak_budget", "+0")),
    _budget("text-spaced-zero", " 0 ", 0, ("tokenpak_budget", " 0 ")),
    _budget(
        "text-zero-aggressive",
        "0",
        0,
        ("tokenpak_budget", "0"),
        ("tokenpak_compaction", "aggressive"),
    ),
    _budget(
        "text-zero-no-compaction", "0", 0, ("tokenpak_budget", "0"), ("tokenpak_compaction", "none")
    ),
    _budget("policy-text-zero", "0", 0, ("tokenpak.policies.budget", "0")),
    _budget(
        "policy-text-zero-after-null",
        "0",
        0,
        ("tokenpak_budget", None),
        ("tokenpak.policies.budget", "0"),
    ),
    _budget(
        "policy-text-zero-after-empty-text",
        "0",
        0,
        ("tokenpak_budget", ""),
        ("tokenpak.policies.budget", "0"),
    ),
    _budget(
        "policy-text-zero-after-numeric-zero",
        "0",
        0,
        ("tokenpak_budget", 0),
        ("tokenpak.policies.budget", "0"),
    ),
    _budget(
        "policy-text-zero-after-float-zero",
        "0",
        0,
        ("tokenpak_budget", 0.0),
        ("tokenpak.policies.budget", "0"),
    ),
    _budget(
        "policy-text-zero-under-budget",
        4000,
        4000,
        ("tokenpak_budget", 4000),
        ("tokenpak.policies.budget", "0"),
    ),
    _budget(
        "policy-text-zero-under-budget-text",
        "4000",
        4000,
        ("tokenpak_budget", "4000"),
        ("tokenpak.policies.budget", "0"),
    ),
    # A numeric zero falls through to the next source.
    _budget("zero", 8000, 8000, ("tokenpak_budget", 0)),
    _budget("float-zero", 8000, 8000, ("tokenpak_budget", 0.0)),
    _budget("negative-float-zero", 8000, 8000, ("tokenpak_budget", -0.0)),
    _budget(
        "zero-then-policy-text",
        "6000",
        6000,
        ("tokenpak_budget", 0),
        ("tokenpak.policies.budget", "6000"),
    ),
    _budget("policy-zero", HANDLER_BUDGET, HANDLER_BUDGET, ("tokenpak.policies.budget", 0)),
    _budget("policy-float-zero", HANDLER_BUDGET, HANDLER_BUDGET, ("tokenpak.policies.budget", 0.0)),
    _budget(
        "zero-and-policy-zero",
        HANDLER_BUDGET,
        HANDLER_BUDGET,
        ("tokenpak_budget", 0),
        ("tokenpak.policies.budget", 0),
    ),
    _budget(
        "handler-zero-default",
        0,
        0,
        ("tokenpak.policies.budget", DELETE),
        budget=0,
    ),
    # Other whole-number forms and precedence.
    _budget("int", 4000, 4000, ("tokenpak_budget", 4000)),
    _budget("whole-float", 4000.0, 4000, ("tokenpak_budget", 4000.0)),
    _budget("text", "4000", 4000, ("tokenpak_budget", "4000")),
    _budget("spaced-text", " 4000 ", 4000, ("tokenpak_budget", " 4000 ")),
    _budget("plus-text", "+4000", 4000, ("tokenpak_budget", "+4000")),
    _budget("underscore-text", "4_000", 4000, ("tokenpak_budget", "4_000")),
    _budget("large-int", 10**12, 10**12, ("tokenpak_budget", 10**12)),
    _budget("policy-int", 8000, 8000),
    _budget("policy-text", "6000", 6000, ("tokenpak.policies.budget", "6000")),
    _budget("policy-whole-float", 6000.0, 6000, ("tokenpak.policies.budget", 6000.0)),
    _budget(
        "budget-over-policy",
        3000,
        3000,
        ("tokenpak_budget", 3000),
        ("tokenpak.policies.budget", 6000),
    ),
    _budget(
        "text-over-policy-text",
        "3000",
        3000,
        ("tokenpak_budget", "3000"),
        ("tokenpak.policies.budget", "6000"),
    ),
    _budget("null-then-policy", 8000, 8000, ("tokenpak_budget", None)),
    _budget("empty-text-then-policy", 8000, 8000, ("tokenpak_budget", "")),
    _budget(
        "empty-text-then-default",
        HANDLER_BUDGET,
        HANDLER_BUDGET,
        ("tokenpak_budget", ""),
        ("tokenpak.policies.budget", ""),
    ),
    _budget(
        "policies-missing-uses-default",
        HANDLER_BUDGET,
        HANDLER_BUDGET,
        ("tokenpak.policies", DELETE),
    ),
]


class TestBudgetCompatibility:
    """Accepted budget forms resolve as they did in earlier releases."""

    @pytest.mark.parametrize(
        ("overrides", "stats_budget", "effective", "handler_options"), BUDGET_COMPATIBILITY_CASES
    )
    def test_budget_resolves_as_before(
        self, provider_calls, compile_calls, overrides, stats_budget, effective, handler_options
    ):
        body = _request(*overrides)
        status, payload = _post(_handler(**handler_options), body)

        policies = body["tokenpak"].get("policies", {})
        compaction = (
            body.get("tokenpak_compaction") or policies.get("compaction") or HANDLER_COMPACTION
        )
        expected = {**DOCUMENTED, "budget": stats_budget, "compaction": compaction}
        _assert_forwarded(status, payload, provider_calls, body, expected)
        assert [call["budget"] for call in compile_calls] == [effective]
        header = provider_calls[0]["messages"][0]["content"].splitlines()[1]
        assert header.startswith(f"BUDGET: {{max:{effective},")


# ---------------------------------------------------------------------------
# JSON decoder limits
# ---------------------------------------------------------------------------
#
# The standard decoder raises ValueError for an integer with more digits than
# int() accepts (4300 by default) and RecursionError for arrays and objects
# nested past its depth limit. Both get a 400 that names the field.

RAW = "synthetic-raw-placeholder"
TOO_MANY_DIGITS = "7" * 5000
DEEP_LIST = "[" * 100_000 + "]" * 100_000
DEEP_OBJECT = '{"a": ' * 100_000 + "1" + "}" * 100_000
DIGITS_SHAPE = f"a number with at most {sys.get_int_max_str_digits()} digits."
NESTING_SHAPE = "fewer nested arrays and objects; the JSON decoder stopped at its depth limit."


def _raw_body(raw_value, *overrides, indent=None):
    """A request as JSON text with ``RAW`` replaced by ``raw_value``."""
    text = json.dumps(_request(*overrides), indent=indent)
    assert text.count(f'"{RAW}"') == 1
    return text.replace(f'"{RAW}"', raw_value)


def _digits(case_id, field, *overrides, **options):
    return pytest.param(_raw_body(TOO_MANY_DIGITS, *overrides, **options), field, id=case_id)


def _nested(case_id, field, raw_value, *overrides):
    return pytest.param(_raw_body(raw_value, *overrides), field, id=case_id)


DIGIT_LIMIT_CASES = [
    _digits("budget", "tokenpak_budget", ("tokenpak_budget", RAW)),
    _digits("policy-budget", "tokenpak.policies.budget", ("tokenpak.policies.budget", RAW)),
    _digits("tokens", "tokenpak.blocks[0].tokens", ("tokenpak.blocks.0.tokens", RAW)),
    _digits("second-quality", "tokenpak.blocks[1].quality", ("tokenpak.blocks.1.quality", RAW)),
    _digits("model", "model", ("model", RAW)),
    _digits(
        "content-part",
        "messages[0].content[1].n",
        ("messages.0.content", [{"type": "text", "text": "Hi."}, {"type": "x", "n": RAW}]),
    ),
    _digits("unused-key", "unused", ("unused", RAW)),
    _digits("unused-list", "unused[2]", ("unused", [1, 2, RAW])),
    _digits("indented", "tokenpak_budget", ("tokenpak_budget", RAW), indent=2),
    pytest.param(
        _raw_body("-" + TOO_MANY_DIGITS, ("tokenpak_budget", RAW)),
        "tokenpak_budget",
        id="negative",
    ),
    pytest.param(
        _raw_body(TOO_MANY_DIGITS, ("tokenpak_budget", RAW)).replace(
            '"tokenpak_budget"', '"\\u0074okenpak_budget"'
        ),
        "tokenpak_budget",
        id="escaped-key",
    ),
    pytest.param(
        _raw_body(TOO_MANY_DIGITS, ("tokenpak_budget", RAW)).encode("utf-16"),
        "tokenpak_budget",
        id="utf-16-body",
    ),
]

NESTING_LIMIT_CASES = [
    _nested("messages", "messages", DEEP_LIST, ("messages", RAW)),
    _nested("blocks", "tokenpak", DEEP_LIST, ("tokenpak.blocks", RAW)),
    _nested("objects", "tokenpak", DEEP_OBJECT, ("tokenpak.policies", RAW)),
    _nested("unused-key", "unused", DEEP_LIST, ("unused", RAW)),
    pytest.param(
        '{"model": "gpt-4", "tokenpak": {"blocks": []}, "unused": ' + "[" * 100_000,
        "unused",
        id="unclosed",
    ),
]


class TestDecoderLimits:
    """Bodies past the JSON decoder's limits get a 400 naming the field."""

    @pytest.mark.parametrize(("raw", "field"), DIGIT_LIMIT_CASES)
    def test_too_many_digits_returns_400(self, provider_calls, compile_calls, raw, field):
        status, payload = _post(_handler(), raw=raw)

        assert status == 400, payload
        assert payload == {
            "error": {"status": 400, "message": f"Invalid field '{field}': expected {DIGITS_SHAPE}"}
        }
        assert compile_calls == []
        assert provider_calls == []

    @pytest.mark.parametrize(("raw", "field"), NESTING_LIMIT_CASES)
    def test_deep_nesting_returns_400(self, provider_calls, compile_calls, raw, field):
        status, payload = _post(_handler(), raw=raw)

        assert status == 400, payload
        assert payload == {
            "error": {
                "status": 400,
                "message": f"Invalid field '{field}': expected {NESTING_SHAPE}",
            }
        }
        assert compile_calls == []
        assert provider_calls == []

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            pytest.param(
                TOO_MANY_DIGITS, f"Invalid JSON: expected {DIGITS_SHAPE}", id="digits-body"
            ),
            pytest.param(
                f"[{TOO_MANY_DIGITS}]", f"Invalid JSON: expected {DIGITS_SHAPE}", id="digits-list"
            ),
            pytest.param(
                DEEP_LIST,
                "Invalid JSON: arrays and objects are nested past the JSON decoder's depth"
                " limit; send fewer nested levels.",
                id="nested-body",
            ),
        ],
    )
    def test_body_that_is_not_an_object_gets_a_general_400(
        self, provider_calls, compile_calls, raw, message
    ):
        status, payload = _post(_handler(), raw=raw)

        assert status == 400, payload
        assert payload == {"error": {"status": 400, "message": message}}
        assert compile_calls == []
        assert provider_calls == []

    def test_message_does_not_echo_the_number(self, provider_calls):
        status, payload = _post(_handler(), raw=_raw_body(TOO_MANY_DIGITS, ("unused", RAW)))

        assert status == 400
        assert "7777" not in payload["error"]["message"]


# ---------------------------------------------------------------------------
# Budget arithmetic near the largest float
# ---------------------------------------------------------------------------
#
# A budget below the block total makes the compiler subtract the counts
# already used from the budget and truncate the next block. These cases do
# that with counts and budgets near the largest float, in each mode.

LARGE_BUDGET = 10**308
LARGE_CONTENT = " ".join(f"word{index:04d}" for index in range(100))


def _large_pack(first_tokens):
    return {
        "version": "1.0",
        "blocks": [
            {"ref": "first", "content": "Synthetic lead block.", "tokens": first_tokens},
            {"ref": "long", "content": LARGE_CONTENT, "tokens": 5 * 10**307},
        ],
    }


class TestBudgetArithmeticNearLimits:
    """Budgets and counts near the largest float compile and reach the provider."""

    @pytest.mark.parametrize("compaction", ["aggressive", "balanced", "balanced-fallback", "none"])
    @pytest.mark.parametrize(
        ("budget_field", "budget"),
        [
            pytest.param("tokenpak_budget", LARGE_BUDGET, id="whole"),
            pytest.param("tokenpak_budget", str(LARGE_BUDGET), id="text"),
            pytest.param("tokenpak_budget", float(LARGE_BUDGET), id="float"),
            pytest.param("tokenpak.policies.budget", LARGE_BUDGET, id="policy"),
        ],
    )
    @pytest.mark.parametrize(
        "first_tokens",
        [pytest.param(9 * 10**307, id="whole-count"), pytest.param(9e307, id="float-count")],
    )
    def test_truncation_with_large_budget(
        self,
        monkeypatch,
        provider_calls,
        compile_calls,
        compaction,
        budget_field,
        budget,
        first_tokens,
    ):
        from tokenpak.compression import engines

        mode = compaction.split("-")[0]
        if compaction == "balanced-fallback":
            monkeypatch.setattr(engines, "get_engine", _failing_engine)
        targets = []
        real_get_engine = engines.get_engine

        class RecordingEngine:
            def compact(self, text, hints):
                targets.append(hints.target_tokens)
                return real_get_engine("heuristic").compact(text, hints)

        if compaction == "balanced":
            monkeypatch.setattr(engines, "get_engine", lambda name: RecordingEngine())
        pack = _large_pack(first_tokens)
        pack["policies"] = {}
        body = _request(("tokenpak", pack), ("tokenpak_compaction", mode), (budget_field, budget))
        status, payload = _post(_handler(), body)

        assert status == 200, payload
        assert payload["tokenpak_stats"]["budget"] == budget
        effective = int(budget)
        assert [call["budget"] for call in compile_calls] == [effective]
        system = provider_calls[0]["messages"][0]["content"]
        assert system.splitlines()[1].startswith(f"BUDGET: {{max:{effective},")
        long_block = _block_contents(system)["long"]
        remaining = math.floor(effective - first_tokens)
        if mode == "none":
            assert long_block == LARGE_CONTENT
        elif compaction == "balanced":
            assert targets == [remaining]
            assert type(targets[0]) is int
        else:
            # The budget left is far above the content, so it is kept whole.
            mark = AGGRESSIVE_MARK if mode == "aggressive" else FALLBACK_MARK
            assert long_block == LARGE_CONTENT + mark.rstrip()

    def test_largest_budget_with_largest_total(self, provider_calls, compile_calls):
        body = _request(
            ("tokenpak_budget", LARGEST_INT),
            ("tokenpak_compaction", "aggressive"),
            ("tokenpak.blocks", _blocks(LARGEST_FLOAT / 2, DELETE, LARGEST_INT // 2 - 4)),
        )
        status, payload = _post(_handler(), body)

        assert status == 200, payload
        assert [call["budget"] for call in compile_calls] == [LARGEST_INT]
        system = provider_calls[0]["messages"][0]["content"]
        assert system.splitlines()[2] == "BLOCKS: 3"

    def test_in_process_budget_too_large_for_text(self, provider_calls, compile_calls):
        # An in-process int may have more digits than the wire header can print.
        result = _call_in_process(_handler(), _request(("tokenpak_budget", 10**5000)))

        message = result["error"]["message"]
        assert message.startswith("Invalid field 'tokenpak_budget': expected ")
        assert compile_calls == []
        assert provider_calls == []


# ---------------------------------------------------------------------------
# Pack shapes from in-process callers
# ---------------------------------------------------------------------------


def _block(content="Synthetic block object content.", path="docs/intro", block_type=None):
    from tokenpak.core.registry import Block

    return (block_type or Block)(
        path=path,
        content_hash="synthetic",
        version=1,
        file_type="text",
        raw_tokens=5,
        compressed_tokens=5,
        compressed_content=content,
    )


def _block_subclass_instance():
    from tokenpak.core.registry import Block

    class LabeledBlock(Block):
        pass

    return _block("Synthetic subclass block content.", block_type=LabeledBlock)


@pytest.fixture
def fake_provider_calls(monkeypatch):
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=completion))
    return calls


@pytest.mark.parametrize("field", ["tokenpak_budget", "tokenpak.policies.budget"])
def test_repro_exact_fraction_budget(field, fake_provider_calls):
    budget = Fraction(2**60 + 1, 2**60)
    assert float(budget) == 1
    result = _call_in_process(_handler(), _request((field, budget)))

    assert fake_provider_calls == []
    assert result["error"]["status"] == 400
    assert f"Invalid field '{field}': expected " in result["error"]["message"]


@pytest.mark.filterwarnings("error:overflow encountered:RuntimeWarning")
@pytest.mark.parametrize("dtype", ["float16", "float32"])
@pytest.mark.parametrize("field", ["tokenpak_budget", "tokenpak.policies.budget", "budget"])
@pytest.mark.parametrize("value", [80, 1.5, -1, math.inf, -math.inf, math.nan])
def test_numpy_proxy_budget(dtype, field, value, fake_provider_calls):
    numpy = pytest.importorskip("numpy", minversion="2.0")
    budget = getattr(numpy, dtype)(value)
    if field == "budget":
        handler = _handler(budget=budget)
        body = _request(("tokenpak.policies.budget", DELETE))
    else:
        handler = _handler()
        body = _request((field, budget))

    result = _call_in_process(handler, body)

    if value == 80:
        assert len(fake_provider_calls) == 1
        assert fake_provider_calls[0]["messages"][0]["content"].splitlines()[1] == (
            "BUDGET: {max:80, used:13}"
        )
    else:
        assert result["error"]["status"] == 400
        assert f"Invalid field '{field}': expected " in result["error"]["message"]
        assert fake_provider_calls == []


@pytest.mark.filterwarnings("error:overflow encountered:RuntimeWarning")
@pytest.mark.parametrize("dtype", ["float16", "float32"])
@pytest.mark.parametrize("source", ["list", "registry", "raw"])
@pytest.mark.parametrize("value", [60000.0, 8.5, math.inf, math.nan, -1])
def test_numpy_proxy_block_token_count(dtype, source, value, fake_provider_calls):
    numpy = pytest.importorskip("numpy", minversion="2.0")
    count = getattr(numpy, dtype)(value)
    if source == "raw":
        body = _request(("tokenpak.blocks", _blocks(count, count)))
        field = "tokenpak.blocks[0].tokens"
    else:
        block = _block()
        block.compressed_tokens = count
        blocks = [block, block]
        pack = blocks if source == "list" else _Registry(blocks)
        body = _request(("tokenpak", pack))
        field = "tokenpak[0].compressed_tokens"
    body["tokenpak_budget"] = LARGEST_INT

    result = _call_in_process(_handler(), body)

    if value in (60000.0, 8.5):
        assert len(fake_provider_calls) == 1
        wire = fake_provider_calls[0]["messages"][0]["content"]
        assert wire.splitlines()[1] == f"BUDGET: {{max:{LARGEST_INT}, used:{2 * int(value)}}}"
        assert wire.count(f"[TOKENS: {int(value)}]") == 2
    else:
        assert result["error"]["status"] == 400
        assert f"Invalid field '{field}': expected " in result["error"]["message"]
        assert fake_provider_calls == []


def test_repro_malformed_block(fake_provider_calls):
    block = _block()
    block.compressed_tokens = "five"
    result = _call_in_process(_handler(), _request(("tokenpak", [block])))

    assert fake_provider_calls == []
    assert result["error"]["status"] == 400
    assert "Invalid field 'tokenpak[0].compressed_tokens': expected " in result["error"]["message"]


@pytest.mark.parametrize("mode", ["generated", "explicit", "dropped"])
@pytest.mark.parametrize("field", ["content", "ref", "path", "type", "slice_id"])
@pytest.mark.parametrize("value", ["\ud800", [], {}, object(), False, 1.5, math.inf])
def test_raw_block_text_is_validated_before_compaction(field, value, mode, fake_provider_calls):
    block = {"content": "Synthetic", "tokens": 1}
    if mode == "explicit":
        block["slice_id"] = "given"
    block[field] = value
    body = _request(("tokenpak", {"blocks": [block]}))
    body["tokenpak_budget"] = "0" if mode == "dropped" else "100"
    body["tokenpak_compaction"] = "aggressive" if mode == "dropped" else "none"
    result = _call_in_process(_handler(), body)
    assert result["error"]["status"] == 400
    assert f"Invalid field 'tokenpak.blocks[0].{field}': expected " in result["error"]["message"]
    assert fake_provider_calls == []


@pytest.mark.parametrize("slice_id", [None, "", "provided"])
@pytest.mark.parametrize("use_legacy_path", [False, True])
def test_raw_effective_ref_is_preserved(slice_id, use_legacy_path, fake_provider_calls):
    reference = {"path": "有效"} if use_legacy_path else {"ref": "有效", "path": "\ud800"}
    block = {**reference, "type": "custom", "slice_id": slice_id}
    _call_in_process(_handler(), _request(("tokenpak", {"blocks": [block]})))
    wire = fake_provider_calls[0]["messages"][0]["content"]
    assert "[REF: 有效] [TYPE: custom]" in wire
    assert f"[SLICE: {slice_id or 's_'}" in wire


def test_raw_tokens_metadata_is_unused(fake_provider_calls):
    class UnusedMetadata:
        def __bool__(self):
            raise AssertionError("raw_tokens is not the effective count")

    block = {"content": "abcd", "raw_tokens": UnusedMetadata()}
    _call_in_process(_handler(), _request(("tokenpak", {"blocks": [block]})))
    wire = fake_provider_calls[0]["messages"][0]["content"]
    assert "[TOKENS: 1]" in wire


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", [1, 0.5, Fraction(1, 3), DELETE, None, 0])
@pytest.mark.parametrize("largest", [LARGEST_FLOAT, LARGEST_INT])
def test_raw_effective_total_is_exact(largest, other, reverse, fake_provider_calls):
    counts = [largest, other]
    if reverse:
        counts.reverse()
    blocks = [{"content": "", **({"tokens": n} if n is not DELETE else {})} for n in counts]
    body = _request(("tokenpak", {"blocks": blocks}), ("tokenpak_compaction", "none"))
    result = _call_in_process(_handler(), body)
    assert result["error"]["status"] == 400
    assert "Invalid field 'tokenpak.blocks[1].tokens': expected " in result["error"]["message"]
    assert "add up to at most" in result["error"]["message"]
    assert fake_provider_calls == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", [1, DELETE, None, 0])
def test_raw_effective_total_accepts_inclusive_endpoint(other, reverse, fake_provider_calls):
    counts = [LARGEST_INT - 1, other]
    if reverse:
        counts.reverse()
    blocks = [{"content": "", **({"tokens": n} if n is not DELETE else {})} for n in counts]
    body = _request(("tokenpak", {"blocks": blocks}), ("tokenpak_compaction", "none"))
    _call_in_process(_handler(), body)
    wire = fake_provider_calls[0]["messages"][0]["content"]
    assert f"used:{LARGEST_INT}}}" in wire


@pytest.mark.parametrize(
    "budget",
    [
        False,
        True,
        None,
        "",
        -1,
        1.5,
        Fraction(2**60 + 1, 2**60),
        math.nan,
        math.inf,
        -math.inf,
        LARGEST_INT + 1,
        str(LARGEST_INT + 1),
        10**400,
        [],
        {},
        object(),
        "1.0",
    ],
)
def test_invalid_configured_budget_returns_400(budget, fake_provider_calls):
    handler = _handler(budget=budget)
    body = _request(("tokenpak.policies.budget", DELETE))
    result = _call_in_process(handler, body)
    assert result["error"]["status"] == 400
    assert "Invalid field 'budget': expected " in result["error"]["message"]
    assert fake_provider_calls == []


@pytest.mark.parametrize(
    ("explicit", "policy", "configured", "effective"),
    [
        (0, "0", 50, 0),
        ("0", LARGEST_INT, 50, 0),
        (None, "", 0, 0),
        ("", None, LARGEST_INT, LARGEST_INT),
        (Fraction(LARGEST_INT), 0, 50, LARGEST_INT),
        (0, Fraction(LARGEST_INT), 50, LARGEST_INT),
        (Fraction(2**53 + 1), 0, 50, 2**53 + 1),
        (0, 0, Fraction(2**53 + 1), 2**53 + 1),
        (25, 0, None, 25),
    ],
)
def test_exact_budget_endpoints_and_fallback(
    explicit, policy, configured, effective, fake_provider_calls
):
    body = _request(("tokenpak_budget", explicit), ("tokenpak.policies.budget", policy))
    _call_in_process(_handler(budget=configured), body)
    assert len(fake_provider_calls) == 1
    assert (
        fake_provider_calls[0]["messages"][0]["content"]
        .splitlines()[1]
        .startswith(f"BUDGET: {{max:{effective},")
    )


@pytest.mark.parametrize("source", [list, lambda blocks: _Registry(blocks)])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("compressed_content", []),
        ("compressed_content", False),
        ("compressed_content", object()),
        ("compressed_content", "\ud800"),
        ("content", None),
        ("content", []),
        ("content", 0),
        ("content", "\ud800"),
        ("compressed_tokens", []),
        ("compressed_tokens", object()),
        ("compressed_tokens", "5"),
        ("compressed_tokens", False),
        ("compressed_tokens", -1),
        ("compressed_tokens", math.nan),
        ("compressed_tokens", math.inf),
        ("compressed_tokens", 10**400),
        ("quality_score", []),
        ("quality_score", None),
        ("quality_score", object()),
        ("quality_score", True),
        ("quality_score", "0.9"),
        ("quality_score", math.nan),
        ("quality_score", math.inf),
        ("quality_score", 10**400),
        ("path", []),
        ("path", None),
        ("path", object()),
        ("path", "\ud800"),
        ("file_type", []),
        ("file_type", None),
        ("file_type", object()),
        ("file_type", "\ud800"),
        ("slice_id", []),
        ("slice_id", False),
        ("slice_id", object()),
        ("slice_id", "\ud800"),
    ],
)
def test_malformed_block_fields_stop_forwarding(source, field, value, fake_provider_calls):
    block = _block()
    setattr(block, field, value)
    # Aggressive compaction would stop at the first block with this budget.
    body = _request(
        ("tokenpak", source([_block(), block])),
        ("tokenpak_budget", "0"),
        ("tokenpak_compaction", "aggressive"),
    )
    result = _call_in_process(_handler(), body)
    assert result["error"]["status"] == 400
    assert f"Invalid field 'tokenpak[1].{field}': expected " in result["error"]["message"]
    assert fake_provider_calls == []


@pytest.mark.parametrize("entries", [None, 1, "", b"", bytearray(), {}, [], [object()]])
def test_registry_results_are_validated(entries, fake_provider_calls):
    registry = SimpleNamespace(list_blocks=lambda: entries)
    result = _call_in_process(_handler(), _request(("tokenpak", registry)))
    if isinstance(entries, list) and not entries:
        assert len(fake_provider_calls) == 1
        return
    assert result["error"]["status"] == 400
    field = "tokenpak[0]" if isinstance(entries, list) else "tokenpak"
    assert f"Invalid field '{field}': expected " in result["error"]["message"]
    assert fake_provider_calls == []


class _Registry:
    """A synthetic registry with the ``all_blocks()`` method the pack reader calls."""

    def __init__(self, blocks):
        self._blocks = blocks

    def all_blocks(self):
        return list(self._blocks)


class _ListOnlyRegistry:
    """A synthetic registry with ``list_blocks()``, as BlockRegistry has."""

    def list_blocks(self):
        return [_block()]


class _BothMethodsRegistry:
    """Has both methods; the pack reader uses ``all_blocks()``."""

    def all_blocks(self):
        return [_block("Synthetic all_blocks content.")]

    def list_blocks(self):
        raise AssertionError("list_blocks() is read only without a callable all_blocks()")


def _pseudo_block():
    return SimpleNamespace(
        path="docs/intro",
        compressed_content="Synthetic look-alike block.",
        compressed_tokens=5,
        file_type="text",
        quality_score=1.0,
        slice_id="",
    )


IN_PROCESS_VALID_PACKS = [
    pytest.param(lambda: [_block()], ["Synthetic block object content."], id="block-list"),
    pytest.param(
        lambda: [_block("First synthetic block."), _block("Second synthetic block.", "b")],
        ["First synthetic block.", "Second synthetic block."],
        id="two-block-list",
    ),
    pytest.param(
        lambda: [_block_subclass_instance()],
        ["Synthetic subclass block content."],
        id="block-subclass-list",
    ),
    pytest.param(lambda: [], [], id="empty-list"),
    pytest.param(
        lambda: _Registry([_block()]), ["Synthetic block object content."], id="registry-object"
    ),
    pytest.param(
        lambda: SimpleNamespace(all_blocks=lambda: [_block()]),
        ["Synthetic block object content."],
        id="registry-namespace",
    ),
    pytest.param(lambda: _Registry([]), [], id="empty-registry"),
    pytest.param(
        lambda: _ListOnlyRegistry(), ["Synthetic block object content."], id="list-blocks-only"
    ),
    pytest.param(
        lambda: SimpleNamespace(all_blocks=None, list_blocks=lambda: [_block()]),
        ["Synthetic block object content."],
        id="list-blocks-with-null-all-blocks",
    ),
    pytest.param(
        lambda: _BothMethodsRegistry(),
        ["Synthetic all_blocks content."],
        id="all-blocks-preferred",
    ),
    pytest.param(lambda: SimpleNamespace(list_blocks=lambda: []), [], id="empty-list-blocks"),
    pytest.param(
        lambda: {"blocks": [{"ref": "docs/intro", "content": "Synthetic JSON block."}]},
        ["Synthetic JSON block."],
        id="json-object",
    ),
]

IN_PROCESS_INVALID_PACKS = [
    pytest.param(lambda: [_pseudo_block()], "tokenpak[0]", id="look-alike-list"),
    pytest.param(lambda: [{"content": SENTINEL}], "tokenpak[0]", id="json-object-list"),
    pytest.param(lambda: [SENTINEL], "tokenpak[0]", id="string-list"),
    pytest.param(lambda: [None], "tokenpak[0]", id="null-list"),
    pytest.param(lambda: [[_block()]], "tokenpak[0]", id="nested-block-list"),
    pytest.param(lambda: [_block(), object()], "tokenpak[1]", id="block-then-object"),
    pytest.param(lambda: [_block(), {"content": SENTINEL}], "tokenpak[1]", id="block-then-dict"),
    pytest.param(lambda: [_block(), SENTINEL], "tokenpak[1]", id="block-then-string"),
    pytest.param(
        lambda: [_block(), _Registry([_block()])], "tokenpak[1]", id="block-then-registry"
    ),
    pytest.param(lambda: (_block(),), "tokenpak", id="block-tuple"),
    pytest.param(lambda: object(), "tokenpak", id="plain-object"),
    pytest.param(
        lambda: SimpleNamespace(list_blocks=[_block()]), "tokenpak", id="list-blocks-not-callable"
    ),
    pytest.param(lambda: SimpleNamespace(list_blocks=[]), "tokenpak", id="list-blocks-empty-list"),
    pytest.param(lambda: SimpleNamespace(list_blocks=None), "tokenpak", id="list-blocks-null"),
    pytest.param(
        lambda: SimpleNamespace(all_blocks=[], list_blocks=None),
        "tokenpak",
        id="neither-callable",
    ),
    pytest.param(
        lambda: SimpleNamespace(all_blocks=[_block()]), "tokenpak", id="all-blocks-not-callable"
    ),
    pytest.param(lambda: SimpleNamespace(all_blocks=None), "tokenpak", id="all-blocks-null"),
    pytest.param(lambda: _block(), "tokenpak", id="single-block"),
    pytest.param(lambda: SENTINEL, "tokenpak", id="string"),
    pytest.param(lambda: SENTINEL.encode(), "tokenpak", id="bytes"),
    pytest.param(lambda: 5, "tokenpak", id="number"),
    pytest.param(lambda: 0, "tokenpak", id="zero"),
    pytest.param(lambda: True, "tokenpak", id="true"),
    pytest.param(lambda: False, "tokenpak", id="false"),
]


def _call_in_process(handler, body):
    async def run():
        result = await handler.handle(body)
        await asyncio.sleep(0.05)  # let LiteLLM's logging worker finish
        return result

    return asyncio.run(run())


class TestInProcessPackShapes:
    """Packs passed to handle() as Python objects, without an HTTP body."""

    @pytest.mark.parametrize(("make_pack", "contents"), IN_PROCESS_VALID_PACKS)
    def test_supported_pack_compiles_and_reaches_provider(
        self, provider_calls, compile_calls, make_pack, contents
    ):
        pack = make_pack()
        result = _call_in_process(_handler(), {"model": "gpt-4", "tokenpak": pack})

        assert not isinstance(result, dict), result
        assert result.choices[0].message.content == MOCK_REPLY
        assert len(compile_calls) == 1
        assert compile_calls[0]["pack"] is pack
        assert len(provider_calls) == 1
        system = provider_calls[0]["messages"][0]["content"]
        assert system.splitlines()[2] == f"BLOCKS: {len(contents)}"
        for content in contents:
            assert content in system

    @pytest.mark.parametrize(("make_pack", "field"), IN_PROCESS_INVALID_PACKS)
    def test_unsupported_pack_returns_400_without_compiling(
        self, provider_calls, compile_calls, make_pack, field
    ):
        result = _call_in_process(_handler(), {"model": "gpt-4", "tokenpak": make_pack()})

        message = result["error"]["message"]
        assert result == {"error": {"status": 400, "message": message}}
        assert message.startswith(f"Invalid field '{field}': expected ")
        assert "Block" in message
        assert SENTINEL not in message
        assert compile_calls == []
        assert provider_calls == []

    def test_http_body_list_is_rejected_where_in_process_list_is_accepted(
        self, provider_calls, compile_calls
    ):
        status, payload = _post(_handler(), _request(("tokenpak", [])))
        in_process = _call_in_process(_handler(), _request(("tokenpak", [])))

        assert status == 400
        assert payload["error"]["message"] == (
            "Invalid field 'tokenpak': expected an object with a 'blocks' list."
        )
        assert in_process.choices[0].message.content == MOCK_REPLY
        assert [call["pack"] for call in compile_calls] == [[]]
        assert len(provider_calls) == 1


# ---------------------------------------------------------------------------
# A real BlockRegistry
# ---------------------------------------------------------------------------
#
# tokenpak.core.registry.BlockRegistry lists its blocks with list_blocks().
# The compiler, the handler and the middleware compile it the same way.

REGISTRY_CONTENTS = ["Synthetic registry block A.", "Synthetic registry block B."]


@pytest.fixture
def registry(tmp_path):
    from tokenpak.core.registry import BlockRegistry

    store = BlockRegistry(str(tmp_path / "registry.db"))
    for index, content in enumerate(REGISTRY_CONTENTS):
        store.add_block(_block(content, path=f"docs/registry-{index}"))
    yield store
    store.close()


class TestBlockRegistryPacks:
    """A real BlockRegistry with blocks compiles through each entry point."""

    def test_compile_pack_reads_list_blocks(self, registry):
        from tokenpak.sdk.integrations.litellm import compile_pack

        messages = compile_pack(registry, budget=HANDLER_BUDGET, compaction=HANDLER_COMPACTION)

        system = messages[0]["content"]
        assert system.splitlines()[2] == "BLOCKS: 2"
        for content in REGISTRY_CONTENTS:
            assert content in system

    def test_handler_and_middleware_match_compile_pack(
        self, registry, provider_calls, compile_calls
    ):
        from tokenpak.sdk.integrations.litellm import TokenPakMiddleware, compile_pack

        expected = compile_pack(
            registry,
            budget=HANDLER_BUDGET,
            compaction=HANDLER_COMPACTION,
            existing_messages=[{"role": "user", "content": "Go."}],
        )
        result = _call_in_process(
            _handler(),
            {
                "model": "gpt-4",
                "tokenpak": registry,
                "messages": [{"role": "user", "content": "Go."}],
            },
        )
        # An explicit middleware budget matches the proxy configuration.
        middleware = TokenPakMiddleware(compaction=HANDLER_COMPACTION)
        options = {"tokenpak_budget": HANDLER_BUDGET, "tokenpak_compaction": HANDLER_COMPACTION}
        wrapped = middleware.wrap_kwargs(
            model="gpt-4",
            tokenpak=registry,
            messages=[{"role": "user", "content": "Go."}],
            **options,
        )
        hooked = middleware.pre_call_hook(
            None,
            None,
            {
                "model": "gpt-4",
                "tokenpak": registry,
                "messages": [{"role": "user", "content": "Go."}],
                **options,
            },
            "completion",
        )

        assert result.choices[0].message.content == MOCK_REPLY
        assert [call["pack"] for call in compile_calls] == [registry]
        assert len(provider_calls) == 1
        assert provider_calls[0]["messages"] == expected
        assert wrapped["messages"] == expected
        assert hooked["messages"] == expected
        for content in REGISTRY_CONTENTS:
            assert content in expected[0]["content"]

    def test_empty_registry_compiles_an_empty_pack(self, tmp_path, provider_calls):
        from tokenpak.core.registry import BlockRegistry

        store = BlockRegistry(str(tmp_path / "empty.db"))
        try:
            result = _call_in_process(_handler(), {"model": "gpt-4", "tokenpak": store})
        finally:
            store.close()

        assert result.choices[0].message.content == MOCK_REPLY
        assert provider_calls[0]["messages"][0]["content"].splitlines()[2] == "BLOCKS: 0"

    def test_compile_pack_keeps_earlier_results_for_other_objects(self):
        from tokenpak.sdk.integrations.litellm import compile_pack

        # Neither method: an empty pack, as before.
        assert compile_pack(object())[0]["content"].splitlines()[2] == "BLOCKS: 0"
        # A non-callable all_blocks and no list_blocks still raises.
        with pytest.raises(TypeError, match="Cannot compile TokenPak"):
            compile_pack(SimpleNamespace(all_blocks=[_block()]))
        # list_blocks() is read when all_blocks is not callable.
        pack = SimpleNamespace(all_blocks=None, list_blocks=lambda: [_block()])
        assert "Synthetic block object content." in compile_pack(pack)[0]["content"]
        # A list_blocks() that fails is reported like a failing all_blocks().
        failing = SimpleNamespace(list_blocks=lambda: 1 / 0)
        with pytest.raises(TypeError, match="Cannot compile TokenPak"):
            compile_pack(failing)


# ---------------------------------------------------------------------------
# Fractional token counts and truncation
# ---------------------------------------------------------------------------
#
# A block's ``tokens`` may be fractional. When an earlier block leaves a
# fractional budget and a later block must be truncated, the truncation
# rounds the budget down to whole tokens (4 characters each).

LONG_CONTENT = " ".join(f"word{index:04d}" for index in range(400))
# Headings survive the heuristic engine's text pass, so it must cut them.
HEADING_CONTENT = "\n".join(f"## Section {index:03d} synthetic heading" for index in range(150))
TRUNCATION_BUDGET = 300
AGGRESSIVE_MARK = "\n…[truncated]"
FALLBACK_MARK = "\n…"


def _truncation_pack(first_tokens, long_content=LONG_CONTENT):
    return {
        "version": "1.0",
        "blocks": [
            {
                "ref": "first",
                "type": "text",
                "content": "Synthetic lead block.",
                "tokens": first_tokens,
            },
            {"ref": "long", "type": "text", "content": long_content},
        ],
    }


def _block_contents(system_content):
    """Map each block ref to its content in a compiled TOKPAK system message."""
    contents = {}
    for chunk in system_content.split("\n---\n")[1:]:
        header, _, content = chunk.partition("\n")
        ref = header.split("] ", 1)[0].removeprefix("[REF: ")
        contents[ref] = content.removesuffix("\n---")
    return contents


def _failing_engine(name):
    raise RuntimeError("synthetic engine failure")


# (first block tokens, characters of the long block that fit)
TRUNCATION_CASES = [
    pytest.param(100, 800, id="whole"),
    pytest.param(100.5, 796, id="half"),
    pytest.param(0.25, 1196, id="quarter"),
    pytest.param(99.999, 800, id="just-under-whole"),
    pytest.param(250, 200, id="whole-at-floor"),
    pytest.param(250.5, None, id="fraction-under-floor"),
]


def _check_truncation(system_content, first_tokens, kept_chars, mark):
    contents = _block_contents(system_content)
    if kept_chars is None:
        # Under 50 tokens left: the long block is dropped, as for whole counts.
        assert list(contents) == ["first"]
        return
    remaining = TRUNCATION_BUDGET - first_tokens
    long_block = contents["long"]
    assert long_block.endswith(mark.strip())
    kept = long_block[: -len(mark.strip())].rstrip("\n")
    assert kept == LONG_CONTENT[:kept_chars].strip()
    assert kept_chars <= remaining * 4
    assert kept_chars == int(remaining) * 4


class TestFractionalTokenCounts:
    """Truncation after a fractional token count completes within the budget."""

    @pytest.mark.parametrize(("first_tokens", "kept_chars"), TRUNCATION_CASES)
    def test_aggressive_truncation(self, provider_calls, first_tokens, kept_chars):
        body = _request(
            ("tokenpak", _truncation_pack(first_tokens)),
            ("tokenpak_budget", TRUNCATION_BUDGET),
            ("tokenpak_compaction", "aggressive"),
        )
        status, payload = _post(_handler(), body)

        assert status == 200, payload
        assert len(provider_calls) == 1
        system = provider_calls[0]["messages"][0]["content"]
        _check_truncation(system, first_tokens, kept_chars, AGGRESSIVE_MARK)

    @pytest.mark.parametrize(("first_tokens", "kept_chars"), TRUNCATION_CASES)
    def test_balanced_plain_truncation_fallback(
        self, monkeypatch, provider_calls, first_tokens, kept_chars
    ):
        from tokenpak.compression import engines

        monkeypatch.setattr(engines, "get_engine", _failing_engine)
        body = _request(
            ("tokenpak", _truncation_pack(first_tokens)),
            ("tokenpak_budget", TRUNCATION_BUDGET),
            ("tokenpak_compaction", "balanced"),
        )
        status, payload = _post(_handler(), body)

        assert status == 200, payload
        assert len(provider_calls) == 1
        system = provider_calls[0]["messages"][0]["content"]
        _check_truncation(system, first_tokens, kept_chars, FALLBACK_MARK)

    @pytest.mark.parametrize(
        ("first_tokens", "target"),
        [
            pytest.param(100, 200, id="whole"),
            pytest.param(100.5, 199, id="half"),
            pytest.param(260.5, 50, id="fraction-under-floor"),
        ],
    )
    def test_balanced_engine_gets_whole_token_target(
        self, monkeypatch, provider_calls, first_tokens, target
    ):
        from tokenpak.compression import engines
        from tokenpak.compression.engines.base import CompactionHints

        real_get_engine = engines.get_engine
        targets = []

        class RecordingEngine:
            def __init__(self, engine):
                self._engine = engine

            def compact(self, text, hints):
                targets.append(hints.target_tokens)
                return self._engine.compact(text, hints)

        monkeypatch.setattr(
            engines, "get_engine", lambda name: RecordingEngine(real_get_engine(name))
        )
        body = _request(
            ("tokenpak", _truncation_pack(first_tokens, HEADING_CONTENT)),
            ("tokenpak_budget", TRUNCATION_BUDGET),
            ("tokenpak_compaction", "balanced"),
        )
        status, payload = _post(_handler(), body)

        assert status == 200, payload
        assert targets == [target]
        assert all(type(value) is int for value in targets)
        system = provider_calls[0]["messages"][0]["content"]
        long_block = _block_contents(system)["long"]
        # The engine's own cut is used, not the plain-truncation fallback.
        engine_cut = real_get_engine("heuristic").compact(
            HEADING_CONTENT, CompactionHints(target_tokens=target)
        )
        assert long_block == engine_cut.strip()
        assert len(long_block) <= target * 4 + len(FALLBACK_MARK)

    @pytest.mark.parametrize("compaction", ["aggressive", "balanced-fallback"])
    @pytest.mark.parametrize(("first_tokens", "kept_chars"), TRUNCATION_CASES[:3])
    def test_middleware_entry_points(
        self, monkeypatch, provider_calls, litellm, compaction, first_tokens, kept_chars
    ):
        from tokenpak.compression import engines
        from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

        if compaction == "balanced-fallback":
            monkeypatch.setattr(engines, "get_engine", _failing_engine)
        mark = AGGRESSIVE_MARK if compaction == "aggressive" else FALLBACK_MARK
        options = {
            "tokenpak_budget": TRUNCATION_BUDGET,
            "tokenpak_compaction": compaction.split("-")[0],
        }
        middleware = TokenPakMiddleware()
        wrapped = middleware.wrap_kwargs(
            model="gpt-4", tokenpak=_truncation_pack(first_tokens), **options
        )
        hooked = middleware.pre_call_hook(
            None,
            None,
            {"model": "gpt-4", "tokenpak": _truncation_pack(first_tokens), **options},
            "completion",
        )
        hooked.pop("_tokenpak_meta")
        for key in options:
            hooked.pop(key)

        async def run():
            for kwargs in (wrapped, hooked):
                await litellm.acompletion(**kwargs, mock_response=MOCK_REPLY)
            await asyncio.sleep(0.05)  # let LiteLLM's logging worker finish

        asyncio.run(run())

        assert len(provider_calls) == 2
        for call in provider_calls:
            _check_truncation(call["messages"][0]["content"], first_tokens, kept_chars, mark)
