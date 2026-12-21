# SPDX-License-Identifier: Apache-2.0
"""Verify Claude Code install never silently mutates OpenClaw configs (PR-0.2a)."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from tokenpak.cli.commands import install as install_mod
from tokenpak.sdk import openclaw as openclaw_mod


def test_run_install_cmd_does_not_mutate_openclaw_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(install_mod, "detect_claude_binary", lambda: "/bin/claude")

    oc_dir = tmp_path / ".openclaw"
    oc_dir.mkdir()
    oc_cfg = oc_dir / "openclaw.json"
    original = json.dumps(
        {"models": {"providers": {"anthropic": {"baseUrl": "https://api.anthropic.com"}}}}, indent=2
    )
    oc_cfg.write_text(original, encoding="utf-8")

    args = types.SimpleNamespace(mode="cli", proxy_url="http://127.0.0.1:8766", systemd=False)
    install_mod.run_install_cmd(args)

    assert oc_cfg.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in oc_dir.iterdir()) == ["openclaw.json"]


def test_setup_openclaw_preserves_custom_providers_and_creates_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(openclaw_mod, "_fetch_models_from_proxy", lambda *_a, **_kw: None)

    oc_cfg = tmp_path / "openclaw.json"
    initial = {
        "models": {
            "providers": {
                "tokenpak-custom-local": {
                    "baseUrl": "http://localhost:11434/v1",
                    "api": "openai-completions",
                }
            }
        }
    }
    initial_text = json.dumps(initial, indent=2)
    oc_cfg.write_text(initial_text, encoding="utf-8")

    result = openclaw_mod.setup_openclaw(proxy_url="http://127.0.0.1:8766", config_path=oc_cfg)
    configs = result["configs"]
    assert isinstance(configs, list) and len(configs) == 1
    entry = configs[0]

    # Timestamped backup preserves exact original file contents.
    backup_path = Path(entry["backup_path"])
    assert backup_path.is_file()
    assert backup_path.read_text(encoding="utf-8") == initial_text

    written = json.loads(oc_cfg.read_text(encoding="utf-8"))
    providers = written["models"]["providers"]
    assert "tokenpak-claude-code" not in providers
    # User-created non-template tokenpak-* provider baseUrl is untouched.
    assert providers["tokenpak-custom-local"]["baseUrl"] == "http://localhost:11434/v1"
    # Second identical run writes no redundant backup.
    second = openclaw_mod.setup_openclaw(proxy_url="http://127.0.0.1:8766", config_path=oc_cfg)
    assert "backup_path" not in second["configs"][0]
