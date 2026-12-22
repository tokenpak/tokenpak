# SPDX-License-Identifier: Apache-2.0
"""Verify PR-4.1 minor-safe deprecations, lossless Pak mappings, and contract builder convergence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys

import pytest

from tokenpak.plugins.base import CompressorPlugin
from tokenpak.plugins.registry import PluginRegistry
from tokenpak.protocol.capabilities import TPK_CACHE_PROXY_MANAGED
from tokenpak.protocol.pak import (
    Pak,
    PakAuthority,
    PakConfidence,
    PakPrivacy,
    PakPrivacyClass,
    PakRetention,
    PakRetentionPolicy,
    PakScope,
    PakSource,
    PakSourceType,
    PakStatus,
    PakSubtype,
)
from tokenpak.protocol.pak_mappings import (
    pak_from_file_dict,
    pak_from_reroute_dict,
    pak_to_file_dict,
    pak_to_reroute_dict,
)
from tokenpak.services.optimization.contract_builder import (
    _LocalOptimizationContract,
    build_contract,
    build_protocol_contract,
)


class _DummyPlugin(CompressorPlugin):
    name = "pr41_dummy_test_plugin"

    def compress(self, text: str, **kwargs):
        return text


def test_importing_deprecated_modules_emits_no_deprecation_warning():
    """Run in a fresh Python interpreter with -W error::DeprecationWarning."""
    code = (
        "import importlib\n"
        "for mod in (\n"
        "    'tokenpak.core.extensions',\n"
        "    'tokenpak.core.registry.claude_code',\n"
        "    'tokenpak.plugins.registry',\n"
        "    'tokenpak.proxy.server_async',\n"
        "    'tokenpak.protocol.pak_mappings',\n"
        "):\n"
        "    importlib.import_module(mod)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"Unexpected import warning/error:\n{proc.stderr}"


def test_core_extensions_and_claude_code_register_warn_at_caller():
    from tokenpak.core import extensions
    from tokenpak.core.registry import claude_code

    with pytest.warns(DeprecationWarning, match="tokenpak.harnesses"):
        extensions.register("pr41_test_adapter", object())
    extensions._EXTENSIONS.pop("pr41_test_adapter", None)

    with pytest.warns(DeprecationWarning, match="tokenpak.harnesses"):
        extensions.discover()

    with pytest.warns(DeprecationWarning, match="future major release"):
        claude_code.register()
    extensions._EXTENSIONS.pop("claude-code", None)


def test_plugin_registry_warns_on_register_and_discover():
    reg = PluginRegistry()
    with pytest.warns(DeprecationWarning, match="future major release"):
        reg.register(_DummyPlugin)
    with pytest.warns(DeprecationWarning, match="future major release"):
        reg.discover()


def test_run_async_proxy_emits_deprecation_warning(monkeypatch: pytest.MonkeyPatch):
    from tokenpak.proxy import server_async

    # Trigger only the call-time warning before uvicorn startup by blocking uvicorn import.
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    with pytest.warns(DeprecationWarning, match="future major release"):
        with pytest.raises(ImportError):
            asyncio.run(server_async.run_async_proxy(None))  # type: ignore[arg-type]


def test_pak_file_mapping_preserves_pak_create_checksum_and_v1_fields():
    """Lossless round-trip preserves empty/None/0 keys (matching pak create checksum) & v1 pak_type."""
    pak_create_shape = {
        "schema_version": 2,
        "pak_id": "pak:test:create-1",
        "pak_type": "handoff",
        "title": "Test Pak",
        "summary": "Summary text",
        "scope": {"project": "tokenpak", "workspace": "main", "topic": None},
        "source": {
            "platform": "cli",
            "source_type": "manual",
            "created_at": "2026-12-21T00:00:00Z",
            "source_hash": "a" * 64,
        },
        "status": "accepted",
        "authority": "tool_result",
        "confidence": "high",
        "retention": {"ttl": PakRetention.DAYS_30.value},
        "privacy": {"class": "local_only"},
        "anchors": [],
        "relationships": {},
        "objective": "",
        "ttl_hint": None,
        "continuation_notes": "",
        "source_root": "/repo",
        "token_estimate": 0,
        "skipped": [],
    }
    raw_without_ck = json.dumps(pak_create_shape, sort_keys=True, separators=(",", ":")).encode()
    pak_create_shape["checksum"] = hashlib.sha256(raw_without_ck).hexdigest()

    proj = pak_from_file_dict(pak_create_shape)
    restored = pak_to_file_dict(proj)
    assert restored["objective"] == ""
    assert restored["ttl_hint"] is None
    assert restored["continuation_notes"] == ""
    assert restored["token_estimate"] == 0
    assert restored["skipped"] == []
    assert restored["checksum"] == pak_create_shape["checksum"]

    # Recomputing checksum over restored dict (minus checksum) matches exactly.
    restored_no_ck = {k: v for k, v in restored.items() if k != "checksum"}
    for key in ("objective", "ttl_hint", "continuation_notes", "skipped", "token_estimate"):
        assert key in restored_no_ck
        assert restored_no_ck[key] == pak_create_shape[key]

    # v1 file with legacy pak_type="context" preserves original pak_type & schema_version=1.
    v1_shape = dict(pak_create_shape)
    v1_shape["schema_version"] = 1
    v1_shape["pak_type"] = "context"
    v1_proj = pak_from_file_dict(v1_shape)
    assert v1_proj.pak.pak_type == PakSubtype.RECALL
    v1_restored = pak_to_file_dict(v1_proj)
    assert v1_restored["schema_version"] == 1
    assert v1_restored["pak_type"] == "context"


def test_reroute_envelope_preserves_unknown_top_level_fields():
    pak = Pak(
        pak_id="pak:test:rr-1",
        pak_type=PakSubtype.HANDOFF,
        title="Reroute",
        summary="Continue work",
        scope=PakScope(project="tokenpak"),
        source=PakSource(
            platform="cli",
            source_type=PakSourceType.MANUAL,
            created_at="2026-12-21T00:00:00Z",
            source_hash="b" * 64,
        ),
        status=PakStatus.ACCEPTED,
        authority=PakAuthority.TOOL_RESULT,
        confidence=PakConfidence.HIGH,
        retention=PakRetentionPolicy(ttl=PakRetention.DAYS_30),
        privacy=PakPrivacy(class_=PakPrivacyClass.LOCAL_ONLY),
    )
    wire = {
        "format_version": "tpk.reroute.v1",
        "plan_id": "plan-1",
        "target_model": "claude-sonnet-4-6",
        "reason": "context_budget",
        "pak": pak.to_dict(),
        "custom_vendor_meta": {"trace": 42},
    }
    env = pak_from_reroute_dict(wire)
    restored = pak_to_reroute_dict(env)
    assert restored["custom_vendor_meta"] == {"trace": 42}


def test_contract_builder_converges_to_protocol_contract():
    from types import SimpleNamespace

    from tokenpak.protocol.fidelity_contract import FidelityPolicy
    from tokenpak.protocol.optimization_contract import OptimizationContract
    from tokenpak.protocol.route_contract import OptimizationRouteClass

    adapter = SimpleNamespace(capabilities={TPK_CACHE_PROXY_MANAGED})
    local = build_contract(
        adapter=adapter,
        platform="anthropic",
        route="code_edit",
        policy={"body": "byte_exact"},
    )
    assert isinstance(local, _LocalOptimizationContract)
    proto = local.to_protocol_contract(
        request_id="req-1",
        adapter_format="anthropic-messages",
        model="claude-opus-5-5",
    )
    assert isinstance(proto, OptimizationContract)
    assert proto.route_class == OptimizationRouteClass.CODE_EDIT
    assert proto.fidelity_policy == FidelityPolicy.NO_OPTIMIZE
    assert proto.cache_policy.enabled is True
    assert proto.is_optimization_eligible() is False

    # Non-canonical alias string MUST NOT activate proxy-managed cache.
    bad_alias = build_contract(
        adapter=SimpleNamespace(capabilities={"tpk.cache.proxy-managed"}),
        route="summarization",
    ).to_protocol_contract(
        request_id="req-alias",
        adapter_format="openai-responses",
        model="gpt-6.3-astra",
    )
    assert bad_alias.cache_policy.enabled is False
    # Default fidelity delegates to default_policy_for_route (summarization -> AGGRESSIVE_OK).
    assert bad_alias.fidelity_policy == FidelityPolicy.AGGRESSIVE_OK

    direct = build_protocol_contract(
        request_id="req-2",
        adapter_format="openai-responses",
        model="gpt-6.3-astra",
        route="summarization",
        fidelity="semantic_safe",
    )
    assert direct.route_class == OptimizationRouteClass.SUMMARIZATION
    assert direct.fidelity_policy == FidelityPolicy.SEMANTIC_SAFE
    assert direct.cache_policy.enabled is False
    assert direct.compression_policy.enabled is True
