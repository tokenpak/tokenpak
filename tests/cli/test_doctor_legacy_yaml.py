import argparse
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.core.config_loader import config_read_path, load_config
from tokenpak.proxy.startup import run_startup_checks


@pytest.mark.parametrize(
    ("canonical_yaml", "source", "settings", "action"),
    [
        ("", ".tokenpak", {"section": {"extra": 2}}, "MERGE"),
        ("section: &keep\n  current: 1\n", ".tpk", {"section": {"current": 1}}, "CONFLICT"),
        ("section:\n  current: 1\n", ".tpk", {"section": {"current": 1}}, "MERGE"),
    ],
    ids=["empty", "refused", "mergeable"],
)
def test_doctor_legacy_yaml(
    tmp_path, monkeypatch, capsys, canonical_yaml, source, settings, action
):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    for folder, contents in ((".tpk", canonical_yaml), (".tokenpak", "section:\n  extra: 2\n")):
        root = tmp_path / folder
        root.mkdir()
        (root / "config.yaml").write_text(contents, encoding="utf-8")

    effective = tmp_path / source / "config.yaml"
    assert config_read_path() == effective
    assert load_config() == settings
    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    plan = json.loads(capsys.readouterr().out)
    item = next(item for item in plan["items"] if item["path"] == "config.yaml")
    assert item["action"] == action

    run_doctor(output_json=True)
    out = capsys.readouterr().out
    checks = json.loads(out[out.index("{") :])["checks"]
    rows = checks.values() if isinstance(checks, dict) else checks
    row = next(row for row in rows if row["check"] == "home_config")
    if source == ".tokenpak":
        assert "Ignored settings" not in row["message"]
        assert "in effect" in row["detail"]
    else:
        assert "Ignored settings" in row["message"]
        assert "section.extra" in row["detail"]
    if action == "MERGE":
        assert "`tokenpak home migrate --apply`" in row["detail"]
    else:
        assert "anchors, aliases or form" in row["detail"]
        assert "manually" in row["detail"]
        assert "--apply" not in row["detail"]
    assert effective.as_posix() in row["detail"].replace("\\", "/")


@pytest.mark.parametrize("chain", ["", "  chain:\n    - provider: openai\n"], ids=["none", "one"])
def test_an_enabled_failover_setting_is_shown_as_not_active(tmp_path, monkeypatch, capsys, chain):
    """No request path reads it, so neither the doctor nor the proxy start may promise it."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(f"failover:\n  enabled: true\n{chain}", encoding="utf-8")
    run_doctor(output_json=True)
    out = capsys.readouterr().out
    rows = json.loads(out[out.index("{") :])["checks"]
    (row,) = [row for row in rows if row["check"] == "failover_config"]
    assert row["status"] == "warn" and "not active in this version" in row["message"]
    _, warnings = run_startup_checks(port=0)
    (warning,) = [text for text in warnings if "failover" in text.lower()]
    assert "not active in this version" in warning
