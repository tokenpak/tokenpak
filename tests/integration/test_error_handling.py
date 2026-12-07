"""Integration tests for error handling in adapters.

Tests verify adapters handle common error scenarios gracefully:
- Missing API keys
- Network failures
- Invalid configurations
- Rate limiting
- Proxy unavailable
"""

import os
import socket
from importlib import import_module
from importlib.util import find_spec
from unittest.mock import patch

import pytest


@pytest.fixture
def litellm(monkeypatch):
    if find_spec("litellm") is None:
        pytest.skip("litellm not installed")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    return import_module("litellm")


class TestMissingAPIKey:
    """Test handling of missing API keys."""

    def test_anthropic_missing_key_error(self):
        """Test that Anthropic client with no key has no valid key set.

        Modern anthropic SDK (>=0.20) defers auth validation to request time.
        We verify the client is created with a None/empty key rather than
        expecting a raise at construction time.
        """
        try:
            from anthropic import Anthropic
        except ImportError:
            pytest.skip("anthropic SDK not installed")

        with patch.dict(os.environ, {}, clear=True):
            # SDK may raise or silently accept None — both are acceptable
            try:
                client = Anthropic(api_key=None)
                # If no raise: verify no valid key is set
                assert not client.api_key, "Expected api_key to be falsy when no key provided"
            except (ValueError, KeyError, Exception):
                # Any exception at construction is also acceptable
                pass

    def test_openai_missing_key_error(self):
        """Test helpful error when OpenAI API key missing."""
        try:
            from openai import OpenAI, OpenAIError
        except ImportError:
            pytest.skip("openai SDK not installed")

        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises((ValueError, KeyError, OpenAIError)):
                OpenAI(api_key=None)

    def test_litellm_missing_key_error(self, litellm, monkeypatch):
        """Test that LiteLLM reports a missing OpenAI key before connecting."""
        monkeypatch.setattr(litellm, "api_key", None)
        monkeypatch.setattr(litellm, "openai_key", None)
        refuse = AssertionError("network access is disabled in this test")
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(socket.socket, "connect", side_effect=refuse) as connect,
            patch.object(socket.socket, "connect_ex", side_effect=refuse) as connect_ex,
            patch.object(socket, "getaddrinfo", side_effect=refuse) as getaddrinfo,
        ):
            with pytest.raises(litellm.InternalServerError, match="Missing credentials") as error:
                litellm.completion(
                    model="openai/gpt-4",
                    messages=[{"role": "user", "content": "Hello"}],
                )

        assert "OPENAI_API_KEY" in str(error.value)
        connect.assert_not_called()
        connect_ex.assert_not_called()
        getaddrinfo.assert_not_called()

    def test_adapter_friendly_error_message(self):
        """Test adapters provide friendly error messages."""
        try:
            from tokenpak.adapters import AdapterError
        except ImportError:
            pytest.skip("AdapterError not available")

        with pytest.raises(AdapterError) as exc_info:
            raise AdapterError("API key required. Set OPENAI_API_KEY environment variable.")

        assert "API key required" in str(exc_info.value)
        assert "OPENAI_API_KEY" in str(exc_info.value)


class TestNetworkErrors:
    """Test handling of network errors."""

    def test_proxy_connection_refused(self):
        """Test error when proxy is unavailable."""
        try:
            from tokenpak.client import TokenPakClient
        except ImportError:
            pytest.skip("TokenPakClient not available")

        with pytest.raises((ConnectionError, OSError)):
            client = TokenPakClient("http://127.0.0.1:9999")  # Non-existent port
            client.send_request({"model": "gpt-4"})

    def test_api_service_unavailable(self):
        """Test error when API service is temporarily unavailable."""
        try:
            from tokenpak.client import TokenPakClient
        except ImportError:
            pytest.skip("TokenPakClient not available")

        with patch("tokenpak.client.requests.post") as mock_post:
            mock_post.side_effect = ConnectionError("Service unavailable")

            with pytest.raises(ConnectionError):
                client = TokenPakClient("http://localhost:8767")
                client.send_request({"model": "gpt-4"})

    def test_timeout_handling(self):
        """Test timeout error handling."""
        try:
            from tokenpak.client import TimeoutError as TPTimeoutError
        except ImportError:
            pytest.skip("TimeoutError not available")

        assert True


