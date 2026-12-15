# SPDX-License-Identifier: Apache-2.0
"""Shared request, response and usage handling for synchronous provider adapters."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk.base import (
    TokenPakAdapter,
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
)
from tokenpak.sdk.client import parse_control_plane_error, parse_reroute_headers


def validate_model(model: Any) -> None:
    try:
        check_text(model, "model")
    except ValueError as exc:
        raise TokenPakConfigError(str(exc)) from exc
    if not model.strip():
        raise TokenPakConfigError("model must be non-empty.")


def validate_options(request: dict[str, Any]) -> None:
    validate_model(request.get("model"))
    for field in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        if field in request:
            try:
                check_count(request[field], field)
            except ValueError as exc:
                raise TokenPakConfigError(str(exc)) from exc
            if not request[field]:
                raise TokenPakConfigError(f"{field} must be positive.")


def post_json(
    adapter: TokenPakAdapter,
    transport: Any,
    path: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    operation: str = "send",
) -> dict[str, Any]:
    """Send exactly once, retaining correlation data only for this attempt."""
    adapter.last_request_id = None
    adapter.last_reroute = None
    name = f"{type(adapter).__name__}.{operation}"
    if transport is None:
        raise TokenPakAdapterError(f"{name} requires requests. Install with pip install requests.")
    if payload.get("stream", False) is not False:
        raise TokenPakConfigError(
            "The JSON adapter requires stream=False. For streaming, use wrap_openai or wrap_anthropic."
        )
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        # Identify bad nested fields without walking valid payloads twice.
        from tokenpak.sdk.base import _invalid_json_path

        field = _invalid_json_path(payload)
        raise TokenPakConfigError(f"{field} must be valid UTF-8 JSON.") from exc

    try:
        response = transport.post(
            f"{adapter.base_url}{path}",
            headers={
                "Content-Type": "application/json",
                **headers,
                **adapter._tip_request_headers(),
            },
            data=data,
            timeout=adapter.timeout_s,
        )
    except transport.exceptions.Timeout as exc:
        raise TokenPakTimeoutError(f"{name} timed out after {adapter.timeout_s}s.") from exc
    except transport.exceptions.RequestException as exc:
        raise TokenPakAdapterError(f"{name} HTTP transport error: {exc}") from exc

    response_headers = getattr(response, "headers", None) or {}
    if isinstance(response_headers, Mapping):
        adapter.last_reroute = parse_reroute_headers(response_headers)
        for key, value in response_headers.items():
            if str(key).lower() == "x-tokenpak-request-id" and value:
                adapter.last_request_id = str(value)
                break

    status = response.status_code
    if status in (401, 403):
        raise TokenPakAuthError(
            f"{name} authentication failed (HTTP {status}).", status_code=status
        )
    if not response.ok:
        try:
            raw = response.json()
        except ValueError:
            raw = response.text
        typed = parse_control_plane_error(status, raw)
        if typed is not None:
            raise typed
        raise TokenPakAdapterError(f"{name} returned HTTP {status}.", status_code=status, raw=raw)
    try:
        body = response.json()
    except ValueError as exc:
        raise TokenPakAdapterError(f"{name} response body is not valid JSON.") from exc
    if not isinstance(body, dict):
        raise TokenPakAdapterError(f"{name} response must be a JSON object.", raw=body)
    return body


def usage_counts(response: dict[str, Any], *, openai: bool = False) -> dict[str, int]:
    """Keep missing usage compatible with partial responses. Reject invalid counts."""
    usage = response.get("usage")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        raise TokenPakAdapterError("usage must be an object.")

    def read(source: dict[str, Any], field: str) -> int:
        value = source.get(field, 0)
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
            value = int(value)
        try:
            check_count(value, field)
        except ValueError as exc:
            raise TokenPakAdapterError(f"Invalid usage.{exc}") from exc
        return int(value)

    inputs = read(usage, "prompt_tokens" if openai and "prompt_tokens" in usage else "input_tokens")
    outputs = read(
        usage, "completion_tokens" if openai and "completion_tokens" in usage else "output_tokens"
    )
    if openai:
        details = usage.get("prompt_tokens_details")
        if details is None:
            details = usage.get("input_tokens_details")
        if details is not None and not isinstance(details, dict):
            raise TokenPakAdapterError("usage token details must be an object.")
        cached = read(details or {}, "cached_tokens")
        created = 0
    else:
        cached = read(usage, "cache_read_input_tokens")
        created = read(usage, "cache_creation_input_tokens")
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "cache_read": cached,
        "cache_write": created,
        "total": inputs + outputs,
    }
