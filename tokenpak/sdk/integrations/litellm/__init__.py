"""TokenPak × LiteLLM integration.

Provides:
- ``TokenPakMiddleware``   — Prepares completion kwargs from TokenPak packs
- ``compile_pack``         — Low-level helper: TokenPack → LiteLLM messages
- ``ProxyHandler``         — ASGI handler for ``/tokenpak`` proxy endpoint

Quick start::

    from litellm import Router
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

    router = Router(
        model_list=[
            {"model_name": "gpt-4", "litellm_params": {"model": "openai/gpt-4"}},
        ],
    )
    mw = TokenPakMiddleware()
    pack = {"blocks": [{"ref": "intro", "content": "TokenPak compiles context packs."}]}
    response = router.completion(
        **mw.wrap_kwargs(
            model="gpt-4",
            tokenpak=pack,
            messages=[{"role": "user", "content": "Summarize the context."}],
        )
    )

"""

from .formatter import blocks_to_messages, compile_pack
from .middleware import TokenPakMiddleware
from .parser import parse_tokenpak_request
from .proxy import ProxyHandler

__all__ = [
    "TokenPakMiddleware",
    "compile_pack",
    "blocks_to_messages",
    "parse_tokenpak_request",
    "ProxyHandler",
    "formatter",
    "middleware",
    "parser",
    "proxy",
]
