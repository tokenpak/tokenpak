# SPDX-License-Identifier: Apache-2.0
"""Drop-in wrappers for official Anthropic and OpenAI Python SDK clients.

Routes an existing ``anthropic.Anthropic`` / ``AsyncAnthropic`` or
``openai.OpenAI`` / ``AsyncOpenAI`` instance through the local TokenPak TIP
proxy (``http://127.0.0.1:8766``) with one line of code:

    from tokenpak.sdk import wrap_anthropic, wrap_openai

    client = wrap_anthropic(anthropic.Anthropic(), session_id="auth-refactor")
    # Every call now:
    #   - routes through TokenPak with X-TokenPak-Session / X-TokenPak-Agent headers
    #   - parses X-TokenPak-Reroute* response headers onto the ``tokenpak_last_reroute`` attribute
    #   - translates HTTP 402 Spend Guard & Session Reroute blocks into typed
    #     SpendGuardBlockedError / SessionRerouteError exceptions
    #   - attaches a ``tokenpak`` (TokenPakClient) control-plane attribute for forecast/reroute/cache_audit
"""

from __future__ import annotations

import inspect
from typing import Any, Callable, Mapping, Optional

from tokenpak.sdk.client import (
    RerouteHeaderSummary,
    TokenPakClient,
    _resolve_proxy_url,
    parse_control_plane_error,
    parse_reroute_headers,
)


