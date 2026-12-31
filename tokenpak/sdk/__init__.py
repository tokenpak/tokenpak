"""
tokenpak.sdk — Unified SDK/framework adapter layer.

All adapters share the ``TokenPakAdapter`` base contract:

    prepare_request(request)  → normalised proxy dict
    send(prepared_request)    → raw proxy response dict
    parse_response(response)  → provider-native response dict
    extract_tokens(response)  → token-usage summary dict

Quick start
-----------
>>> from tokenpak.sdk import TokenPakClient, wrap_anthropic, tpk_directive
>>> tp = TokenPakClient("http://127.0.0.1:8766")
>>> forecast = tp.forecast(model="claude-sonnet-4-6", messages=[{"role": "user", "content": "Hi"}])
>>> reroute = tp.reroute(model="claude-sonnet-4-6", messages=[{"role": "user", "content": "Hi"}])

Adapter usage
-------------
>>> from tokenpak.sdk import AnthropicAdapter, OpenAIAdapter
>>> adapter = OpenAIAdapter(base_url="http://127.0.0.1:8766", api_key="sk-...")
>>> response = adapter.call({"model": "gpt-4o", "messages": [...]})
>>> usage = adapter.extract_tokens(response)

See also
--------
- ``tokenpak.sdk.client``    — TPK control-plane client (forecast, reroute, cache_audit, handoffs)
- ``tokenpak.sdk.wrappers``  — 1-line ``wrap_anthropic`` / ``wrap_openai`` drop-in wrappers
- ``tokenpak.sdk.base``      — abstract base + exception hierarchy
- ``tokenpak.sdk.anthropic`` — Anthropic Messages API
- ``tokenpak.sdk.openai``    — OpenAI Chat Completions & Responses API
- ``tokenpak.sdk.langchain`` — LangChain (ChatOpenAI / ChatAnthropic)
- ``tokenpak.sdk.litellm``   — LiteLLM provider-agnostic routing
"""

from tokenpak.sdk import client, wrappers
from tokenpak.sdk.anthropic import AnthropicAdapter
from tokenpak.sdk.base import (
    TokenPakAdapter,
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
)
from tokenpak.sdk.client import (
    DEFAULT_PROXY_URL,
    AsyncTokenPakClient,
    RerouteHeaderSummary,
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakClient,
    parse_control_plane_error,
    parse_reroute_headers,
    prepend_tip_directive,
    prepend_tpk_directive,
    tip_directive,
    tpk_directive,
)
from tokenpak.sdk.langchain import LangChainAdapter
from tokenpak.sdk.litellm import LiteLLMAdapter
from tokenpak.sdk.openai import OpenAIAdapter
from tokenpak.sdk.wrappers import wrap_anthropic, wrap_openai

__all__ = [
    "DEFAULT_PROXY_URL",
    "TokenPakClient",
    "AsyncTokenPakClient",
    "SpendGuardBlockedError",
    "SessionRerouteError",
    "RerouteHeaderSummary",
    "parse_control_plane_error",
    "parse_reroute_headers",
    "tip_directive",
    "prepend_tip_directive",
    "tpk_directive",
    "prepend_tpk_directive",
    "wrap_anthropic",
    "wrap_openai",
    "TokenPakAdapter",
    "TokenPakAdapterError",
    "TokenPakAuthError",
    "TokenPakConfigError",
    "TokenPakTimeoutError",
    "AnthropicAdapter",
    "OpenAIAdapter",
    "LangChainAdapter",
    "LiteLLMAdapter",
    "anthropic",
    "autogen",
    "base",
    "claude_cli",
    "client",
    "crewai",
    "generic",
    "langchain",
    "langchain_adapter",
    "litellm",
    "llamaindex",
    "local",
    "openai",
    "openclaw",
    "registry",
    "wrappers",
]
