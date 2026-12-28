"""
tokenpak.sdk — Unified SDK/framework adapter layer.

All adapters share the ``TokenPakAdapter`` base contract:

    prepare_request(request)  → normalised proxy dict
    send(prepared_request)    → raw proxy response dict
    parse_response(response)  → provider-native response dict
    extract_tokens(response)  → token-usage summary dict

Quick start
-----------
>>> from tokenpak.sdk import TokenPakClient, wrap_anthropic, tip_directive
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
- ``tokenpak.sdk.client``    — TIP control-plane client (forecast, reroute, cache_audit, handoffs)
- ``tokenpak.sdk.wrappers``  — 1-line ``wrap_anthropic`` / ``wrap_openai`` drop-in wrappers
- ``tokenpak.sdk.base``      — abstract base + exception hierarchy
- ``tokenpak.sdk.anthropic`` — Anthropic Messages API
- ``tokenpak.sdk.openai``    — OpenAI Chat Completions & Responses API
- ``tokenpak.sdk.langchain`` — LangChain (ChatOpenAI / ChatAnthropic)
- ``tokenpak.sdk.litellm``   — LiteLLM provider-agnostic routing
"""

from importlib import import_module as _import_module
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any as _Any

if _TYPE_CHECKING:
    from tokenpak.sdk import (
        anthropic,
        autogen,
        base,
        claude_cli,
        client,
        crewai,
        generic,
        langchain,
        langchain_adapter,
        litellm,
        llamaindex,
        local,
        openai,
        openclaw,
        registry,
        wrappers,
    )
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

# Local prompt compilation needs no HTTP transports. Keep the import path
# for each public symbol here, and let Python load submodules by name.
_EXPORTS = {
    "AnthropicAdapter": "anthropic",
    "TokenPakAdapter": "base",
    "TokenPakAdapterError": "base",
    "TokenPakAuthError": "base",
    "TokenPakConfigError": "base",
    "TokenPakTimeoutError": "base",
    "DEFAULT_PROXY_URL": "client",
    "AsyncTokenPakClient": "client",
    "RerouteHeaderSummary": "client",
    "SessionRerouteError": "client",
    "SpendGuardBlockedError": "client",
    "TokenPakClient": "client",
    "parse_control_plane_error": "client",
    "parse_reroute_headers": "client",
    "prepend_tip_directive": "client",
    "tip_directive": "client",
    "LangChainAdapter": "langchain",
    "LiteLLMAdapter": "litellm",
    "OpenAIAdapter": "openai",
    "wrap_anthropic": "wrappers",
    "wrap_openai": "wrappers",
}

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


def __getattr__(name: str) -> _Any:
    """Resolve a public SDK export on first use."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = _import_module("." + _EXPORTS.get(name, name), __name__)
    value = getattr(module, name) if name in _EXPORTS else module
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Include deferred names in editor completion and discovery."""
    return sorted(set(__all__).union(globals()))