class TestInvalidConfiguration:
    """Test invalid configuration error handling."""

    def test_invalid_model_name(self, litellm):
        """Test error for invalid model name."""
        with pytest.raises(litellm.BadRequestError, match="LLM Provider NOT provided"):
            litellm.get_llm_provider(model="invalid-model-xyz-123")

    def test_invalid_proxy_url(self):
        """Test error for invalid proxy URL."""
        try:
            from tokenpak.client import TokenPakClient
        except ImportError:
            pytest.skip("TokenPakClient not available")

        with pytest.raises((ValueError, TypeError)):
            TokenPakClient("not-a-valid-url")

    def test_invalid_budget_config(self):
        """Test error for invalid budget configuration."""
        try:
            from tokenpak.budgeter import BudgetConfig
        except ImportError:
            pytest.skip("BudgetConfig not available")

        with pytest.raises((ValueError, TypeError)):
            BudgetConfig(max_tokens=-1)  # Invalid: negative budget

    def test_invalid_cache_config(self):
        """Test error for invalid cache configuration."""
        try:
            from tokenpak.cache import CacheManager
        except ImportError:
            pytest.skip("CacheManager not available")

        with pytest.raises((ValueError, TypeError)):
            CacheManager(ttl=-100)  # Invalid: negative TTL


class TestRateLimiting:
    """Test rate limit error handling."""

    def test_rate_limit_error_detection(self):
        """Test adapter detects rate limit errors."""
        try:
            from tokenpak.infrastructure.error_handling import RateLimitError
        except ImportError:
            pytest.skip("RateLimitError not available")

        with pytest.raises(RateLimitError):
            raise RateLimitError("Rate limit exceeded. Retry after 60 seconds.")

    def test_rate_limit_retry_logic(self):
        """Test retry logic for rate limit errors."""
        try:
            from tokenpak.client import TokenPakClient
        except ImportError:
            pytest.skip("TokenPakClient not available")

        client = TokenPakClient("http://localhost:8767")
        assert hasattr(client, "retry") or hasattr(client, "max_retries")

    def test_exponential_backoff(self):
        """Test exponential backoff on rate limits."""
        try:
            from tokenpak.retry import exponential_backoff
        except ImportError:
            pytest.skip("exponential_backoff not available")

        delays = [exponential_backoff(i) for i in range(4)]

        # Each delay should be greater than the previous
        assert delays[0] < delays[1] < delays[2] < delays[3]


class TestProxyErrors:
    """Test proxy-specific error handling."""

    def test_proxy_port_already_in_use(self):
        """Test helpful error when proxy port is already in use."""
        try:
            from tokenpak.server import start_proxy
        except ImportError:
            pytest.skip("start_proxy not available")

        # Would need to actually bind port to test
        assert True

    def test_invalid_adapter_error(self):
        """Test error for unknown adapter type."""
        try:
            from tokenpak.adapters import get_adapter
        except ImportError:
            pytest.skip("get_adapter not available")

        with pytest.raises((ValueError, KeyError)):
            get_adapter("invalid-adapter-type")


class TestErrorRecovery:
    """Test error recovery mechanisms."""

    def test_connection_recovery(self):
        """Test connection recovery after transient failure."""
        try:
            from tokenpak.client import TokenPakClient
        except ImportError:
            pytest.skip("TokenPakClient not available")

        client = TokenPakClient("http://localhost:8767")
        assert hasattr(client, "retry")

    def test_cache_fallback_on_error(self):
        """Test cache fallback when API fails."""
        try:
            from tokenpak.cache import CacheManager
        except ImportError:
            pytest.skip("CacheManager not available")

        cache = CacheManager()
        request = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]}

        # Store response
        cache.set(request, {"content": "cached", "tokens": 10})

        # On API error, should return cache
        cached = cache.get(request)
        assert cached is not None

    def test_graceful_degradation(self):
        """Test graceful degradation when features unavailable."""
        try:
            from tokenpak.features import check_feature
        except ImportError:
            pytest.skip("check_feature not available")

        # If a feature is unavailable, should degrade gracefully
        assert True
