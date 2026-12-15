"""
TokenPak Anthropic SDK Adapter

Routes Anthropic ``messages.create`` requests through the TokenPak proxy.
Preserves the full Anthropic Messages API shape on both request and response
so callers require zero code changes beyond swapping in this adapter.

Request format handled:
  {
    "model": "claude-3-5-sonnet-20241022",
    "max_tokens": 4096,
    "system": "...",
    "messages": [{"role": "user", "content": "..."}],
    ...
  }

Token extraction
----------------
Anthropic reports exact usage in every non-streaming response:
  ``usage.input_tokens``, ``usage.output_tokens``,
  ``usage.cache_read_input_tokens``, ``usage.cache_creation_input_tokens``

Error handling
--------------
- 401/403 → TokenPakAuthError
- 402 → SpendGuardBlockedError / SessionRerouteError (subclasses of TokenPakAdapterError)
- timeout → TokenPakTimeoutError
- provider error block in response → TokenPakAdapterError
"""

from __future__ import annotations

from typing import Any

try:
    import requests as _requests

    _REQUESTS_AVAILABLE = True
except ImportError:
    _REQUESTS_AVAILABLE = False

from tokenpak.sdk._provider import post_json, usage_counts, validate_options
from tokenpak.sdk.base import (
    TokenPakAdapter,
    TokenPakAdapterError,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
)

_REQUIRED_FIELDS = frozenset({"model", "messages", "max_tokens"})


class AnthropicAdapter(TokenPakAdapter):
    """TokenPak adapter for the Anthropic Messages API.

    Usage
    -----
    >>> adapter = AnthropicAdapter(
    ...     base_url="http://127.0.0.1:8766",
    ...     api_key="sk-ant-...",
    ... )
    >>> response = adapter.call({
    ...     "model": "claude-3-5-sonnet-20241022",
    ...     "max_tokens": 1024,
    ...     "messages": [{"role": "user", "content": "Hello"}],
    ... })
    >>> tokens = adapter.extract_tokens(response)
    """

    provider_name: str = "anthropic"

    PROXY_PATH: str = "/v1/messages"
    ANTHROPIC_VERSION: str = "2023-06-01"

    # ── prepare_request ───────────────────────────────────────────────────

    def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalise an Anthropic request.

        Validation:
        - ``model``, ``messages``, ``max_tokens`` must be present
        - ``messages`` must be a non-empty list
        - Each message must have ``role`` (str) and ``content`` (str | list)

        Normalisation:
        - Strips unknown top-level keys that would be rejected by the proxy
          (conservative: passes through everything; proxy decides)
        - Adds ``stream: false`` default if not specified
        """
        missing = _REQUIRED_FIELDS - request.keys()
        if missing:
            raise TokenPakConfigError(
                f"AnthropicAdapter.prepare_request: missing required fields: {sorted(missing)}"
            )

        validate_options(request)
        messages = request.get("messages")
        if not isinstance(messages, list) or not messages:
            raise TokenPakConfigError(
                "AnthropicAdapter.prepare_request: 'messages' must be a non-empty list."
            )

        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise TokenPakConfigError(
                    f"AnthropicAdapter.prepare_request: messages[{i}] must be a dict."
                )
            if "role" not in msg or "content" not in msg:
                raise TokenPakConfigError(
                    f"AnthropicAdapter.prepare_request: messages[{i}] must have 'role' and 'content'."
                )

        prepared = dict(request)
        prepared.setdefault("stream", False)

        self.logger.debug(
            "prepare_request model=%s messages=%d",
            prepared.get("model"),
            len(messages),
        )
        return prepared

    # ── send ──────────────────────────────────────────────────────────────

    def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]:
        """Send one JSON request and capture its TIP headers."""
        headers = {"x-api-key": self.api_key, "anthropic-version": self.ANTHROPIC_VERSION}
        return post_json(
            self,
            _requests if _REQUESTS_AVAILABLE else None,
            self.PROXY_PATH,
            prepared_request,
            headers,
        )

    def parse_response(self, response: dict[str, Any]) -> dict[str, Any]:
        """Validate proxy response and surface provider errors.

        Returns the response unchanged if valid; raises ``TokenPakAdapterError``
        when the response contains an Anthropic error block.
        """
        error = response.get("error")
        if error:
            if isinstance(error, dict):
                msg = error.get("message", str(error))
                err_type = error.get("type", "unknown")
            else:
                msg, err_type = str(error), "unknown"
            raise TokenPakAdapterError(
                f"AnthropicAdapter.parse_response: provider error [{err_type}]: {msg}",
                raw=response,
            )

        if "content" not in response and "type" not in response:
            self.logger.warning(
                "parse_response: response missing 'content' and 'type' — may be malformed: %s",
                list(response.keys()),
            )

        return response

    # ── extract_tokens ────────────────────────────────────────────────────

    def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]:
        """Count input and output separately from cached or newly written context."""
        return usage_counts(response)


__all__ = [
    "AnthropicAdapter",
    "TokenPakAdapter",
    "TokenPakAdapterError",
    "TokenPakAuthError",
    "TokenPakConfigError",
    "TokenPakTimeoutError",
]
