import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.core import config_loader
from tokenpak.core.config_loader import config_read_path, load_config


@pytest.fixture(autouse=True)
def isolate_diagnostics(monkeypatch):
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *args, **kwargs: [])


def _snapshot(root):
    return {
        path.relative_to(root): (
            path.stat().st_mode,
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def _checks(output):
    checks = json.loads(output[output.index("{") :])["checks"]
    return {row["check"]: row for row in (checks.values() if isinstance(checks, dict) else checks)}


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
    cached = load_config()
    assert cached == settings
    before = _snapshot(tmp_path)
    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    plan = json.loads(capsys.readouterr().out)
    item = next(item for item in plan["items"] if item["path"] == "config.yaml")
    assert item["action"] == action
    assert _snapshot(tmp_path) == before

    run_doctor(output_json=True)
    out = capsys.readouterr().out
    row = _checks(out)["home_config"]
    assert load_config() is cached
    assert _snapshot(tmp_path) == before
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


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("malformed", [False, True])
def test_doctor_override_and_migration_copy(tmp_path, monkeypatch, capsys, existing, malformed):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    canonical = tmp_path / ".tpk" / "config.yaml"
    legacy = tmp_path / ".tokenpak" / "config.yaml"
    override = tmp_path / "outside" / "custom.yaml"
    legacy_text = "section:\n  extra: 2\n"
    for path, text in (
        (canonical, "section: &keep\n  current: 1\n"),
        (legacy, legacy_text),
        (
            override,
            "failover: ["
            if malformed
            else "failover:\n  enabled: true\n  chain:\n    - provider: openai\n",
        ),
    ):
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
    side = canonical.with_name("config.yaml.legacy")
    if existing:
        side.write_text(legacy_text, encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(override))
    expected = f"{'existing' if existing else 'planned'} legacy copy config.yaml.legacy"
    before = _snapshot(tmp_path)

    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=False)) == 0
    assert expected in capsys.readouterr().out
    assert _snapshot(tmp_path) == before
    run_doctor(output_json=True)
    checks = _checks(capsys.readouterr().out)
    detail = checks["home_config"]["detail"]
    for phrase in (str(canonical), str(override), "TOKENPAK_CONFIG stays active", expected):
        assert phrase in detail
    assert str(override) in checks["config_file"]["message"]
    failover = checks["failover_config"]["message"]
    assert str(override) in failover
    assert ("could not parse" if malformed else "1 provider(s)") in failover
    assert _snapshot(tmp_path) == before


def test_full_doctor_leaves_legacy_json_and_missing_override_untouched(tmp_path):
    canonical = tmp_path / ".tpk" / "config.yaml"
    legacy = tmp_path / ".tokenpak" / "config.json"
    override = tmp_path / "outside" / "missing.yaml"
    for path in (canonical, legacy, override):
        path.parent.mkdir()
    canonical.write_bytes(b"port: 8766\n")
    legacy.write_bytes(b'{"port": 9000}\n')
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TOKENPAK_CONFIG=str(override),
        PYTHONIOENCODING="utf-8",
    )
    before = _snapshot(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", "doctor", "--json"],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not override.exists()
    assert legacy.read_bytes() == b'{"port": 9000}\n'
    assert _snapshot(tmp_path) == before
    config = _checks(result.stdout)["config_file"]
    assert str(override) in config["message"]
    assert "not found" in config["message"]
