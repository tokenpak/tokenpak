# SPDX-License-Identifier: Apache-2.0
"""Credential-to-vendor isolation regression matrix (PR-0.1)."""

from __future__ import annotations

import pytest

from tokenpak.proxy.creds_injection import _client_has_credentials
from tokenpak.proxy.router import ProviderRouter, _is_codex_oauth_authorization
from tokenpak.proxy.url_credentials import (
    credential_vendor_hint,
    credential_vendor_mismatch,
    is_placeholder_credential,
)

# Synthetic, clearly non-live test strings matching vendor prefix shapes only.
_ANTHROPIC_KEY = "sk-ant-api03-example-not-real-0000"
_ANTHROPIC_OAUTH = "sk-ant-oat01-example-not-real-0000"
_OPENAI_PROJ_KEY = "sk-proj-example-not-real-000000"
_GOOGLE_KEY = "AIzaSyExampleNotRealGoogleKey12345"
_XAI_KEY = "xai-example-not-real-key"
_GROQ_KEY = "gsk_example_not_real_key"
_OPENROUTER_KEY = "sk-or-v1-example-not-real-key"


class TestCodexOAuthHeuristicIsolation:
    """Non-Codex credentials must never be routed to chatgpt.com."""

    @pytest.mark.parametrize(
        "token",
        [
            "placeholder",
            "custom-local",
            "tokenpak",
            "none",
            "null",
            _GOOGLE_KEY,
            _XAI_KEY,
            _GROQ_KEY,
            _OPENROUTER_KEY,
            _ANTHROPIC_KEY,
            _OPENAI_PROJ_KEY,
        ],
    )
    def test_non_codex_bearers_are_not_classified_as_codex_oauth(self, token: str) -> None:
        headers = {"Authorization": f"Bearer {token}"}
        assert _is_codex_oauth_authorization(headers) is False

    def test_proxy_auth_token_is_not_classified_as_codex_oauth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "local-gateway-secret-token")
        headers = {"Authorization": "Bearer local-gateway-secret-token"}
        assert _is_codex_oauth_authorization(headers) is False
        route = ProviderRouter().route("/v1/responses", headers)
        assert route.provider == "openai"
        assert route.full_url == "https://api.openai.com/v1/responses"

    @pytest.mark.parametrize(
        "extra_header",
        [
            {"x-api-key": "test-key"},
            {"anthropic-version": "2023-06-01"},
            {"x-goog-api-key": "test-key"},
        ],
    )
    def test_other_vendor_headers_prevent_codex_classification(
        self, extra_header: dict[str, str]
    ) -> None:
        headers = {"Authorization": "Bearer oauth-session-token", **extra_header}
        assert _is_codex_oauth_authorization(headers) is False

    def test_real_codex_oauth_bearer_still_routes_to_chatgpt(self) -> None:
        headers = {"Authorization": "Bearer oauth-session-token"}
        assert _is_codex_oauth_authorization(headers) is True
        route = ProviderRouter().route("/v1/responses", headers)
        assert route.provider == "openai-codex"
        assert route.full_url == "https://chatgpt.com/backend-api/codex/responses"

    def test_placeholder_bearer_on_responses_stays_off_chatgpt(self) -> None:
        for sentinel in ("placeholder", "custom-local", "tokenpak"):
            route = ProviderRouter().route("/v1/responses", {"Authorization": f"Bearer {sentinel}"})
            assert route.provider == "openai"
            assert "chatgpt.com" not in route.full_url


