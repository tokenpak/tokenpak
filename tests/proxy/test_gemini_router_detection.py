# SPDX-License-Identifier: Apache-2.0
"""Verify ProviderRouter routes all Gemini CLI request shapes to Google upstream."""

from __future__ import annotations

import pytest

from tokenpak.proxy.router import ProviderRouter


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/v1beta/models/gemini-2.5-pro:generateContent", {}),
        ("/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse", {}),
        ("/v1beta/models/gemini-2.5-flash:countTokens", {}),
        ("/v1beta/models/gemini-embedding-001:embedContent", {}),
        ("/v1beta/models/gemini-2.5-pro", {}),
        ("/v1/models/gemini-2.5-pro:streamGenerateContent", {}),
        ("/v1/models/gemini-2.5-flash:countTokens", {}),
        ("/v1/models/gemini-embedding-001:embedContent", {}),
        ("/v1beta/cachedContents", {"x-goog-api-key": "test-key"}),
    ],
)
def test_gemini_cli_endpoints_route_to_google(path, headers):
    router = ProviderRouter()
    result = router.route(path, headers)
    assert result.provider == "google"
    assert result.base_url == "https://generativelanguage.googleapis.com"
    assert result.full_url == f"https://generativelanguage.googleapis.com{path}"
