"""Integration tests for TokenPak caching behavior.

Tests verify the implemented cache behavior:
- Cache hits and misses
- Cache invalidation
"""

import pytest

from tokenpak.cache import CacheManager, canonicalize

pytestmark = pytest.mark.integration


class TestCacheHitDetection:
    """Test cache hit detection."""

    def test_identical_requests_hit_cache(self):
        """Verify identical requests are detected as cache hits."""
        cache = CacheManager()

        request1 = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hello"}]}
        request2 = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hello"}]}

        # First request should miss
        result1 = cache.get(request1)
        assert result1 is None

        # Store it
        response = {"content": "Hi there", "tokens": 10}
        cache.set(request1, response)

        # Identical request should hit
        result2 = cache.get(request2)
        assert result2 == response

    def test_similar_requests_miss_cache(self):
        """Verify similar but different requests miss cache."""
        cache = CacheManager()

        request1 = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hello"}]}
        request2 = {
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "Hello there"}],  # Different!
        }

        cache.set(request1, {"content": "response", "tokens": 10})

        # Different content should miss
        result = cache.get(request2)
        assert result is None

    def test_cache_payload_canonicalization(self):
        """Test stable-prefix payload normalization is independent of key order."""
        req1 = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]}
        req2 = {"messages": [{"content": "Hi", "role": "user"}], "model": "gpt-4"}

        key1 = canonicalize(req1)
        key2 = canonicalize(req2)

        assert key1 == key2


class TestCacheInvalidation:
    """Test cache invalidation behavior."""

    def test_cache_manual_invalidation(self):
        """Test manual cache invalidation."""
        cache = CacheManager()
        request = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]}

        cache.set(request, {"content": "response", "tokens": 10})
        assert cache.get(request) is not None

        # Clear cache
        cache.clear()
        assert cache.get(request) is None
