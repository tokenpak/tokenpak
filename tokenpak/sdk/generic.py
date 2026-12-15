"""tokenpak.sdk.generic — Generic fallback adapter."""

from __future__ import annotations

import os
from typing import Any

try:
    import requests as _requests

    _REQUESTS_AVAILABLE = True
except ImportError:
    _REQUESTS_AVAILABLE = False

from tokenpak.sdk._provider import post_json, usage_counts
from tokenpak.sdk.base import TokenPakAdapter


class GenericAdapter(TokenPakAdapter):
    """Generic fallback adapter for unknown environments.

    Forwards requests as-is through the proxy with minimal transformation.
    """

    provider_name = "generic"

    PROXY_PATH: str = "/v1/messages"

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        timeout_s: float | None = None,
        *,
        session_id: str = "",
        agent_id: str = "",
    ) -> None:
        url = base_url or os.environ.get("ANTHROPIC_BASE_URL", "http://localhost:8766")
        key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        super().__init__(url, key, timeout_s, session_id=session_id, agent_id=agent_id)

    def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]:
        return request

    def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]:
        """Send one JSON request and capture its TIP headers."""
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        return post_json(
            self,
            _requests if _REQUESTS_AVAILABLE else None,
            self.PROXY_PATH,
            prepared_request,
            headers,
        )

    def parse_response(self, response: dict[str, Any]) -> dict[str, Any]:
        return response

    def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]:
        """Count input and output separately from cached or newly written context."""
        return usage_counts(response)


__all__ = ["GenericAdapter"]
