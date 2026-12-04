# SPDX-License-Identifier: Apache-2.0
"""Migration through real directory symlinks and NTFS junctions."""

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak import _paths
from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.cli.exit_codes import EXIT_FAILURE


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", " ")
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *args, **kwargs: [])
    legacy = tmp_path / ".tokenpak"
    legacy.mkdir()
    return legacy, tmp_path / ".tpk"


def make_junction(link, target):
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(target)],
        check=True,
        capture_output=True,
    )
    assert link.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT


@pytest.fixture(params=["symlink", "junction"])
def directory_link(request):
    if request.param == "junction":
        if os.name != "nt":
            pytest.skip("NTFS junctions require Windows")
        return make_junction

    def make_symlink(link, target):
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                pytest.skip("Windows symlink creation requires additional privileges")
            raise
        assert link.is_symlink()

    return make_symlink


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_dangling_canonical_home(homes, directory_link, apply, as_json, capsys, monkeypatch):
    legacy, canonical = homes
    source = legacy / "config.json"
    source.write_bytes(b'{"port": 8765}')
    target = canonical.with_name("target")
    target.mkdir()
    directory_link(canonical, target)
    target.rmdir()
    before = os.readlink(canonical)
    assert not canonical.exists()

    def unexpected_probe(*args, **kwargs):
        pytest.fail("a dangling canonical home should be rejected before the idle probe")

    monkeypatch.setattr(home_migrate, "busy_reasons", unexpected_probe)
    code = cmd_home_migrate(argparse.Namespace(apply=apply, as_json=as_json))
    output = capsys.readouterr()

    assert os.readlink(canonical) == before
    assert not target.exists()
    assert source.read_bytes() == b'{"port": 8765}'
    assert sorted(p.name for p in legacy.iterdir()) == ["config.json"]
    assert code == (EXIT_FAILURE if apply else 0)
    if as_json:
        result = json.loads(output.out)
        assert result["outcome"] == ("incomplete" if apply else "planned")
        assert result["summary"] == {"CONFLICT": 1}
        assert result["receipt"] is None
        assert "dangling" in result["items"][0]["detail"]
    else:
        assert "CONFLICT" in output.out
        assert "dangling" in output.out
        assert str(canonical) in output.out
        assert "Restore the target or repair the link before retrying." in output.out


@pytest.mark.skipif(sys.platform != "linux", reason="Linux reports ENOTDIR for this link target")
def test_canonical_link_target_has_a_file_parent(homes, capsys):
    legacy, canonical = homes
    (legacy / "config.json").write_text("{}", encoding="utf-8")
    target_parent = canonical.with_name("file-parent")
    target_parent.touch()
    canonical.symlink_to(target_parent / "child", target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        canonical.stat()

    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["summary"] == {"CONFLICT": 1}


def test_canonical_root_probe_leaves_other_stat_errors_to_migration(homes, capsys, monkeypatch):
    legacy, canonical = homes
    (legacy / "config.json").write_text("{}", encoding="utf-8")
    original_stat = Path.stat

    def deny_root_stat(path, *args, **kwargs):
        if path == canonical:
            raise PermissionError("stat denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_root_stat)
    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["summary"] == {"COPY": 1}


def test_working_canonical_home_link(homes, directory_link, capsys):
    legacy, canonical = homes
    source = legacy / "config.json"
    source.write_bytes(b'{"port": 8765}')
    target = canonical.with_name("target")
    target.mkdir()
    directory_link(canonical, target)
    before = os.readlink(canonical)

    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["summary"] == {"COPY": 1}
    assert list(target.iterdir()) == []

    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["outcome"] == "complete"
    assert result["receipt"] == "written"
    assert os.readlink(canonical) == before
    assert (target / source.name).read_bytes() == source.read_bytes() == b'{"port": 8765}'


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions require Windows")
@pytest.mark.parametrize("location", ["legacy", "canonical-directory", "canonical-file"])
def test_dangling_state_junction(homes, location, capsys):
    legacy, canonical = homes
    canonical.mkdir()
    if location == "legacy":
        junction = legacy / "companion"
        source = legacy / "config.json"
    elif location == "canonical-directory":
        junction = canonical / "companion"
        source = legacy / "companion" / "settings.json"
        source.parent.mkdir()
    else:
        junction = canonical / "config.json"
        source = legacy / "config.json"

    source.write_bytes(b'{"port": 8765}')
    target = canonical.with_name("target")
    target.mkdir()
    make_junction(junction, target)
    target.rmdir()
    before = os.readlink(junction)

    for apply in (False, True):
        code = cmd_home_migrate(argparse.Namespace(apply=apply, as_json=True))
        output = capsys.readouterr()
        assert os.readlink(junction) == before
        assert not target.exists()
        assert source.read_bytes() == b'{"port": 8765}'
        assert code == (EXIT_FAILURE if apply else 0)
        result = json.loads(output.out)
        assert result["summary"]["CONFLICT"] == 1
        assert result["unresolved"][0]["path"] == junction.name
        assert result["unresolved"][0]["legacy_copy"] is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux symlink regression")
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux symlink regression")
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