class TestCrossVendorCredentialRefusal:
    """Known vendor credentials must never be routed to a different vendor."""

    @pytest.mark.parametrize(
        ("path", "headers", "expected_vendor", "expected_target"),
        [
            (
                "/v1/chat/completions",
                {"Authorization": f"Bearer {_ANTHROPIC_KEY}"},
                "anthropic",
                "openai",
            ),
            (
                "/v1/responses",
                {"Authorization": f"Bearer {_ANTHROPIC_OAUTH}"},
                "anthropic",
                "openai",
            ),
            (
                "/v1/responses",
                {"Authorization": f"Bearer {_GOOGLE_KEY}"},
                "google",
                "openai",
            ),
            (
                "/v1/chat/completions",
                {"Authorization": f"Bearer {_XAI_KEY}"},
                "xai",
                "openai",
            ),
            (
                "/v1/chat/completions",
                {"Authorization": f"Bearer {_GROQ_KEY}"},
                "groq",
                "openai",
            ),
            (
                "/v1/chat/completions",
                {"Authorization": f"Bearer {_OPENROUTER_KEY}"},
                "openrouter",
                "openai",
            ),
            (
                "/v1/messages",
                {"Authorization": f"Bearer {_OPENAI_PROJ_KEY}"},
                "openai",
                "anthropic",
            ),
            (
                "/v1/messages",
                {"x-api-key": _GOOGLE_KEY},
                "google",
                "anthropic",
            ),
            (
                "/v1beta/models/gemini-2.5-pro:generateContent",
                {"x-api-key": _ANTHROPIC_KEY},
                "anthropic",
                "google",
            ),
            (
                "https://api.openai.com/v1/chat/completions",
                {"Authorization": f"Bearer {_ANTHROPIC_KEY}"},
                "anthropic",
                "openai",
            ),
            (
                "/codex/responses",
                {"Authorization": f"Bearer {_OPENAI_PROJ_KEY}"},
                "openai",
                "openai-codex",
            ),
        ],
    )
    def test_router_refuses_wrong_vendor_credentials_without_leaking_key(
        self,
        path: str,
        headers: dict[str, str],
        expected_vendor: str,
        expected_target: str,
    ) -> None:
        router = ProviderRouter()
        with pytest.raises(ValueError) as exc_info:
            router.route(path, headers)
        msg = str(exc_info.value)
        assert expected_vendor in msg
        assert expected_target in msg
        # Credential text must never appear in the error message.
        for raw in headers.values():
            token = raw.split()[-1]
            assert token not in msg

    def test_models_listing_routes_anthropic_and_google_bearers_to_owning_vendor(self) -> None:
        router = ProviderRouter()
        anth = router.route("/v1/models", {"Authorization": f"Bearer {_ANTHROPIC_KEY}"})
        assert anth.provider == "anthropic"
        assert anth.full_url == "https://api.anthropic.com/v1/models"

        goog = router.route("/v1/models", {"Authorization": f"Bearer {_GOOGLE_KEY}"})
        assert goog.provider == "google"
        assert goog.full_url == "https://generativelanguage.googleapis.com/v1/models"

    def test_matching_vendor_credentials_and_custom_providers_are_allowed(self) -> None:
        router = ProviderRouter(
            custom_urls={"custom-openrouter": "https://openrouter.ai/api/v1"},
            custom_hosts={"https://openrouter.ai/api/v1": "custom-openrouter"},
        )
        assert router.route("/v1/messages", {"x-api-key": _ANTHROPIC_KEY}).provider == "anthropic"
        assert (
            router.route(
                "/v1/chat/completions", {"Authorization": f"Bearer {_OPENAI_PROJ_KEY}"}
            ).provider
            == "openai"
        )
        assert (
            router.route(
                "/v1beta/models/gemini-2.5-pro:generateContent",
                {"x-goog-api-key": _GOOGLE_KEY},
            ).provider
            == "google"
        )
        custom = router.route(
            "https://openrouter.ai/api/v1/chat/completions",
            {"Authorization": f"Bearer {_OPENROUTER_KEY}"},
        )
        assert custom.provider == "custom-openrouter"
        assert (
            credential_vendor_mismatch(
                {"Authorization": f"Bearer {_OPENROUTER_KEY}"}, "custom-openrouter"
            )
            is None
        )


class TestPlaceholderCredentialDetection:
    """Placeholder bearers must be treated as absent by creds_injection."""

    @pytest.mark.parametrize(
        "header_value",
        [
            "placeholder",
            "custom-local",
            "tokenpak",
            "Bearer placeholder",
            "Bearer custom-local",
            "Bearer tokenpak",
            "Bearer none",
            "Bearer null",
            "Bearer ",
            "",
        ],
    )
    def test_placeholder_headers_report_no_client_credentials(self, header_value: str) -> None:
        assert is_placeholder_credential(header_value) is True
        assert _client_has_credentials({"Authorization": header_value}) is False

    def test_real_credentials_report_present(self) -> None:
        assert is_placeholder_credential(f"Bearer {_OPENAI_PROJ_KEY}") is False
        assert _client_has_credentials({"Authorization": f"Bearer {_OPENAI_PROJ_KEY}"}) is True
        assert _client_has_credentials({"x-api-key": _ANTHROPIC_KEY}) is True
        assert credential_vendor_hint(_ANTHROPIC_KEY) == "anthropic"
        assert credential_vendor_hint(_GOOGLE_KEY) == "google"
        assert credential_vendor_hint("test-token") == ""
