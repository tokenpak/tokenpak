# SPDX-License-Identifier: Apache-2.0
"""Compatibility & canonical contract tests for TokenPakGuard rename (Wave 4).

Verifies zero-breakage migration from ``spend_guard`` -> ``tokenpak_guard``:
1. Package/submodule shims in ``tokenpak.proxy.spend_guard`` emit
   ``DeprecationWarning`` and forward transparently (exact module identity,
   ``monkeypatch``, ``unittest.mock.patch``, and ``isinstance`` parity).
2. YAML config accepts ``tokenpak_guard:`` (canonical, wins on conflict) as
   well as legacy ``tip_spend_guard:`` and ``spend_guard:`` sections.
3. Env vars accept ``TOKENPAK_GUARD_*`` (canonical, wins on conflict) as well
   as legacy ``TOKENPAK_SPEND_GUARD_*``.
4. Control-plane contracts export canonical ``TokenPakGuardBlockPayload`` and
   ``ERR_TOKENPAK_GUARD_*`` while preserving legacy ``SpendGuard*`` aliases.
"""

from __future__ import annotations

import importlib
import sys
import warnings
from unittest.mock import patch

import pytest


def test_config_accepts_canonical_tokenpak_guard_and_legacy_aliases(monkeypatch):
    from tokenpak.proxy.tokenpak_guard.policy import (
        SpendGuardConfig,
        TokenPakGuardConfig,
        load_config,
    )

    assert SpendGuardConfig is TokenPakGuardConfig

    # Clean env
    for key in list(importlib.import_module("os").environ):
        if key.startswith(("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_")):
            monkeypatch.delenv(key, raising=False)

    # Canonical key alone
    c1 = load_config({"tokenpak_guard": {"default_context_window_percent": 77}})
    assert isinstance(c1, TokenPakGuardConfig)
    assert c1.default_context_window_percent == 77

    # Legacy key alone
    c2 = load_config({"spend_guard": {"default_context_window_percent": 82}})
    assert c2.default_context_window_percent == 82

    # Canonical wins over legacy on conflict
    c3 = load_config(
        {
            "spend_guard": {"default_context_window_percent": 82, "warn_tokens": 12345},
            "tip_spend_guard": {"default_context_window_percent": 85},
            "tokenpak_guard": {"default_context_window_percent": 75},
        }
    )
    assert c3.default_context_window_percent == 75
    assert c3.warn_tokens == 12345


def test_env_vars_canonical_wins_over_legacy(monkeypatch):
    import os

    from tokenpak.proxy.tokenpak_guard.policy import load_config

    for key in list(os.environ):
        if key.startswith(("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_")):
            monkeypatch.delenv(key, raising=False)

    # Legacy env var alone still works
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT", "84")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "55555")
    c_legacy = load_config({})
    assert c_legacy.default_context_window_percent == 84
    assert c_legacy.warn_tokens == 55555

    # Canonical env var overrides legacy
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "72")
    monkeypatch.setenv("TOKENPAK_GUARD_WARN_TOKENS", "44444")
    c_canon = load_config({})
    assert c_canon.default_context_window_percent == 72
    assert c_canon.warn_tokens == 44444


def test_spend_guard_shim_emits_deprecation_and_preserves_patch_identity(monkeypatch):
    # Force a fresh import of the shim to confirm DeprecationWarning
    for mod_name in list(sys.modules):
        if mod_name == "tokenpak.proxy.spend_guard" or mod_name.startswith(
            "tokenpak.proxy.spend_guard."
        ):
            sys.modules.pop(mod_name, None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sg = importlib.import_module("tokenpak.proxy.spend_guard")
        sg_policy = importlib.import_module("tokenpak.proxy.spend_guard.policy")
        sg_ctx = importlib.import_module("tokenpak.proxy.spend_guard._context_window")

    dep_messages = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
    assert any("tokenpak.proxy.tokenpak_guard" in m for m in dep_messages)

    tg = importlib.import_module("tokenpak.proxy.tokenpak_guard")
    tg_policy = importlib.import_module("tokenpak.proxy.tokenpak_guard.policy")
    tg_ctx = importlib.import_module("tokenpak.proxy.tokenpak_guard._context_window")

    # Exact module identity for submodules
    assert sg_policy is tg_policy
    assert sg_ctx is tg_ctx
    assert sg.evaluate is tg.evaluate

    # monkeypatch via legacy path patches the live canonical module
    monkeypatch.setattr(
        "tokenpak.proxy.spend_guard._context_window.get_model_max_context",
        lambda _model: 4242,
    )
    assert tg_ctx.get_model_max_context("any-model") == 4242

    # unittest.mock.patch via legacy package attribute patches live canonical evaluate
    # AND restores it cleanly on exit without deleting canonical module attributes.
    original_evaluate = tg.evaluate
    sentinel = object()
    with patch("tokenpak.proxy.spend_guard.evaluate", return_value=sentinel):
        assert tg.evaluate(b"{}", "m", "s") is sentinel
    assert tg.evaluate is original_evaluate
    assert sg.evaluate is original_evaluate


def test_control_plane_contract_aliases():
    from tokenpak.tip import (
        ERR_SPEND_GUARD_BLOCKED,
        ERR_SPEND_GUARD_HARD_BLOCKED,
        ERR_TOKENPAK_GUARD_BLOCKED,
        ERR_TOKENPAK_GUARD_HARD_BLOCKED,
        TIP_SPEND_GUARD_V1,
        TIP_TOKENPAK_GUARD_V1,
        SpendGuardBlockPayload,
        TokenPakGuardBlockPayload,
    )

    assert TokenPakGuardBlockPayload is SpendGuardBlockPayload
    assert ERR_TOKENPAK_GUARD_BLOCKED == ERR_SPEND_GUARD_BLOCKED
    assert ERR_TOKENPAK_GUARD_HARD_BLOCKED == ERR_SPEND_GUARD_HARD_BLOCKED
    assert TIP_TOKENPAK_GUARD_V1 == TIP_SPEND_GUARD_V1


def test_proxy_config_exposes_canonical_and_legacy_constants():
    from tokenpak.proxy import config as pcfg

    assert pcfg.TOKENPAK_GUARD_ENABLED == pcfg.SPEND_GUARD_ENABLED
    assert (
        pcfg.TOKENPAK_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT
        == pcfg.SPEND_GUARD_DEFAULT_CONTEXT_WINDOW_PERCENT
    )
    assert (
        pcfg.TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT
        == pcfg.SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT
    )
    assert pcfg.TOKENPAK_GUARD_WARN_TOKENS == pcfg.SPEND_GUARD_WARN_TOKENS
    assert pcfg.TOKENPAK_GUARD_AUDIT_DB_PATH == pcfg.SPEND_GUARD_AUDIT_DB_PATH


@pytest.mark.parametrize("endpoint", ["/v1/guard/summary", "/v1/spend-guard/summary"])
def test_guard_summary_routes_match_in_server_source(endpoint):
    from pathlib import Path

    server_src = (
        Path(__file__).resolve().parents[2] / "tokenpak" / "proxy" / "server.py"
    ).read_text(encoding="utf-8")
    assert f'path == "{endpoint}"' in server_src
    assert 'self.send_header("X-TokenPak-Guard"' in server_src
    assert 'self.send_header("X-TokenPak-Spend-Guard"' in server_src
