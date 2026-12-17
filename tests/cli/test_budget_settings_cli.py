# SPDX-License-Identifier: Apache-2.0
"""Exercise the actual budget parser and persistence with isolated profiles."""

from __future__ import annotations

import argparse
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from tokenpak import _cli_core
from tokenpak.telemetry import _budget_settings as settings
from tokenpak.telemetry.budget import BudgetConfig, load_budget_config, save_budget_config


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB"):
        monkeypatch.delenv(key, raising=False)
    profile = tmp_path / "profile"
    monkeypatch.setenv("TOKENPAK_HOME", str(profile))
    return profile


def run(*options):
    parser = argparse.ArgumentParser()
    _cli_core._build_budget_parser(parser.add_subparsers())
    args = parser.parse_args(["budget", *options])
    args.func(args)


@pytest.mark.parametrize(
    "options",
    [
        ["set", "--daily", "0"],
        ["set", "--monthly", "-1"],
        ["set", "--daily", "nan"],
        ["set", "--monthly", "1e400"],
        ["set", "--alert-at", "inf"],
        ["alert", "--at", "-5"],
        ["alert", "--at", "101%"],
        ["set", "--alert-at", "nan"],
        ["clear"],
        ["history", "--limit", "-2"],
        ["history", "--limit", "999999999999999999999"],
    ],
)
def test_invalid_options_do_not_write(home, options):
    with pytest.raises(SystemExit) as exc:
        run(*options)
    assert exc.value.code == 2
    assert not home.exists()


@pytest.mark.parametrize("bad", [True, False, -5, 0, [], {}, "NaN", float("inf"), 10**400])
def test_invalid_limits_rejected_even_from_sdk(home, bad):
    with pytest.raises(settings.BudgetSettingsError):
        BudgetConfig.from_dict({"monthly_limit_usd": bad})
    with pytest.raises(settings.BudgetSettingsError):
        save_budget_config(BudgetConfig(daily_limit_usd=bad))
    assert not home.exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"alert_at_percent": True},
        {"alert_at_percent": None},
        {"alert_at_percent": "Infinity"},
        {"alert_at_percent": -0.1},
        {"hard_stop": 1},
        {"hard_stop": "false"},
        {"warn_at_percent": 101},
    ],
)
def test_invalid_threshold_and_boolean(bad):
    with pytest.raises(settings.BudgetSettingsError):
        BudgetConfig.from_dict(bad)


def test_disjoint_flags_round_trip_and_clear_leave_history_and_extensions(home, capsys):
    home.mkdir()
    file = settings.settings_path()
    file.write_text("extension:\n  name: 測試\n", encoding="utf-8")
    history = home / "budget.db"
    history.write_bytes(b"untouched")
    run("set", "--monthly", "12.50", "--daily", "1.25", "--hard-stop", "--alert-at", "0")
    assert load_budget_config() == BudgetConfig(1.25, 12.50, 0, True)
    assert "preference" in capsys.readouterr().out
    run("alert", "--at", "80.5%")
    run("alert")
    assert "80.5%" in capsys.readouterr().out
    assert load_budget_config().hard_stop
    run("set", "--no-hard-stop")
    assert load_budget_config() == BudgetConfig(1.25, 12.50, 80.5, False)
    run("clear", "daily")
    assert load_budget_config() == BudgetConfig(None, 12.50, 80.5)
    run("set", "--alert-at", "100%", "--hard-stop")
    run("clear", "all")
    assert load_budget_config() == BudgetConfig(alert_at_percent=100)
    assert yaml.safe_load(file.read_text(encoding="utf-8"))["extension"] == {"name": "測試"}
    assert history.read_bytes() == b"untouched"
    if os.name != "nt":
        assert not file.stat().st_mode & 0o077


@pytest.mark.parametrize(
    "data",
    [
        b"daily_limit_usd: [private-value",
        b"\xffprivate-value",
        b"- private-value",
        b"false",
        b"",
        b"3: private-value",
        b"hard_stop: 'false'\n",
        b"daily_limit_usd: .nan\n",
    ],
)
def test_unreadable_settings_remain_intact_without_printing_file(home, data, capsys):
    home.mkdir()
    path = settings.settings_path()
    path.write_bytes(data)
    for command in (("set", "--monthly", "12"), ("status", "--json"), ("intelligence", "--raw")):
        with pytest.raises(SystemExit) as exc:
            run(*command)
        assert exc.value.code == 8
        assert path.read_bytes() == data
        out, err = capsys.readouterr()
        assert "private-value" not in out + err
        if command[0] != "set":
            assert not json.loads(out)["available"]


def test_can_repair_invalid_field_and_preserve_unknown_values(home):
    home.mkdir()
    file = settings.settings_path()
    file.write_text("daily_limit_usd: .inf\nkeep: 42\n", encoding="utf-8")
    run("set", "--daily", "2.50")
    assert load_budget_config().daily_limit_usd == 2.5
    assert settings.read_settings(file)["keep"] == 42


def test_scope_never_overwrites_another_profile(home, tmp_path, monkeypatch):
    old = tmp_path / ".tokenpak" / "budget_config.yaml"
    old.parent.mkdir()
    old.write_text("monthly_limit_usd: 99\n", encoding="utf-8")
    assert load_budget_config() == BudgetConfig()
    run("set", "--daily", "2")
    assert settings.settings_path().parent == home
    assert load_budget_config() == BudgetConfig(daily_limit_usd=2)
    monkeypatch.delenv("TOKENPAK_HOME")
    assert settings.settings_path() == old
    assert load_budget_config() == BudgetConfig(monthly_limit_usd=99)
    run("set", "--daily", "7")
    assert settings.read_settings(old)["daily_limit_usd"] == 7
    assert settings.read_settings(home / old.name)["daily_limit_usd"] == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows symlinks require optional privileges")
def test_edit_through_symlink_keeps_link(home, tmp_path):
    home.mkdir()
    dest = tmp_path / "shared.yaml"
    dest.write_text("daily_limit_usd: 2\n", encoding="utf-8")
    path = settings.settings_path()
    path.symlink_to(dest)
    run("set", "--monthly", "42")
    assert path.is_symlink()
    assert settings.read_settings(dest) == {"daily_limit_usd": 2, "monthly_limit_usd": 42}
    dest.unlink()
    with pytest.raises(settings.BudgetSettingsError):
        save_budget_config(BudgetConfig())
    assert path.is_symlink() and not dest.exists()


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_write_failure_leaves_previous_configuration(monkeypatch, home, step):
    save_budget_config(BudgetConfig(1, 30))
    before = settings.settings_path().read_bytes()

    def fail(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(settings.os, step, fail)
        with pytest.raises(OSError):
            save_budget_config(BudgetConfig(2, 60))
    assert settings.settings_path().read_bytes() == before
    assert not list(home.glob(".budget-*"))
    run("set", "--daily", "5")
    assert load_budget_config() == BudgetConfig(5, 30)


def test_parallel_edits_merge_disjoint_fields(home):
    start = threading.Barrier(4)

    def edit(field):
        start.wait(timeout=5)
        settings.update_settings(settings.settings_path, field)

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(
            executor.map(
                edit,
                [
                    {"daily_limit_usd": 2},
                    {"monthly_limit_usd": 31},
                    {"alert_at_percent": 90},
                    {"hard_stop": True},
                ],
            )
        )
    assert load_budget_config() == BudgetConfig(2, 31, 90, True)
