# SPDX-License-Identifier: Apache-2.0
"""Drop-in wrappers for official Anthropic and OpenAI Python SDK clients.

Routes an existing ``anthropic.Anthropic`` / ``AsyncAnthropic`` or
``openai.OpenAI`` / ``AsyncOpenAI`` instance through the local TokenPak TIP
proxy (default ``http://127.0.0.1:8766``). Reusing a client replaces the
prior settings and callback. Only reconfigure it between completed requests.

    client = wrap_anthropic(anthropic.Anthropic(), session_id="auth-refactor")
    # The wrapper
    #   - routes through TokenPak with X-TokenPak-Session / X-TokenPak-Agent headers
    #   - parses X-TokenPak-Reroute* response headers onto the ``tokenpak_last_reroute`` attribute
    #   - translates HTTP 402 Spend Guard & Session Reroute blocks into typed
    #     SpendGuardBlockedError / SessionRerouteError exceptions
    #   - reuses one synchronous ``tokenpak`` control client, closed with the provider
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import MutableMapping
from functools import wraps
from typing import Any, Callable, Mapping, Optional

from tokenpak.sdk.base import TokenPakConfigError
from tokenpak.sdk.client import (
    RerouteHeaderSummary,
    SpendGuardBlockedError,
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
    return (402 if status in (402, "402") else None), body


def _translate(exc: Exception) -> None:
    status, body = _extract_error_payload(exc)
    if status != 402 or not isinstance(body, Mapping):
        return
    # The official SDKs may remove the outer error key before raising.
    error = body.get("error", body)
    if not isinstance(error, Mapping):
        return
    if error.get("type") == "tokenpak_spend_guard_pending":
        raise SpendGuardBlockedError(
            str(error.get("message") or "HTTP 402 approval pending"),
            error_type="tokenpak_spend_guard_pending",
            reason=str(error.get("reason") or ""),
            pending_id=error.get("pending_id"),
            approval_prompt=error.get("approval_prompt"),
            retryable=bool(error.get("retryable", True)),
            raw=body,
        ) from exc
    try:
        typed = parse_control_plane_error(status, body if "error" in body else {"error": body})
    except (TypeError, ValueError, OverflowError):
        # Malformed third-party payloads must preserve the provider exception.
        return
    if typed is not None:
        raise typed from exc


def _wrap_callable(
    fn: Callable[..., Any],
    *,
    capture_headers: Callable[[Mapping[str, Any]], None] | None,
) -> Callable[..., Any]:
    """Translate failures at request time, including decorated async methods."""

    def _finish(result: Any) -> Any:
        if capture_headers is not None:
            headers = getattr(result, "headers", None)
            if isinstance(headers, Mapping):
                capture_headers(headers)
        return result

    async def _await_result(pending: Any) -> Any:
        try:
            result = await pending
        except Exception as exc:
            _translate(exc)
            raise
        return _finish(result)

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def _async_wrapped(*args: Any, **kwargs: Any) -> Any:
            return await _await_result(fn(*args, **kwargs))

        return _async_wrapped

    @wraps(fn)
    def _sync_wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            _translate(exc)
            raise
        # Some provider decorators return a coroutine from a regular function.
        if inspect.isawaitable(result):
            return _await_result(result)
        return _finish(result)

    return _sync_wrapped


class _Wrapper:
    """One set of hooks and one owned control client per provider instance."""

    def __init__(self, client: Any, proxy_root: str) -> None:
        self.client = client
        http = getattr(client, "_client", None)
        self.callback: Callable[[RerouteHeaderSummary], None] | None = None
        self.overrides: list[tuple[MutableMapping[str, str], str, str, str | None]] = []
        close = getattr(client, "close", None)
        is_async = inspect.iscoroutinefunction(close) or hasattr(http, "aclose")
        # Preserve the 1.34 API even when the provider is asynchronous.
        self.control = TokenPakClient(proxy_root)
        client.tokenpak = self.control
        hooks = getattr(http, "event_hooks", None)
        self.hooks = hooks.get("response") if isinstance(hooks, dict) else None
        self.hook = self._async_hook if is_async else self._hook
        if isinstance(self.hooks, list):
            self.hooks.append(self.hook)
        if callable(close):
            self._wrap_close(close)

    def capture(self, headers: Mapping[str, Any]) -> None:
        summary = parse_reroute_headers(headers)
        self.client.tokenpak_last_reroute = summary
        if summary is not None and summary.should_reroute and self.callback is not None:
            try:
                self.callback(summary)
            except Exception:
                # An observer must not change the outcome of a provider request.
                pass

    def _hook(self, response: Any) -> None:
        self.capture(response.headers)

    async def _async_hook(self, response: Any) -> None:
        self._hook(response)

    def _restore_headers(self) -> None:
        for mapping, name, value, original in self.overrides:
            if mapping.get(name) == value:
                if original is None:
                    mapping.pop(name, None)
                else:
                    mapping[name] = original
        self.overrides.clear()

    def set_headers(self, headers: Mapping[str, str]) -> None:
        self._restore_headers()
        http = getattr(self.client, "_client", None)
        for mapping in (
            getattr(self.client, "_custom_headers", None),
            getattr(http, "headers", None),
            # Only update a persistent default mapping. Some clients build
            # a fresh dictionary on every access.
            getattr(self.client, "__dict__", {}).get("default_headers"),
        ):
            if isinstance(mapping, MutableMapping):
                for name, value in headers.items():
                    original = mapping.get(name)
                    if original != value:
                        mapping[name] = value
                        self.overrides.append((mapping, name, value, original))

    def _detach(self) -> None:
        if isinstance(self.hooks, list) and self.hook in self.hooks:
            self.hooks.remove(self.hook)
        self._restore_headers()
        self.callback = None

    def _wrap_close(self, close: Callable[..., Any]) -> None:
        if inspect.iscoroutinefunction(close):

            @wraps(close)
            async def _async_close(*args: Any, **kwargs: Any) -> Any:
                try:
                    return await close(*args, **kwargs)
                finally:
                    self._detach()
                    await asyncio.to_thread(self.control.close)

            self.client.close = _async_close
        else:

            @wraps(close)
            def _close(*args: Any, **kwargs: Any) -> Any:
                try:
                    return close(*args, **kwargs)
                finally:
                    self._detach()
                    self.control.close()

            self.client.close = _close

    def wrap(self, owner: Any, name: str) -> None:
        fn = getattr(owner, name, None)
        if callable(fn):
            # A transport hook also sees streamed responses. Do not report a
            # second event if the SDK also returns the raw response headers.
            capture = None if isinstance(self.hooks, list) else self.capture
            setattr(owner, name, _wrap_callable(fn, capture_headers=capture))


def _wrap_client_common(
    client: Any,
    *,
    base_url: Optional[str],
    path_suffix: str,
    session_id: str,
    agent_id: str,
    auth_token: Optional[str],
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]],
) -> _Wrapper | None:
    proxy_root = _resolve_proxy_url(base_url)
    if path_suffix and proxy_root.endswith(path_suffix):
        proxy_root = proxy_root[: -len(path_suffix)]
    target_base = f"{proxy_root}{path_suffix}"
    state = getattr(client, "_tokenpak_wrapper", None)
    installed = isinstance(state, _Wrapper) and state.client is client
    if not installed and (
        isinstance(getattr(client, "tokenpak", None), TokenPakClient)
        or getattr(client, "__dict__", {}).get("_tokenpak_wrapper") is not None
    ):
        raise TokenPakConfigError(
            "Use a fresh provider client before changing wrapper implementations."
        )
    http = getattr(client, "_client", None)
    if not any(hasattr(obj, "base_url") for obj in (client, http)):
        raise TokenPakConfigError("Cannot route this client: missing base_url.")
    for obj in (client, http):
        if hasattr(obj, "base_url"):
            try:
                obj.base_url = target_base
            except (AttributeError, TypeError, ValueError) as exc:
                raise TokenPakConfigError("Cannot set client base_url to the proxy.") from exc

    if not installed:
        state = _Wrapper(client, proxy_root)
        client._tokenpak_wrapper = state
    elif state.control.base_url != proxy_root:
        state.control._client.base_url = proxy_root
        state.control.base_url = proxy_root

    state.callback = on_reroute
    client.tokenpak_last_reroute = None
    state.control.last_reroute = None
    state.control.auth_token = auth_token
    state.control.session_id = session_id
    state.control.agent_id = agent_id
    headers = {
        "X-TokenPak-Session": session_id,
        "X-TokenPak-Agent": agent_id,
        "X-TokenPak-Auth": auth_token,
    }
    state.set_headers({key: value for key, value in headers.items() if value})

    if installed:
        return None
    # Both official SDKs dispatch through request(), even when entering a
    # deferred stream context. Keep high-level methods and return types intact.
    if callable(getattr(client, "request", None)):
        state.wrap(client, "request")
        return None
    return state


def wrap_anthropic(
    client: Any,
    *,
    base_url: Optional[str] = None,
    session_id: str = "",
    agent_id: str = "",
    auth_token: Optional[str] = None,
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]] = None,
) -> Any:
    """Wrap an ``anthropic.Anthropic`` or ``anthropic.AsyncAnthropic`` client for TokenPak TIP."""
    state = _wrap_client_common(
        client,
        base_url=base_url,
        path_suffix="",
        session_id=session_id,
        agent_id=agent_id,
        auth_token=auth_token,
        on_reroute=on_reroute,
    )
    if state is not None:
        messages = getattr(client, "messages", None)
        state.wrap(messages, "create")
        state.wrap(messages, "stream")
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
    """
    state = _wrap_client_common(
        client,
        base_url=base_url,
        path_suffix="/v1",
        session_id=session_id,
        agent_id=agent_id,
        auth_token=auth_token,
        on_reroute=on_reroute,
    )
    if state is not None:
        chat = getattr(client, "chat", None)
        state.wrap(getattr(chat, "completions", None), "create")
        state.wrap(getattr(client, "responses", None), "create")
    return client


__all__ = ["wrap_anthropic", "wrap_openai"]
