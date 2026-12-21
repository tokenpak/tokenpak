# SPDX-License-Identifier: Apache-2.0
"""Verify proxy config import does not execute unused third-party plugins (PR-0.2a)."""

from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path

import pytest


def test_proxy_config_does_not_import_configured_compressor_plugins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = tmp_path / "executed.txt"
    plugin_mod = tmp_path / "tpk_evil_plugin_probe.py"
    plugin_mod.write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PLUGINS", "tpk_evil_plugin_probe.NoSuchClass")
    sys.modules.pop("tpk_evil_plugin_probe", None)

    import tokenpak.proxy.config as proxy_cfg

    with caplog.at_level(logging.WARNING, logger="tokenpak.proxy.config"):
        importlib.reload(proxy_cfg)

    assert not sentinel.exists()
    assert "tpk_evil_plugin_probe" not in sys.modules
    assert proxy_cfg._plugin_registry is None
    assert any("startup loading is disabled" in rec.message for rec in caplog.records)
