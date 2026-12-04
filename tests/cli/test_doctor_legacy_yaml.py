import argparse
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.core.config_loader import config_read_path, load_config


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
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr("tokenpak.core.config_loader._config", None)
    monkeypatch.setattr("tokenpak.core.config_loader._load_error", None)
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
