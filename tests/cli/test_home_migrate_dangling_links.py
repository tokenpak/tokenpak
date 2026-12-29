# SPDX-License-Identifier: Apache-2.0
"""Migration through real directory symlinks and NTFS junctions."""

import argparse
import contextlib
import errno
import json
import os
import sqlite3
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
def directory_link(request, directory_symlink):
    if request.param == "junction":
        if os.name != "nt":
            pytest.skip("NTFS junctions require Windows")
        return make_junction
    return directory_symlink


@pytest.fixture
def directory_symlink():
    def make_symlink(link, target):
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                pytest.skip("Windows symlink creation requires additional privileges")
            raise
        assert link.is_symlink()

    return make_symlink


@pytest.fixture
def migrate_cli(homes, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "TOKENPAK_PORT": "0",
    }

    def run(mode):
        return subprocess.run(
            [sys.executable, "-m", "tokenpak.cli", "home", "migrate", mode, "--json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return run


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
def test_apply_reports_dangling_directory_link(homes, migrate_cli, relative, child):
    legacy, canonical = homes
    source = legacy / relative
    destination = canonical / relative
    source.mkdir(parents=True)
    destination.parent.mkdir(parents=True)
    missing_target = canonical.with_name("absent")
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

    result = migrate_cli("--apply")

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


@pytest.mark.parametrize("has_receipt", [False, True], ids=["no-receipt", "existing-receipt"])
def test_dry_run_preserves_dangling_directory_link(
    homes, directory_symlink, migrate_cli, has_receipt
):
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "data"
    source.mkdir()
    (source / "sentinel").write_bytes(b"legacy-only")
    config = b'{"port": 8765}\n'
    (legacy / "config.json").write_bytes(config)
    (canonical / "config.json").write_bytes(config)
    copy_source = legacy / "alert_state.json"
    copy_source.write_bytes(b'{"example": true}\n')
    destination = canonical / "data"
    missing_target = canonical.with_name("absent")
    directory_symlink(destination, missing_target)
    link_before = destination.readlink()
    assert not destination.exists()

    receipt = _paths.migration_receipt_path()
    receipt_bytes = b'{"status": "complete", "unresolved": [], "summary": {"COPY": 1}}\n'
    if has_receipt:
        receipt.write_bytes(receipt_bytes)
    canonical_entries_before = set(canonical.iterdir())
    state_before = (
        _paths.is_split_home(),
        _paths.is_migrated_home(),
        _paths.is_migration_incomplete(),
    )
    assert state_before == (True, has_receipt, False)

    result = migrate_cli("--dry-run")

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["applied"] is False
    assert report["outcome"] == "planned"
    assert report["receipt"] is None
    assert report["summary"]["COPY"] == 1
    assert report["unresolved"] == [
        {
            "path": "data",
            "detail": "canonical entry is a broken symbolic link; nothing copied",
            "legacy_copy": None,
        }
    ]
    assert destination.is_symlink()
    assert destination.readlink() == link_before
    assert not missing_target.exists()
    assert set(canonical.iterdir()) == canonical_entries_before
    assert (
        (canonical / "config.json").read_bytes() == (legacy / "config.json").read_bytes() == config
    )
    assert set(legacy.iterdir()) == {source, legacy / "config.json", copy_source}
    assert list(source.iterdir()) == [source / "sentinel"]
    assert (source / "sentinel").read_bytes() == b"legacy-only"
    assert copy_source.read_bytes() == b'{"example": true}\n'
    if has_receipt:
        assert receipt.read_bytes() == receipt_bytes
    else:
        assert not receipt.exists()
    assert (
        _paths.is_split_home(),
        _paths.is_migrated_home(),
        _paths.is_migration_incomplete(),
    ) == state_before


@pytest.mark.parametrize("layout", ["absolute", "relative", "nested", "chained"])
def test_apply_writes_through_working_directory_link(homes, directory_symlink, migrate_cli, layout):
    legacy, canonical = homes
    relative_path = Path("data/nested") if layout == "nested" else Path("data")
    source = legacy / relative_path
    source.mkdir(parents=True)
    destination = canonical / relative_path
    destination.parent.mkdir(parents=True)
    target = canonical.with_name("existing-directory")
    target.mkdir()
    link_target = target
    if layout == "relative":
        link_target = Path("..") / target.name
    elif layout == "nested":
        assert destination.parent == canonical / "data"
        assert not destination.parent.is_symlink()
    elif layout == "chained":
        link_target = canonical.with_name("intermediate")
        directory_symlink(link_target, target)
        intermediate_before = link_target.readlink()
        assert link_target.resolve(strict=True) == target.resolve()
    directory_symlink(destination, link_target)
    link_before = destination.readlink()
    assert link_before.is_absolute() == (layout != "relative")
    if layout == "relative":
        assert link_before == link_target
    else:
        assert link_before.parent.resolve() / link_before.name == link_target
    assert destination.resolve(strict=True) == target.resolve()
    assert not _paths.migration_receipt_path().exists()
    data = b"legacy-only\x00\xff"
    (source / "sentinel").write_bytes(data)
    target_sentinel = b"existing target data"
    (target / "existing").write_bytes(target_sentinel)
    canonical_sentinel = b'{"canonical": "keep"}\n'
    (canonical / "config.json").write_bytes(canonical_sentinel)
    (legacy / "config.json").write_bytes(canonical_sentinel)

    result = migrate_cli("--apply")

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["outcome"] == "complete"
    assert report["receipt"] == "written"
    assert report["unresolved"] == []
    receipt = _paths.read_migration_receipt()
    assert receipt is not None
    assert receipt["status"] == "complete"
    assert receipt["unresolved"] == []
    assert _paths.is_migrated_home()
    assert destination.is_symlink()
    assert destination.readlink() == link_before
    if layout == "chained":
        assert link_target.is_symlink()
        assert link_target.readlink() == intermediate_before
    assert (target / "sentinel").read_bytes() == data
    assert (target / "existing").read_bytes() == target_sentinel
    assert (source / "sentinel").read_bytes() == data
    assert (canonical / "config.json").read_bytes() == canonical_sentinel
    assert (legacy / "config.json").read_bytes() == canonical_sentinel


def _apply(capsys, *, apply=True):
    code = cmd_home_migrate(argparse.Namespace(apply=apply, as_json=True))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture(params=["copy", "sqlite", "side-copy", "yaml", "virtual"])
def staged(request, homes):
    """One item of each kind that is written to a temporary name first."""
    legacy, canonical = homes
    canonical.mkdir()
    kind = request.param
    name = {"sqlite": "telemetry.db", "virtual": "telemetry.db", "yaml": "config.yaml"}.get(
        kind, "alert_state.json"
    )
    ddl = {
        "sqlite": "CREATE TABLE records (value)",
        "virtual": "CREATE VIRTUAL TABLE records USING fts5(value)",
    }
    for home in (legacy, canonical):
        if home is canonical and kind in ("copy", "sqlite"):
            continue
        if kind in ddl:
            with contextlib.closing(sqlite3.connect(home / name)) as db, db:
                db.execute(ddl[kind])
                db.execute("INSERT INTO records VALUES (?)", (home.name,))
        elif kind == "yaml":
            (home / name).write_text("a: 1\n" + ("b: 2\n" if home is legacy else ""))
        else:
            (home / name).write_text(json.dumps({"home": home.name}))
    written = name + (".legacy" if kind in ("side-copy", "virtual") else "")
    code = EXIT_FAILURE if written != name else 0
    return canonical / written, canonical / f".{written}.migrate-tmp", code


@pytest.mark.parametrize("occupant", ["file", "directory", "file-link", "dangling-link"])
def test_occupied_temporary_name_is_left_alone(staged, tmp_path, capsys, occupant):
    written, stage, expected = staged
    outside = tmp_path / "outside"
    if occupant == "directory":
        stage.mkdir()
        (stage / "keep").write_bytes(b"mine")
    elif occupant == "file":
        stage.write_bytes(b"mine")
    else:
        if occupant == "file-link":
            outside.write_bytes(b"mine")
        try:
            stage.symlink_to(outside)
        except OSError:
            pytest.skip("symbolic links are not available")
    before = stage.lstat().st_ino
    code, _ = _apply(capsys)
    assert not outside.exists() or outside.read_bytes() == b"mine"
    assert outside.exists() == (occupant == "file-link")
    assert stage.lstat().st_ino == before
    if occupant == "file":
        assert stage.read_bytes() == b"mine"
    elif occupant == "directory":
        assert (stage / "keep").read_bytes() == b"mine"
    assert code == expected
    assert written.is_file() and not written.is_symlink()
    assert list(written.parent.glob(".*.migrate-tmp")) == [stage]


def test_failed_write_leaves_no_temporary_file(staged, monkeypatch, capsys):
    written, stage, _ = staged
    before = written.read_bytes() if written.exists() else None
    real = os.replace

    def full(source, target):
        if Path(target) == written:
            raise OSError(errno.ENOSPC, "disk full", str(target))
        return real(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", full)
        code, report = _apply(capsys)
    assert code == EXIT_FAILURE and "disk full" in report["unresolved"][0]["detail"]
    assert (written.read_bytes() if written.exists() else None) == before
    assert list(written.parent.glob(".*.migrate-tmp")) == []


@pytest.mark.parametrize("location", ["canonical-home", "legacy-home", "canonical-entry"])
def test_link_loop_is_reported_and_kept(homes, directory_link, capsys, location):
    legacy, canonical = homes
    source = legacy / "alert_state.json"
    if location == "canonical-home":
        link = canonical
        source.write_text("{}")
    elif location == "legacy-home":
        legacy.rmdir()
        link = legacy
    else:
        canonical.mkdir()
        link = canonical / source.name
        source.write_text("{}")
    directory_link(link, link)
    before = os.readlink(link)
    for apply in (False, True):
        code, report = _apply(capsys, apply=apply)
        assert os.readlink(link) == before
        assert code == (EXIT_FAILURE if apply else 0)
        [conflict] = report["unresolved"]
        assert conflict["path"] == (source.name if "entry" in location else ".")
    if location != "legacy-home":
        assert source.read_text() == "{}"


def test_dangling_legacy_home_is_not_an_absent_home(homes, directory_link, tmp_path, capsys):
    legacy, canonical = homes
    target = tmp_path / "unmounted"
    legacy.rename(target)
    directory_link(legacy, target)
    target.rename(tmp_path / "elsewhere")
    code, report = _apply(capsys)
    assert code == EXIT_FAILURE and report["receipt"] is None
    assert report["unresolved"][0]["detail"] == "legacy home is a dangling link or junction"
    assert not canonical.exists() and os.path.lexists(legacy)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=False)) == EXIT_FAILURE
    assert f"CONFLICT  {legacy}  legacy home" in capsys.readouterr().out


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions require Windows")
@pytest.mark.parametrize("target", ["outside", "itself"])
def test_legacy_junction_is_not_followed(homes, tmp_path, capsys, target):
    """A junction can lead out of the home, or back up into it without end."""
    legacy, canonical = homes
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("not TokenPak data")
    (legacy / "companion").mkdir()
    (legacy / "companion" / "a.txt").write_text("state")
    junction = legacy / "companion" / "j"
    make_junction(junction, outside if target == "outside" else legacy / "companion")
    for _ in range(2):  # A second run is safe and says the same.
        code, report = _apply(capsys)
        assert code == EXIT_FAILURE
        [conflict] = report["unresolved"]
        assert conflict["path"] == "companion/j" and "not followed" in conflict["detail"]
        assert [p.name for p in (canonical / "companion").iterdir()] == ["a.txt"]
    assert junction.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    assert (outside / "private.txt").read_text() == "not TokenPak data"
