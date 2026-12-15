"""
TokenPak OpenAI SDK Adapter

Routes OpenAI ``chat.completions.create`` requests through the TokenPak proxy.
Preserves the full OpenAI Chat Completions API shape on both request and response.

Request format handled:
  {
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "..."}],
    "max_tokens": 4096,     # optional
    "tools": [...],         # optional
    ...
  }

Also handles the legacy ``functions`` key (auto-promoted to ``tools``).

Token extraction
----------------
  ``usage.prompt_tokens``  → ``input_tokens``
  ``usage.completion_tokens`` → ``output_tokens``
  ``usage.prompt_tokens_details.cached_tokens`` → ``cache_read``

Error handling
--------------
- 401/403 → TokenPakAuthError
- 402 → SpendGuardBlockedError / SessionRerouteError (subclasses of TokenPakAdapterError)
- timeout → TokenPakTimeoutError
- ``error`` block in response → TokenPakAdapterError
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

_REQUIRED_FIELDS = frozenset({"model", "messages"})


class OpenAIAdapter(TokenPakAdapter):
    """TokenPak adapter for the OpenAI Chat Completions API.

    Usage
    -----
    >>> adapter = OpenAIAdapter(
    ...     base_url="http://127.0.0.1:8766",
    ...     api_key="sk-...",
    ... )
    >>> response = adapter.call({
    ...     "model": "gpt-4o",
    ...     "messages": [{"role": "user", "content": "Hello"}],
    ... })
    >>> tokens = adapter.extract_tokens(response)
    """

    provider_name: str = "openai"

    PROXY_PATH: str = "/v1/chat/completions"
    RESPONSES_PROXY_PATH: str = "/v1/responses"

    # ── prepare_request ───────────────────────────────────────────────────

    def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalise an OpenAI request.

        - Validates required fields and message structure
        - Promotes legacy ``functions`` → ``tools``
        - Adds ``stream: false`` default
        """
        missing = _REQUIRED_FIELDS - request.keys()
        if missing:
            raise TokenPakConfigError(
                f"OpenAIAdapter.prepare_request: missing required fields: {sorted(missing)}"
            )

        validate_options(request)
        messages = request.get("messages")
        if not isinstance(messages, list) or not messages:
            raise TokenPakConfigError(
                "OpenAIAdapter.prepare_request: 'messages' must be a non-empty list."
            )

        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise TokenPakConfigError(
                    f"OpenAIAdapter.prepare_request: messages[{i}] must be a dict."
                )
            if "role" not in msg:
                raise TokenPakConfigError(
                    f"OpenAIAdapter.prepare_request: messages[{i}] must have 'role'."
                )

        prepared = dict(request)

        # Promote legacy functions → tools
        if "functions" in prepared and "tools" not in prepared:
            prepared["tools"] = [
                {"type": "function", "function": fn} for fn in prepared.pop("functions")
            ]
        elif "functions" in prepared:
            prepared.pop("functions")  # tools already present, discard duplicate

        prepared.setdefault("stream", False)

        self.logger.debug(
            "prepare_request model=%s messages=%d",
            prepared.get("model"),
            len(messages),
        )
        return prepared

    # ── send ──────────────────────────────────────────────────────────────

    def _post_json(self, path: str, payload: dict[str, Any], *, op_name: str) -> dict[str, Any]:
        return post_json(
            self,
            _requests if _REQUESTS_AVAILABLE else None,
            path,
            payload,
            {"Authorization": f"Bearer {self.api_key}"},
            op_name,
        )

    def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]:
        """POST to ``{base_url}/v1/chat/completions`` through the proxy."""
        return self._post_json(self.PROXY_PATH, prepared_request, op_name="send")

    def prepare_responses_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalise an OpenAI Responses API (``/v1/responses``) payload."""
        if "model" not in request or "input" not in request:
            missing = sorted({"model", "input"} - set(request.keys()))
            raise TokenPakConfigError(
                f"OpenAIAdapter.prepare_responses_request: missing required fields: {missing}"
            )
        validate_options(request)
        prepared = dict(request)
        prepared.setdefault("stream", False)
        return prepared

    def send_responses(self, prepared_request: dict[str, Any]) -> dict[str, Any]:
        """POST to ``{base_url}/v1/responses`` through the proxy."""
        return self._post_json(
            self.RESPONSES_PROXY_PATH, prepared_request, op_name="send_responses"
        )

    def call_responses(self, request: dict[str, Any]) -> dict[str, Any]:
        """Full pipeline for OpenAI's Responses API (``/v1/responses``)."""
        prepared = self.prepare_responses_request(request)
        raw_response = self.send_responses(prepared)
        error = raw_response.get("error")
        if error:
            if isinstance(error, dict):
                msg = error.get("message", str(error))
                err_type = error.get("type", "unknown")
            else:
                msg, err_type = str(error), "unknown"
            raise TokenPakAdapterError(
                f"OpenAIAdapter.call_responses: provider error [{err_type}]: {msg}",
                raw=raw_response,
            )
        return raw_response

    # ── parse_response ────────────────────────────────────────────────────

    def parse_response(self, response: dict[str, Any]) -> dict[str, Any]:
        """Validate proxy response and surface provider errors."""
        error = response.get("error")
        if error:
            if isinstance(error, dict):
                msg = error.get("message", str(error))
                err_type = error.get("type", "unknown")
            else:
                msg, err_type = str(error), "unknown"
            raise TokenPakAdapterError(
                f"OpenAIAdapter.parse_response: provider error [{err_type}]: {msg}",
                raw=response,
            )

        if "choices" not in response:
            self.logger.warning(
                "parse_response: response missing 'choices' key — may be malformed: %s",
                list(response.keys()),
            )

        return response

    # ── extract_tokens ────────────────────────────────────────────────────

    def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]:
        """Count input and output separately from cached or newly written context."""
        return usage_counts(response, openai=True)


__all__ = [
    "OpenAIAdapter",
    "TokenPakAdapter",
    "TokenPakAdapterError",
    "TokenPakAuthError",
    "TokenPakConfigError",
    "TokenPakTimeoutError",
]
