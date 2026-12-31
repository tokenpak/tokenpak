# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures for companion tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from tokenpak import _paths
from tokenpak.status import _footer_config

_LIVE_HOMES = [Path.home() / name for name in (_paths.CANONICAL_DIRNAME, _paths.LEGACY_DIRNAME)]


@pytest.fixture(autouse=True)
def _allow_direct_claude_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep launcher tests independent of a running proxy.

    ``tokenpak claude`` refuses to start Claude when no proxy answers, unless
    ``TOKENPAK_ALLOW_DIRECT`` is set. Most launcher tests exercise file
    generation and argument handling, not proxy readiness, so they run with
    the switch set. Tests of the readiness gate delete it explicitly.
    """
    monkeypatch.setenv("TOKENPAK_ALLOW_DIRECT", "1")


@pytest.fixture(autouse=True)
def _no_live_footer_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep footers independent of the ``footer.json`` and the updates of the developer.

    The variables are for footers in another process. Tests of the settings delete the
    one with the preset.
    """
    find = _footer_config.config_path

    def outside_live_homes() -> Path | None:
        found = find()
        return None if found is None or found.parent in _LIVE_HOMES else found

    monkeypatch.setattr(_footer_config, "config_path", outside_live_homes)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv(_footer_config.ITEMS_ENV, raising=False)
    monkeypatch.setenv(_footer_config.PRESET_ENV, _footer_config.DEFAULT_PRESET)


@pytest.fixture(autouse=True)
def _close_stores_after_each_test(close_companion_stores):
    """See :func:`close_companion_stores`."""
