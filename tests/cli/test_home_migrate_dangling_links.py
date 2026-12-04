import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak import _paths

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux symlink regression")


@pytest.mark.parametrize(
    ("relative", "child"),
    [("data", "file"), ("data", "link"), ("data", None), ("data/nested", "file")],
    ids=["file-child", "link-child", "empty", "nested"],
)
def test_apply_reports_dangling_directory_link(tmp_path, monkeypatch, relative, child):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "TOKENPAK_PORT": "0",
    }
    legacy = tmp_path / ".tokenpak"
    canonical = tmp_path / ".tpk"
    source = legacy / relative
    destination = canonical / relative
    source.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    missing_target = tmp_path / "absent"
    destination.symlink_to(missing_target, target_is_directory=True)
    sentinel = source / "sentinel"
    data = b"legacy-only\x00\xff"
    if child == "file":
        sentinel.write_bytes(data)
    elif child == "link":
        sentinel.symlink_to("legacy-only")
    canonical_sentinel = b'{"canonical": "keep"}\n'
    (canonical / "config.json").write_bytes(canonical_sentinel)
    (legacy / "config.json").write_bytes(canonical_sentinel)

    result = subprocess.run(
        [sys.executable, "-m", "tokenpak.cli", "home", "migrate", "--apply", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 1, result.stdout
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["outcome"] == "incomplete"
    assert report["receipt"] == "written"
    assert report["unresolved"] == [
        {
            "path": relative,
            "detail": "canonical entry is a broken symbolic link; nothing copied",
            "legacy_copy": None,
        }
    ]
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "incomplete"
    assert receipt["unresolved"] == report["unresolved"]
    assert _paths.is_split_home()
    assert _paths.is_migration_incomplete()
    assert not _paths.is_migrated_home()
    assert destination.readlink() == missing_target
    assert not missing_target.exists()
    assert not destination.with_name(destination.name + ".legacy").exists()
    assert (canonical / "config.json").read_bytes() == canonical_sentinel
    assert (legacy / "config.json").read_bytes() == canonical_sentinel
    assert list(source.iterdir()) == ([sentinel] if child else [])
    if child == "file":
        assert sentinel.read_bytes() == data
    elif child == "link":
        assert sentinel.readlink() == Path("legacy-only")


def test_apply_writes_through_working_directory_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "TOKENPAK_PORT": "0",
    }
    legacy = tmp_path / ".tokenpak"
    canonical = tmp_path / ".tpk"
    source = legacy / "data"
    source.mkdir(parents=True)
    canonical.mkdir()
    target = tmp_path / "existing-directory"
    target.mkdir()
    destination = canonical / "data"
    destination.symlink_to(target, target_is_directory=True)
    data = b"legacy-only\x00\xff"
    (source / "sentinel").write_bytes(data)
    target_sentinel = b"existing target data"
    (target / "existing").write_bytes(target_sentinel)
    canonical_sentinel = b'{"canonical": "keep"}\n'
    (canonical / "config.json").write_bytes(canonical_sentinel)
    (legacy / "config.json").write_bytes(canonical_sentinel)

    result = subprocess.run(
        [sys.executable, "-m", "tokenpak.cli", "home", "migrate", "--apply", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["outcome"] == "complete"
    assert report["receipt"] == "written"
    assert report["unresolved"] == []
    receipt = _paths.read_migration_receipt()
    assert receipt["status"] == "complete"
    assert receipt["unresolved"] == []
    assert destination.is_symlink()
    assert destination.readlink() == target
    assert (target / "sentinel").read_bytes() == data
    assert (target / "existing").read_bytes() == target_sentinel
    assert (source / "sentinel").read_bytes() == data
    assert (canonical / "config.json").read_bytes() == canonical_sentinel
    assert (legacy / "config.json").read_bytes() == canonical_sentinel
