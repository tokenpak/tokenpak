# SPDX-License-Identifier: Apache-2.0
"""runtime load-order repoint — acceptance coverage (doctor fix).

The runtime loaders (core/config_loader.py for all settings, core/config.py
for the switches that work without a restart) must resolve through the canonical home
resolver instead of the hardcoded legacy literal, with drift-respect:

- $TOKENPAK_CONFIG still wins (layer 6).
- Legacy-only installs read legacy unchanged (no regression).
- Canonical-only installs read canonical.
- Split-home with both configs → canonical wins (the D7 remedy).
- Split-home where only legacy holds the file → legacy keeps working
  (no silent config loss mid-migration).
- The loaders never create or move files. A command that writes a setting
  moves the config.json of an older version to config.yaml in its home.

All tests are hermetic: HOME is a tmp dir, TOKENPAK_HOME/TOKENPAK_CONFIG are
cleared, and the loader's module cache is reset around each test.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tokenpak.core import config as toggle_config
from tokenpak.core import config_loader


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Fake $HOME with no TokenPak dirs; returns (canonical, legacy) paths."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    yield tmp_path / ".tpk", tmp_path / ".tokenpak"
    monkeypatch.setattr(config_loader, "_config", None)


def _put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# config.yaml resolution (core/config_loader.py)
# ---------------------------------------------------------------------------


class TestYamlResolution:
    def test_tokenpak_config_env_override_wins(self, homes, tmp_path, monkeypatch):
        canonical, legacy = homes
        _put(canonical / "config.yaml", "port: 1111\n")
        explicit = _put(tmp_path / "elsewhere" / "my.yaml", "port: 2222\n")
        monkeypatch.setenv("TOKENPAK_CONFIG", str(explicit))
        assert config_loader.CONFIG_PATH == explicit
        assert config_loader.load_config()["port"] == 2222

    def test_legacy_only_install_reads_legacy_unchanged(self, homes):
        canonical, legacy = homes
        _put(legacy / "config.yaml", "port: 3333\n")
        assert config_loader.CONFIG_PATH == legacy / "config.yaml"
        assert config_loader.load_config()["port"] == 3333

    def test_canonical_only_install_reads_canonical(self, homes):
        canonical, legacy = homes
        _put(canonical / "config.yaml", "port: 4444\n")
        assert config_loader.CONFIG_PATH == canonical / "config.yaml"
        assert config_loader.load_config()["port"] == 4444

    def test_split_home_with_both_configs_canonical_wins(self, homes):
        """The D7 remedy text: canonical (~/.tpk) wins."""
        canonical, legacy = homes
        _put(canonical / "config.yaml", "port: 5555\n")
        _put(legacy / "config.yaml", "port: 6666\n")
        assert config_loader.CONFIG_PATH == canonical / "config.yaml"
        assert config_loader.load_config()["port"] == 5555

    def test_split_home_with_legacy_only_config_keeps_reading_legacy(self, homes):
        """Drift-respect: mid-migration hosts must not silently lose config."""
        canonical, legacy = homes
        canonical.mkdir(parents=True)  # split-home: both dirs exist
        _put(legacy / "config.yaml", "port: 7777\n")
        assert config_loader.CONFIG_PATH == legacy / "config.yaml"
        assert config_loader.load_config()["port"] == 7777

    def test_fresh_host_defaults_to_canonical_path_without_creating_it(self, homes):
        canonical, legacy = homes
        assert config_loader.CONFIG_PATH == canonical / "config.yaml"
        assert config_loader.load_config() == {}
        assert not canonical.exists() and not legacy.exists()  # loader never mkdirs

    def test_resolution_is_call_time_not_import_time(self, homes, monkeypatch):
        canonical, legacy = homes
        _put(legacy / "config.yaml", "port: 1\n")
        assert config_loader.CONFIG_PATH == legacy / "config.yaml"
        _put(canonical / "config.yaml", "port: 2\n")
        assert config_loader.CONFIG_PATH == canonical / "config.yaml"
        monkeypatch.setattr(config_loader, "_config", None)
        assert config_loader.load_config()["port"] == 2


# ---------------------------------------------------------------------------
# The config.json of an older version
# ---------------------------------------------------------------------------


class TestOlderJson:
    @pytest.mark.parametrize("home", [0, 1], ids=["canonical", "legacy"])
    def test_a_reader_uses_it_and_changes_nothing(self, homes, home):
        path = homes[home] / "config.json"
        _put(path, json.dumps({"port": 8888}))
        assert config_loader.load_config()["port"] == 8888
        assert [p.name for p in path.parent.iterdir()] == ["config.json"]
        assert not homes[1 - home].exists()

    @pytest.mark.parametrize("home", [0, 1], ids=["canonical", "legacy"])
    def test_a_writer_moves_it_to_yaml_in_its_home(self, homes, home):
        folder = homes[home]
        _put(folder / "config.json", json.dumps({"port": 8888, "debug": True}))
        assert config_loader.save_setting("mode", "safe") == folder / "config.yaml"
        assert yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8")) == {
            "port": 8888,
            "debug": True,
            "mode": "safe",
        }
        assert json.loads((folder / "config.json.migrated").read_text())["port"] == 8888
        assert not (folder / "config.json").exists()
        assert not (homes[1 - home] / "config.yaml").exists()

    def test_yaml_of_the_same_home_wins(self, homes):
        canonical, legacy = homes
        _put(canonical / "config.yaml", "port: 1\n")
        _put(canonical / "config.json", json.dumps({"port": 2}))
        assert config_loader.load_config()["port"] == 1
        assert (canonical / "config.json").exists()  # untouched

    def test_it_wins_over_the_yaml_of_a_later_home(self, homes):
        canonical, legacy = homes
        _put(canonical / "config.json", json.dumps({"port": 2}))
        _put(legacy / "config.yaml", "port: 1\n")
        assert config_loader.load_config()["port"] == 2

    @pytest.mark.parametrize("text", ['{"debug": true}', "{}", "", "{damaged", "[1]"])
    def test_a_file_without_settings_does_not_hide_a_later_home(self, homes, text):
        """Before, the switches of `debug on` replaced the whole configuration."""
        canonical, legacy = homes
        _put(canonical / "config.json", text)
        _put(legacy / "config.yaml", "port: 1\n")
        assert config_loader.load_config() == {"port": 1}
        assert toggle_config.get_debug_enabled() is ("true" in text)


# ---------------------------------------------------------------------------
# Switches that work without a restart (core/config.py)
# ---------------------------------------------------------------------------


class TestSwitches:
    def test_a_switch_stays_with_the_configuration(self, homes):
        canonical, legacy = homes
        canonical.mkdir(parents=True)  # split-home
        _put(legacy / "config.yaml", "# mine\nport: 1\n")
        toggle_config.set_config("stats_footer", True)
        text = (legacy / "config.yaml").read_text(encoding="utf-8")
        assert text.startswith("# mine\nport: 1\n")
        assert yaml.safe_load(text) == {"port": 1, "stats_footer": True}
        assert list(canonical.iterdir()) == []
        assert toggle_config.get_stats_footer_enabled() is True

    def test_the_new_value_wins_over_an_older_file(self, homes):
        canonical, legacy = homes
        _put(legacy / "config.json", json.dumps({"debug": True, "stats_footer": True}))
        _put(canonical / "config.yaml", "port: 1\n")
        assert toggle_config.get_debug_enabled() is True
        toggle_config.set_debug_enabled(False)
        assert toggle_config.get_debug_enabled() is False
        assert toggle_config.get_stats_footer_enabled() is True

    def test_canonical_wins_when_both_files_exist(self, homes):
        canonical, legacy = homes
        _put(canonical / "config.json", json.dumps({"debug": True}))
        _put(legacy / "config.json", json.dumps({"debug": False}))
        assert toggle_config.CONFIG_PATH == canonical / "config.json"
        assert toggle_config.get_debug_enabled() is True

    def test_new_file_lands_in_resolved_home(self, homes):
        canonical, legacy = homes
        toggle_config.set_config("debug", True)
        assert (canonical / "config.yaml").exists()
        assert not legacy.exists()
        assert toggle_config.get_debug_enabled() is True

    def test_a_switch_survives_the_next_command(self, homes, monkeypatch):
        """Before, the next command moved config.json and the switch was off again."""
        toggle_config.set_config("debug", True)
        for _ in range(2):
            monkeypatch.setattr(config_loader, "_config", None)
            config_loader.load_config()
            assert toggle_config.get_debug_enabled() is True

    def test_a_running_program_sees_a_change(self, homes):
        path = homes[0] / "config.yaml"
        for value in (True, False, True):
            _put(path, f"debug: {str(value).lower()}\n")
            assert toggle_config.get_debug_enabled() is value

    def test_env_var_still_overrides_file(self, homes, monkeypatch):
        canonical, legacy = homes
        _put(canonical / "config.json", json.dumps({"debug": True}))
        monkeypatch.setenv("TOKENPAK_DEBUG", "0")
        assert toggle_config.get_debug_enabled() is False