def _extract_error_payload(exc: BaseException) -> tuple[Optional[int], Any]:
    """Best-effort extraction of (status_code, json_body) from provider SDK exceptions."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    resp = getattr(exc, "response", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    if body is None and resp is not None:
        try:
            body = resp.json()
        except Exception:
            body = None
    if isinstance(body, Mapping) and "error" not in body:
        body = {"error": body}  # The openai package keeps only the inner object.
    return (int(status) if status is not None else None), body


class _TokenPakHeader(str):
    """A default header that a wrapper set. A copy of the client keeps this mark."""

    before: Optional[str] = None  # The value of the user that it replaced.


def _own(function: Any, name: str, default: Any = None) -> Any:
    """What a wrapper noted on ``function``. A mock has every other attribute too."""
    return getattr(function, "__dict__", {}).get(name, default)


def _set_default_headers(client: Any, headers: Mapping[str, str]) -> None:
    """Give a client these TokenPak headers in place of those of an earlier wrapper.

    What the user set stays, or comes back.
    """
    # Official anthropic/openai SDK clients expose _custom_headers and _client.headers
    for name in ("_custom_headers", "default_headers"):
        store = getattr(client, name, None)
        if not isinstance(store, dict):
            continue
        for key, value in list(store.items()):
            if isinstance(value, _TokenPakHeader):
                if value.before is None:
                    del store[key]
                else:
                    store[key] = value.before
        for key, value in headers.items():
            marked = _TokenPakHeader(value)
            marked.before = store.get(key)
            store[key] = marked

    http_client = getattr(client, "_client", None)
    if http_client is None or not hasattr(http_client, "headers"):
        return
    try:
        # httpx keeps bytes, so the note is on its client, which copies share.
        current = http_client.headers
        for key, (value, before) in _own(http_client, "_tokenpak_headers", {}).items():
            if current.get(key) == value:
                if before is None:
                    del current[key]
                else:
                    current[key] = before
        note = {key: (value, current.get(key)) for key, value in headers.items()}
        current.update(headers)
        http_client._tokenpak_headers = note
    except Exception:
        pass


def _attach_response_hook(
    client: Any,
    on_headers: Callable[[Mapping[str, Any]], None],
) -> bool:
    """Attach an httpx response event hook (sync or async) to capture X-TokenPak-Reroute* headers.

    False when the client has no hooks.
    """
    http_client = getattr(client, "_client", None)
    hooks = getattr(http_client, "event_hooks", None)
    if not isinstance(hooks, dict) or "response" not in hooks:
        return False

    # Wrapped again: the new hook replaces the one of this client.
    hooks["response"][:] = [
        hook for hook in hooks["response"] if _own(hook, "_tokenpak_client") is not client
    ]
    is_async = hasattr(http_client, "aclose")
    new_hook: Any
    if is_async:

        async def _async_hook(response: Any) -> None:
            try:
                on_headers(response.headers)
            except Exception:
                pass

        new_hook = _async_hook
    else:

        def _sync_hook(response: Any) -> None:
            try:
                on_headers(response.headers)
            except Exception:
                pass

        new_hook = _sync_hook
    new_hook._tokenpak_client = client
    hooks["response"].append(new_hook)
    return True


def _ignore(_headers: Mapping[str, Any]) -> None:
    """The headers are read in another place."""


def _wrap_callable(
    fn: Callable[..., Any],
    *,
    capture_headers: Callable[[Mapping[str, Any]], None],
) -> Callable[..., Any]:
    """Wrap a sync or async SDK method to translate HTTP 402s into typed TIP exceptions."""
    fn = _own(fn, "_tokenpak_wraps", fn)  # Wrapped again: only once around the method.

    async def _awaited(pending: Any) -> Any:
        try:
            result = await pending
        except Exception as exc:
            status, body = _extract_error_payload(exc)
            typed = parse_control_plane_error(status or 0, body)
            if typed is not None:
                raise typed from exc
            raise
        hdrs = getattr(result, "headers", None)
        if isinstance(hdrs, Mapping):
            capture_headers(hdrs)
        return result

    if inspect.iscoroutinefunction(fn):

        async def _async_wrapped(*args: Any, **kwargs: Any) -> Any:
            return await _awaited(fn(*args, **kwargs))

        _async_wrapped._tokenpak_wraps = fn  # type: ignore[attr-defined]
        return _async_wrapped

    def _sync_wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            status, body = _extract_error_payload(exc)
            typed = parse_control_plane_error(status or 0, body)
            if typed is not None:
                raise typed from exc
            raise
        if inspect.iscoroutine(result):
            return _awaited(result)  # Both packages hide their async methods in a decorator.
        hdrs = getattr(result, "headers", None)
        if isinstance(hdrs, Mapping):
            capture_headers(hdrs)
        return result

    _sync_wrapped._tokenpak_wraps = fn  # type: ignore[attr-defined]
    return _sync_wrapped


def _wrap_client_common(
    client: Any,
    *,
    base_url: Optional[str],
    path_suffix: str,
    session_id: str,
    agent_id: str,
    auth_token: Optional[str],
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]],
) -> Any:
    proxy_root = _resolve_proxy_url(base_url)
    target_base = f"{proxy_root}{path_suffix}"

    # Configure base_url on the underlying SDK client (supports anthropic, openai, duck-typed)
    if hasattr(client, "base_url"):
        try:
            client.base_url = target_base
        except Exception:
            pass
    http_client = getattr(client, "_client", None)
    if http_client is not None and hasattr(http_client, "base_url"):
        try:
            http_client.base_url = target_base
        except Exception:
            pass

    hdrs: dict[str, str] = {}
    if session_id:
        hdrs["X-TokenPak-Session"] = session_id
    if agent_id:
        hdrs["X-TokenPak-Agent"] = agent_id
    if auth_token:
        hdrs["X-TokenPak-Auth"] = auth_token
    _set_default_headers(client, hdrs)

    client.tokenpak_last_reroute = None
    client.tokenpak = TokenPakClient(
        base_url=proxy_root,
        auth_token=auth_token,
        session_id=session_id,
        agent_id=agent_id,
    )

    def _capture(resp_headers: Mapping[str, Any]) -> None:
        summary = parse_reroute_headers(resp_headers)
        if summary is not None:
            client.tokenpak_last_reroute = summary
            if on_reroute is not None and summary.should_reroute:
                on_reroute(summary)

    if hasattr(client, "request"):  # Each resource sends with it: ``parse``, ``beta``, ``batches``.
        client.request = _wrap_callable(client.request, capture_headers=_ignore)
    if _attach_response_hook(client, _capture):
        return _ignore  # The hook sees each response, also one that a method returns.
    return _capture


def wrap_anthropic(
    client: Any,
    *,
    base_url: Optional[str] = None,
    session_id: str = "",
    agent_id: str = "",
    auth_token: Optional[str] = None,
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]] = None,
) -> Any:
    """Wrap an ``anthropic.Anthropic`` or ``anthropic.AsyncAnthropic`` client for TokenPak TIP.

    A refusal has its TokenPak type in every method, also in ``beta`` and in batches.
    """
    capture = _wrap_client_common(
        client,
        base_url=base_url,
        path_suffix="",
        session_id=session_id,
        agent_id=agent_id,
        auth_token=auth_token,
        on_reroute=on_reroute,
    )
    messages = getattr(client, "messages", None)
    if messages is not None:
        if hasattr(messages, "create"):
            messages.create = _wrap_callable(messages.create, capture_headers=capture)
        if hasattr(messages, "stream"):
            messages.stream = _wrap_callable(messages.stream, capture_headers=capture)
        if hasattr(messages, "_post"):  # ``stream`` sends with it when its block starts.
            messages._post = _wrap_callable(messages._post, capture_headers=_ignore)
    return client


def wrap_openai(
    client: Any,
    *,
    base_url: Optional[str] = None,
    session_id: str = "",
    agent_id: str = "",
    auth_token: Optional[str] = None,
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]] = None,
) -> Any:
    """Wrap an ``openai.OpenAI`` or ``openai.AsyncOpenAI`` client for TokenPak TIP.

    Supports both ``chat.completions.create`` and OpenAI's ``responses.create``.
    A refusal has its TokenPak type in every method, also in ``parse`` and in ``beta``.
    """
    capture = _wrap_client_common(
        client,
        base_url=base_url,
        path_suffix="/v1",
        session_id=session_id,
        agent_id=agent_id,
        auth_token=auth_token,
        on_reroute=on_reroute,
    )
    chat = getattr(client, "chat", None)
    completions = getattr(chat, "completions", None) if chat is not None else None
    if completions is not None and hasattr(completions, "create"):
        completions.create = _wrap_callable(completions.create, capture_headers=capture)

    responses = getattr(client, "responses", None)
    if responses is not None and hasattr(responses, "create"):
        responses.create = _wrap_callable(responses.create, capture_headers=capture)
    return client


__all__ = ["wrap_anthropic", "wrap_openai"]
