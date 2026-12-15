"""
tokenpak.sdk — Unified SDK/framework adapter layer.

Provider adapters share the ``TokenPakAdapter`` base contract:

    prepare_request(request)  → normalised proxy dict
    send(prepared_request)    → raw proxy response dict
    parse_response(response)  → provider-native response dict
    extract_tokens(response)  → token-usage summary dict

Quick start
-----------
>>> from tokenpak import ContextPack, PackBlock
>>> from tokenpak.sdk import OpenAIAdapter
>>> pack = ContextPack(budget=128)
>>> _ = pack.add(PackBlock("test", "code", "assert cart([]) == 0", priority="critical"))
>>> result = pack.compile(strict=True)
>>> adapter = OpenAIAdapter("http://127.0.0.1:8766", api_key="example")
>>> request = adapter.prepare_request({"model": "example", "messages": result.to_messages()})
>>> request["messages"][0]["content"]
'assert cart([]) == 0'

Run ``python -m tokenpak.sdk --help`` for local files and piped output.
The example only prepares JSON. Call ``send`` or ``call`` with a configured
adapter when ready to contact a provider.

See also
--------
- ``tokenpak.sdk.client``    — TIP control-plane client (forecast, reroute, cache_audit, handoffs)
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
    tip_directive,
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
