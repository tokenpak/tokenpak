# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.proxy.route_policy."""

from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_OPENCLAW, ROUTE_SDK
from tokenpak.proxy.route_policy import (
    ROUTE_DEFAULT,
    ROUTE_POLICIES,
    build_route_plan,
    get_policy,
    is_auth_passthrough,
    is_byte_preserved,
    is_cache_client_managed,
    is_compaction_enabled,
    platform_tag,
)


class TestGetPolicy:
    def test_claude_code_returns_policy(self):
        policy = get_policy(ROUTE_CLAUDE_CODE)
        assert isinstance(policy, dict)
        assert policy["auth"] == "passthrough"

    def test_default_and_sdk_return_normalized_policy(self):
        default_policy = get_policy(ROUTE_DEFAULT)
        sdk_policy = get_policy(ROUTE_SDK)
        assert default_policy["auth"] == "passthrough"
        assert default_policy["body"] == "full_pipeline"
        assert sdk_policy["auth"] == "passthrough"
        assert sdk_policy["body"] == "full_pipeline"
        assert sdk_policy["platform_tag"] == "sdk"

    def test_unreachable_openclaw_row_removed_with_compat_view(self):
        assert ROUTE_OPENCLAW not in ROUTE_POLICIES
        policy = get_policy(ROUTE_OPENCLAW)
        assert policy["body"] == "full_pipeline"
        assert policy["auth"] == "inject"
        assert policy["platform_tag"] == "openclaw"

    def test_unknown_route_falls_back_to_default(self):
        policy = get_policy("some-unknown-route")
        assert isinstance(policy, dict)
        assert policy["platform_tag"] == "unknown"

    def test_all_routes_have_live_keys_only(self):
        live_keys = {
            "auth",
            "body",
            "vault_injection",
            "cache_control",
            "platform_tag",
            "cache_poison_removal",
        }
        dead_keys = {"compaction", "headers", "backend", "stable_cache_stamps", "cache_cap"}
        for route, policy in ROUTE_POLICIES.items():
            assert live_keys <= set(policy.keys()), f"Route {route} missing live keys"
            assert not (dead_keys & set(policy.keys())), f"Route {route} still has dead keys"


class TestClaudeCodePolicy:
    """Verify the Claude Code route matches the byte-preservation architecture."""

    def test_body_byte_preserved(self):
        policy = get_policy(ROUTE_CLAUDE_CODE)
        assert policy["body"] == "byte_preserved"
        assert is_byte_preserved(ROUTE_CLAUDE_CODE) is True

    def test_auth_passthrough(self):
        assert is_auth_passthrough(ROUTE_CLAUDE_CODE) is True

    def test_compaction_disabled(self):
        assert is_compaction_enabled(ROUTE_CLAUDE_CODE) is False
        assert is_compaction_enabled(ROUTE_DEFAULT) is False

    def test_vault_injection_disabled(self):
        policy = get_policy(ROUTE_CLAUDE_CODE)
        assert policy["vault_injection"] == "disabled"

    def test_cache_control_client_managed(self):
        assert is_cache_client_managed(ROUTE_CLAUDE_CODE) is True

    def test_platform_tag(self):
        assert platform_tag(ROUTE_CLAUDE_CODE) == "claude-code"

    def test_build_route_plan_byte_exact_derives_policy(self):
        plan = build_route_plan(
            route=ROUTE_CLAUDE_CODE,
            provider="anthropic",
            target_url="https://api.anthropic.com/v1/messages",
            headers={"Authorization": "Bearer sk-ant-oat01-fake"},
        )
        assert plan.is_byte_exact is True
        assert plan.body_policy == "byte_exact"
        assert plan.allowed_transforms == frozenset()
        assert plan.credential_class == "subscription"
        assert plan.billing_mode == "subscription"
