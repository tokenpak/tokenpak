# SPDX-License-Identifier: Apache-2.0
"""Compatibility & canonical contract tests for TokenPak Protocol (TPK-1.0) migration.

Verifies zero-breakage migration from ``tokenpak.tip`` / ``tokenpak tip`` /
``[TIP: ...]`` -> ``tokenpak.protocol`` / ``tokenpak protocol`` / ``[TPK: ...]``:
1. ``tokenpak.tip`` and all submodules emit ``DeprecationWarning`` and forward
   transparently to ``tokenpak.protocol`` (exact identity for classes/modules).
2. Inline directives accept BOTH canonical ``[TPK: ...]`` AND legacy ``[TIP: ...]``
   across ``parse_directive``, ``parse_and_strip_directive``, ``strip_directive``,
   and ``reroute.has_reroute_skip_directive`` (including Gemini and merged-reply shapes).
3. CLI accepts BOTH ``tokenpak protocol <action>`` AND legacy ``tokenpak tip <action>``.
4. Canonical ``TPK_*`` capability and control-plane constants match legacy ``TIP_*``.
"""

from __future__ import annotations

import importlib
import json
import sys
import warnings
from unittest.mock import patch

from tokenpak._cli_core import build_parser


def test_tip_package_shim_emits_deprecation_and_preserves_identity():
    for mod_name in list(sys.modules):
        if mod_name == "tokenpak.tip" or mod_name.startswith("tokenpak.tip."):
            sys.modules.pop(mod_name, None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        tip_pkg = importlib.import_module("tokenpak.tip")
        tip_cap = importlib.import_module("tokenpak.tip.capabilities")
        tip_pak = importlib.import_module("tokenpak.tip.pak")
        tip_ctrl = importlib.import_module("tokenpak.tip.control_plane_contract")

    dep_msgs = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
    assert any("tokenpak.protocol" in m for m in dep_msgs)

    proto_pkg = importlib.import_module("tokenpak.protocol")
    proto_cap = importlib.import_module("tokenpak.protocol.capabilities")
    proto_pak = importlib.import_module("tokenpak.protocol.pak")
    proto_ctrl = importlib.import_module("tokenpak.protocol.control_plane_contract")

    assert tip_cap is proto_cap
    assert tip_pak is proto_pak
    assert tip_ctrl is proto_ctrl
    assert tip_pkg.Pak is proto_pkg.Pak
    assert tip_pkg.PAK_RECALL_CAPABILITIES is proto_pkg.PAK_RECALL_CAPABILITIES
    assert tip_pkg.TokenPakGuardBlockPayload is proto_pkg.TokenPakGuardBlockPayload

    original_pak = proto_pkg.Pak
    sentinel = object()
    with patch("tokenpak.tip.Pak", sentinel):
        assert proto_pkg.Pak is sentinel
    assert proto_pkg.Pak is original_pak
    assert tip_pkg.Pak is original_pak


def test_directive_and_cli_shims_preserve_identity():
    for mod_name in (
        "tokenpak.proxy.tokenpak_guard.tip_header",
        "tokenpak.proxy.spend_guard.directive",
        "tokenpak.cli.commands.tip",
    ):
        sys.modules.pop(mod_name, None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        tip_hdr = importlib.import_module("tokenpak.proxy.tokenpak_guard.tip_header")
        sg_dir = importlib.import_module("tokenpak.proxy.spend_guard.directive")
        tip_cli = importlib.import_module("tokenpak.cli.commands.tip")

    dep_msgs = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
    assert any("tokenpak.proxy.tokenpak_guard.directive" in m for m in dep_msgs)
    assert any("tokenpak.cli.commands.protocol" in m for m in dep_msgs)

    canon_dir = importlib.import_module("tokenpak.proxy.tokenpak_guard.directive")
    canon_cli = importlib.import_module("tokenpak.cli.commands.protocol")
    assert tip_hdr is canon_dir
    assert sg_dir is canon_dir
    assert tip_cli is canon_cli


def test_canonical_tpk_constants_match_legacy_tip_constants():
    from tokenpak import protocol

    assert protocol.PROTOCOL_VERSION == "TPK-1.0"
    assert protocol.PROTOCOL_VERSION_HEADER == "X-TokenPak-Protocol-Version"
    assert protocol.LEGACY_TIP_VERSION_HEADER == "X-TokenPak-TIP-Version"
    assert protocol.TPK_CONTROL_PLANE_VERSION == protocol.TIP_CONTROL_PLANE_VERSION
    assert protocol.TPK_DIRECTIVE_KEYS is protocol.TIP_DIRECTIVE_KEYS
    assert protocol.TPK_COMPRESSION_V1 == protocol.TIP_COMPRESSION_V1
    assert protocol.TPK_TOKENPAK_GUARD_V1 == protocol.TIP_SPEND_GUARD_V1
    assert protocol.TPK_SESSION_REROUTE_V1 == protocol.TIP_SESSION_REROUTE_V1
    assert protocol.TPK_CACHE_AUDIT_V1 == protocol.TIP_CACHE_AUDIT_V1
    assert protocol.TPK_PAK_RECALL == protocol.TIP_PAK_RECALL


def test_dual_inline_directive_parsing_tpk_and_tip():
    from tokenpak.proxy.reroute import has_reroute_skip_directive
    from tokenpak.proxy.tokenpak_guard.contracts import ProtocolDirective, TIPDirective
    from tokenpak.proxy.tokenpak_guard.directive import (
        parse_and_strip_directive,
        parse_directive,
        strip_directive,
    )

    assert ProtocolDirective is TIPDirective

    d_tpk, rem_tpk = parse_directive("[TPK: allow=once max=$5.50 reroute=skip] Hello world")
    d_tip, rem_tip = parse_directive("[TIP: allow=once max=$5.50 reroute=skip] Hello world")

    assert d_tpk is not None and d_tip is not None
    assert d_tpk.allow_scope == d_tip.allow_scope == "once"
    assert d_tpk.max_cost_usd == d_tip.max_cost_usd == 5.5
    assert d_tpk.reroute_skip is True and d_tip.reroute_skip is True
    assert rem_tpk == rem_tip == "Hello world"
    assert strip_directive("[TPK: bypass=on] run tests") == "run tests"

    # Anthropic Messages body
    body = json.dumps(
        {
            "model": "claude-opus-4-7",
            "messages": [{"role": "user", "content": "[TPK: allow=once] go"}],
        }
    ).encode("utf-8")
    d_body, cleaned = parse_and_strip_directive(body)
    assert d_body is not None and d_body.allow_scope == "once"
    assert json.loads(cleaned)["messages"][0]["content"] == "go"

    # Gemini contents body (preserves post-1.36 Gemini support)
    gemini_body = json.dumps(
        {
            "contents": [{"role": "user", "parts": [{"text": "[TPK: allow=once] run"}]}],
        }
    ).encode("utf-8")
    d_gem, cleaned_gem = parse_and_strip_directive(gemini_body)
    assert d_gem is not None and d_gem.allow_scope == "once"
    assert json.loads(cleaned_gem)["contents"][0]["parts"][0]["text"] == "run"

    # Session reroute skip detection accepts both [TPK:] and [TIP:]
    tpk_req = {"messages": [{"role": "user", "content": "[TPK: reroute=skip] continue"}]}
    tip_req = {"messages": [{"role": "user", "content": "[TIP: reroute=skip] continue"}]}
    tpk_resp = {"input": "[TPK: reroute=skip] continue"}
    assert has_reroute_skip_directive(tpk_req) is True
    assert has_reroute_skip_directive(tip_req) is True
    assert has_reroute_skip_directive(tpk_resp) is True


def test_cli_protocol_and_legacy_tip_alias_both_parse_and_run(capsys):
    parser = build_parser()
    for verb in ("protocol", "tip"):
        args = parser.parse_args([verb, "conformance", "--json"])
        rc = args.func(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["summary"]["verdict"].lower() in ("pass", "warn")
        assert out["summary"]["counts"]["FAIL"] == 0
