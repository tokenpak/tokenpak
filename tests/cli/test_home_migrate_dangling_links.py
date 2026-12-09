# SPDX-License-Identifier: Apache-2.0
"""Migration through real directory symlinks and NTFS junctions."""

import argparse
import errno
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _paths
from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_FAILURE

_real_busy_reasons = home_migrate.busy_reasons


@pytest.mark.parametrize("failure", ["eloop", "windows-loop", "not-directory"])
def test_invalid_target_error_reports_existing_entry(tmp_path, monkeypatch, failure):
    path = tmp_path / "entry"
    path.touch()
    if failure == "not-directory":
        error = NotADirectoryError(errno.ENOTDIR, "invalid directory target", str(path))
        error.winerror = 267
    else:
        error = OSError(errno.ELOOP if failure == "eloop" else errno.EINVAL, "loop", str(path))
        if failure == "windows-loop":
            error.winerror = 1921
    original = Path.stat

    def invalid(candidate, *args, **kwargs):
        if candidate == path:
            raise error
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", invalid)
    with pytest.raises(home_migrate._UnsafeLink) as raised:
        home_migrate._check_entry_link(path, path.name, "canonical entry")
    assert raised.value.item.path == path.name
    assert ("not a directory" if failure == "not-directory" else "loop") in raised.value.item.detail


def test_absent_stage_and_unclassified_entry(tmp_path, monkeypatch):
    missing = tmp_path / "missing"
    home_migrate._check_staging_path(missing, tmp_path)
    present = tmp_path / "present"
    present.touch()
    stat_path = Path.stat

    def denied(path, *args, **kwargs):
        if path == present:
            raise PermissionError(errno.EACCES, "access denied", str(path))
        return stat_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    home_migrate._check_entry_link(present, present.name, "canonical entry")


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("preflight", [False, True])
def test_processing_stops_only_for_apply_or_reports_busy(homes, monkeypatch, apply, preflight):
    legacy, canonical = homes
    ctx = home_migrate._Ctx(legacy, canonical, apply, legacy.parent, "", checking_links=preflight)
    item = home_migrate._StageConflict(".stage", home_migrate.CONFLICT, "occupied")

    def stop(*args):
        raise home_migrate._UnsafeLink(item)

    monkeypatch.setattr(home_migrate, "_process_entry", stop)
    if apply:
        with pytest.raises(home_migrate._ApplyStopped):
            home_migrate._process(legacy, canonical, ".", ctx)
    else:
        home_migrate._process(legacy, canonical, ".", ctx)
    assert ctx.items == [item]

    def busy(*args):
        raise home_migrate._Busy("SQLite busy")

    monkeypatch.setattr(home_migrate, "_process_entry", busy)
    if preflight:
        home_migrate._process(legacy, canonical, ".", ctx)
    else:
        with pytest.raises(home_migrate._Busy, match="SQLite busy"):
            home_migrate._process(legacy, canonical, ".", ctx)


@pytest.mark.parametrize("result", [0, 0x80, 0x102, 0xFFFFFFFF, "create-fails"])
def test_windows_migration_mutex_releases_resources(tmp_path, monkeypatch, result):
    """API contract only; native cross-process coverage uses migrate_cli on Windows."""
    import ctypes

    calls = []

    class Call:
        def __init__(self, name, value):
            self.name, self.value = name, value

        def __call__(self, *args):
            calls.append((self.name, args))
            return self.value

    kernel = SimpleNamespace(
        CreateMutexW=Call("create", 0 if result == "create-fails" else 42),
        WaitForSingleObject=Call("wait", result),
        ReleaseMutex=Call("release", True),
        CloseHandle=Call("close", True),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(
        ctypes, "WinError", lambda code: PermissionError(code, "denied"), raising=False
    )
    if result in (0, 0x80):
        with home_migrate._windows_migration_lock(tmp_path):
            assert [name for name, _ in calls] == ["create", "wait"]
        assert [name for name, _ in calls] == ["create", "wait", "release", "close"]
    else:
        expected = BlockingIOError if result == 0x102 else PermissionError
        with pytest.raises(expected) as error:
            with home_migrate._windows_migration_lock(tmp_path):
                pytest.fail("an unacquired mutex must not admit a writer")
        assert error.value.errno == (errno.EAGAIN if result == 0x102 else 5)
        assert [name for name, _ in calls] == (
            ["create"] if result == "create-fails" else ["create", "wait", "close"]
        )
    assert calls[0][1][2].startswith("Global\\TokenPakHomeMigration-")
    assert list(tmp_path.iterdir()) == []


def test_staging_refuses_reparse_file(tmp_path, monkeypatch):
    path = tmp_path / ".config.json.migrate-tmp"
    path.write_bytes(b"occupied")
    original = Path.lstat

    def entry(candidate, *args, **kwargs):
        if candidate == path:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=1)
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", entry)
    with pytest.raises(home_migrate._UnsafeLink) as raised:
        home_migrate._check_staging_path(path, tmp_path)
    assert raised.value.item.path == path.name
    assert "occupied" in raised.value.item.detail
    assert path.read_bytes() == b"occupied"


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
        **{key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")},
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "TOKENPAK_PORT": "0",
    }

    def run(mode, *, profile=tmp_path):
        return subprocess.run(
            [sys.executable, "-m", "tokenpak.cli", "home", "migrate", mode, "--json"],
            cwd=tmp_path,
            env={**env, "HOME": str(profile), "USERPROFILE": str(profile)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return run


@pytest.fixture(params=["file-symlink", "directory-symlink", "junction"])
def staging_link(request, directory_symlink):
    if request.param == "directory-symlink":
        return directory_symlink
    if request.param == "junction":
        if os.name != "nt":
            pytest.skip("NTFS junctions require Windows")
        return make_junction

    def make_file_link(link, target):
        try:
            link.symlink_to(target)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                pytest.skip("Windows symlink creation requires additional privileges")
            raise

    return make_file_link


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


@pytest.mark.parametrize("location", ["home", "entry", "legacy-entry", "legacy-home"])
@pytest.mark.parametrize("problem", ["loop", "file-target"])
def test_invalid_state_link(homes, migrate_cli, directory_link, location, problem):
    legacy, canonical = homes
    if problem == "file-target" and directory_link is not make_junction:
        pytest.skip("a junction requires a directory target")
    source = legacy / "config.json"
    if location != "home":
        canonical.mkdir()
        (canonical / "canonical-only").write_bytes(b"canonical data")
    link = {
        "home": canonical,
        "legacy-home": legacy,
        "legacy-entry": source,
        "entry": canonical / source.name,
    }[location]
    if location == "legacy-home":
        legacy.rmdir()
    elif source != link:
        source.write_bytes(b'{"legacy": true}')
    target = canonical.with_name("target")
    if problem == "loop":
        directory_link(link, link)
    else:
        target.mkdir()
        directory_link(link, target)
        target.rmdir()
        target.write_bytes(b"junction target is a file")
    before = link.readlink()
    with pytest.raises(OSError) as raised:
        link.stat()
    if os.name == "nt":
        assert raised.value.winerror == (1921 if problem == "loop" else 267)
    elif problem == "loop":
        assert raised.value.errno == errno.ELOOP
    receipt = canonical / _paths.MIGRATION_RECEIPT
    receipt_bytes = b'{"status":"complete"}\n'
    if location != "home":
        receipt.write_bytes(receipt_bytes)
    for mode in ("--dry-run", "--apply", "--apply"):
        result = migrate_cli(mode)
        assert result.returncode == (0 if mode == "--dry-run" else EXIT_FAILURE), result.stderr
        assert result.stderr == ""
        report = json.loads(result.stdout)
        assert report["summary"] == {"CONFLICT": 1}
        assert report["receipt"] is None
        assert report["items"][0]["path"] == ("." if "home" in location else "config.json")
        assert ("loop" if problem == "loop" else "not a directory") in report["items"][0]["detail"]
        assert link.readlink() == before
        if source != link and location != "legacy-home":
            assert source.read_bytes() == b'{"legacy": true}'
        if problem == "file-target":
            assert target.read_bytes() == b"junction target is a file"
        if location != "home":
            assert receipt.read_bytes() == receipt_bytes
            assert (canonical / "canonical-only").read_bytes() == b"canonical data"


@pytest.fixture
def staged_migration(homes, stage):
    legacy, canonical = homes
    canonical.mkdir()
    (canonical / "canonical-only").write_bytes(b"canonical data")
    name = {
        "copy": "config.json",
        "sqlite": "telemetry.db",
        "side-copy": "config.json",
        "yaml": "config.yaml",
        "yaml-side": "config.yaml",
        "virtual": "telemetry.db",
    }[stage]
    source = legacy / name
    dest = canonical / name
    if stage in {"sqlite", "virtual"}:
        paths = [source, dest] if stage == "virtual" else [source]
        for index, path in enumerate(paths):
            db = sqlite3.connect(path)
            try:
                if stage == "virtual":
                    db.execute("CREATE VIRTUAL TABLE records USING fts5(value)")
                else:
                    db.execute("CREATE TABLE records (value)")
                db.execute("INSERT INTO records VALUES (?)", (index,))
                db.commit()
            finally:
                db.close()
    elif stage in {"yaml", "yaml-side"}:
        source.write_bytes(b"key: keep\nnew_key: add\n")
        dest.write_bytes(b"key: canonical\n" if stage == "yaml-side" else b"key: keep\n")
    else:
        source.write_bytes(b'{"legacy": true}')
        if stage == "side-copy":
            dest.write_bytes(b'{"canonical": true}')
    prior_source = source.read_bytes()
    prior_dest = dest.read_bytes() if dest.exists() else None
    receipt = canonical / _paths.MIGRATION_RECEIPT
    prior_receipt = b'{"status":"complete"}\n'
    receipt.write_bytes(prior_receipt)
    suffix = ".legacy" if stage in {"side-copy", "virtual", "yaml-side"} else ""
    staging = dest.with_name(f".{dest.name}{suffix}.migrate-tmp")
    return source, dest, receipt, staging, prior_source, prior_dest, prior_receipt


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
def test_dangling_staging_link(homes, migrate_cli, staging_link, staged_migration):
    _, canonical = homes
    source, dest, receipt, staging, prior_source, prior_dest, prior_receipt = staged_migration
    target = canonical.with_name("missing")
    target.mkdir()
    staging_link(staging, target)
    target.rmdir()
    before = staging.readlink()
    with pytest.raises(FileNotFoundError) as raised:
        staging.stat()
    if os.name == "nt":
        assert raised.value.winerror == 2

    for mode in ("--dry-run", "--apply", "--apply"):
        result = migrate_cli(mode)
        assert result.returncode == (0 if mode == "--dry-run" else EXIT_FAILURE), result.stderr
        assert result.stderr == ""
        report = json.loads(result.stdout)
        assert report["summary"] == {"CONFLICT": 1}
        assert report["receipt"] is None
        assert report["items"][0]["path"] == staging.name
        assert "dangling" in report["items"][0]["detail"]
        assert staging.readlink() == before
        assert not target.exists()
        assert source.read_bytes() == prior_source
        assert (dest.read_bytes() if dest.exists() else None) == prior_dest
        assert receipt.read_bytes() == prior_receipt
        assert (canonical / "canonical-only").read_bytes() == b"canonical data"
        assert not (canonical / "backups").exists()


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
@pytest.mark.parametrize("linked", [False, True])
def test_occupied_staging_directory(migrate_cli, directory_link, staged_migration, stage, linked):
    source, dest, receipt, staging, prior_source, prior_dest, prior_receipt = staged_migration
    target = staging.with_name("stage-target") if linked else staging
    target.mkdir()
    sentinel = target / "keep"
    sentinel.write_bytes(b"occupied")
    if linked:
        directory_link(staging, target)
    before = staging.lstat().st_mode, sentinel.stat().st_mode
    link_target = staging.readlink() if linked else None

    for mode in ("--dry-run", "--apply"):
        result = migrate_cli(mode)
        assert result.returncode == (0 if mode == "--dry-run" else EXIT_FAILURE)
        report = json.loads(result.stdout)
        assert report["outcome"] != "complete"
        assert report["unresolved"][0]["path"] == staging.name
        assert "occupied" in report["unresolved"][0]["detail"]
        assert (staging.lstat().st_mode, sentinel.stat().st_mode) == before
        assert sentinel.read_bytes() == b"occupied"
        if linked:
            assert staging.readlink() == link_target
        assert source.read_bytes() == prior_source
        assert receipt.read_bytes() == prior_receipt
        assert (dest.read_bytes() if dest.exists() else None) == prior_dest


def test_absent_destination_and_staging_paths(homes, migrate_cli):
    legacy, canonical = homes
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')

    for mode, outcome in (("--dry-run", "planned"), ("--apply", "complete")):
        result = migrate_cli(mode)
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["summary"] == {"COPY": 1}
        assert report["outcome"] == outcome
        assert canonical.exists() == (mode == "--apply")

    assert (canonical / source.name).read_bytes() == source.read_bytes() == b'{"legacy": true}'


@pytest.mark.parametrize("temporary_name", [".config.json.migrate-tmp"])
@pytest.mark.parametrize("probe", ["stat", "lstat"])
def test_denied_staging_probe_preserves_receipt(homes, temporary_name, probe, monkeypatch, capsys):
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    receipt = canonical / _paths.MIGRATION_RECEIPT
    prior = b'{"status":"complete"}\n'
    receipt.write_bytes(prior)
    staging = canonical / temporary_name
    original_stat = getattr(Path, probe)

    def stat_path(path, *args, **kwargs):
        if path == staging and (probe == "lstat" or kwargs.get("follow_symlinks", True)):
            raise PermissionError(errno.EACCES, "probe denied", str(path))
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, probe, stat_path)
    for apply in (False, True, True):
        code = cmd_home_migrate(argparse.Namespace(apply=apply, as_json=True))
        assert code == (EXIT_FAILURE if apply else 0)
        report = json.loads(capsys.readouterr().out)
        assert report["items"][0]["path"] == temporary_name
        assert "probe denied" in report["items"][0]["detail"]
        assert report["receipt"] is None
        assert receipt.read_bytes() == prior
        assert not (canonical / source.name).exists()
        assert source.read_bytes() == b'{"legacy": true}'

    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *args, **kwargs: ["SQLite is locked"])
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_BUSY
    assert "SQLite is locked" in capsys.readouterr().err
    assert receipt.read_bytes() == prior


def test_apply_with_missing_legacy_home_does_not_create_a_lock(homes, migrate_cli):
    legacy, canonical = homes
    legacy.rmdir()

    result = migrate_cli("--apply")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["message"] == "nothing to migrate"
    assert not canonical.exists()
    assert not (legacy.parent / ".tpk-home-migrate.lock").exists()


@pytest.mark.parametrize("shared_target", [False, True])
def test_apply_holds_lock_across_state_and_receipt_writes(
    homes, migrate_cli, directory_link, shared_target, monkeypatch, capsys
):
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    dest = canonical / source.name
    receipt = canonical / _paths.MIGRATION_RECEIPT
    profile = canonical.parent
    if shared_target:
        profile = canonical.with_name("other-profile")
        profile.mkdir()
        directory_link(profile / canonical.name, canonical)
        directory_link(profile / legacy.name, legacy)
    original_replace = os.replace
    refused = []

    def replace(src, dst):
        if Path(dst) in (dest, receipt):
            before = Path(src).read_bytes()
            result = migrate_cli("--apply", profile=profile)
            refused.append(result)
            assert Path(src).read_bytes() == before
            assert not receipt.exists()
        original_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "complete"
    assert len(refused) == 2
    for result in refused:
        assert result.returncode == EXIT_BUSY, result.stderr
        assert "migration lock" in result.stderr
    assert dest.read_bytes() == source.read_bytes() == b'{"legacy": true}'
    assert _paths.read_migration_receipt()["status"] == "complete"
    assert migrate_cli("--apply").returncode == 0


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="requires non-root POSIX filesystem permissions",
)
def test_apply_to_writable_target_under_read_only_parent(homes, migrate_cli, directory_symlink):
    legacy, canonical = homes
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    outer = canonical.with_name("restricted")
    target = outer / "canonical"
    target.mkdir(parents=True)
    directory_symlink(canonical, target)
    outer.chmod(0o500)
    try:
        result = migrate_cli("--apply")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["outcome"] == "complete"
        assert canonical.readlink() == target
        assert (target / source.name).read_bytes() == source.read_bytes()
    finally:
        outer.chmod(0o700)


def test_apply_cannot_list_legacy_before_writing(homes, monkeypatch, capsys):
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    receipt = canonical / _paths.MIGRATION_RECEIPT
    prior = b'{"status":"complete"}\n'
    receipt.write_bytes(prior)
    original_iterdir = Path.iterdir

    def iterdir(path):
        if path == legacy:
            raise PermissionError(errno.EACCES, "listing denied", str(path))
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    error = capsys.readouterr().err
    assert "listing denied" in error
    assert ".tokenpak" in error
    assert not (canonical / source.name).exists()
    assert receipt.read_bytes() == prior
    assert source.read_bytes() == b'{"legacy": true}'


@pytest.mark.parametrize("dangling", [False, True])
def test_apply_refuses_link_at_migration_lock(homes, migrate_cli, directory_link, dangling):
    legacy, canonical = homes
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    lock = canonical.parent / ".tpk-home-migrate.lock"
    target = canonical.with_name("lock-target")
    target.mkdir()
    directory_link(lock, target)
    if dangling:
        target.rmdir()
    before = lock.readlink()

    dry_run = migrate_cli("--dry-run")
    assert dry_run.returncode == 0
    result = migrate_cli("--apply")
    assert result.returncode == EXIT_BUSY
    assert lock.name in result.stderr
    assert "migration lock must be a regular file" in result.stderr
    assert lock.readlink() == before
    assert target.exists() is not dangling
    assert not canonical.exists()
    assert source.read_bytes() == b'{"legacy": true}'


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


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
def test_stage_occupied_after_planning_preserves_receipt(
    staged_migration, staging_link, monkeypatch, capsys
):
    source, dest, receipt, staging, old_source, old_dest, old_receipt = staged_migration
    target = staging.parent.with_name("late-missing")
    build = home_migrate._build

    def plan(*args, **kwargs):
        result = build(*args, **kwargs)
        if kwargs.get("checking_links"):
            target.mkdir()
            staging_link(staging, target)
            target.rmdir()
        return result

    monkeypatch.setattr(home_migrate, "_build", plan)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["receipt"] is None
    assert report["unresolved"][0]["path"] == staging.name
    assert "dangling" in report["unresolved"][0]["detail"]
    assert receipt.read_bytes() == old_receipt
    assert source.read_bytes() == old_source
    assert (dest.read_bytes() if dest.exists() else None) == old_dest
    assert staging.readlink()
    assert not target.exists()


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
@pytest.mark.parametrize(
    "obstacle",
    [
        "dangling",
        "loop",
        "directory",
        "working-link",
        "invalid-target",
        "denied-stat",
        "denied-lstat",
    ],
)
def test_stage_rechecked_at_write(
    staged_migration, staging_link, stage, obstacle, monkeypatch, capsys
):
    source, dest, receipt, staging, old_source, old_dest, old_receipt = staged_migration
    if obstacle == "invalid-target" and staging_link is not make_junction:
        pytest.skip("requires an NTFS junction to a directory replaced by a file")
    target = staging.parent.with_name("write-time-missing")
    name = "_backup" if stage in {"yaml", "virtual"} else "_mkdirs"
    original = getattr(home_migrate, name)
    expected = (
        dest.with_name(dest.name + ".legacy")
        if stage == "virtual"
        else dest
        if stage == "yaml"
        else staging.parent
    )
    placed = False
    link_target = None
    if obstacle.startswith("denied-"):
        method = obstacle.removeprefix("denied-")
        inspect = getattr(Path, method)

        def inspect_path(path, *args, **kwargs):
            if placed and path == staging:
                raise PermissionError(errno.EACCES, "staging inspection denied", str(path))
            return inspect(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, inspect_path)

    def before_write(path, *args, **kwargs):
        nonlocal placed, link_target
        result = original(path, *args, **kwargs)
        if path == expected and not placed:
            if obstacle == "dangling":
                target.mkdir()
                staging_link(staging, target)
                target.rmdir()
                link_target = staging.readlink()
            elif obstacle == "loop":
                staging_link(staging, staging)
                link_target = staging.readlink()
            elif obstacle == "directory":
                staging.mkdir()
                (staging / "sentinel").write_bytes(b"keep")
            elif obstacle in {"working-link", "invalid-target"}:
                target.mkdir()
                staging_link(staging, target)
                link_target = staging.readlink()
                if obstacle == "invalid-target":
                    target.rmdir()
                    target.write_bytes(b"keep")
                else:
                    (target / "sentinel").write_bytes(b"keep")
            placed = True
        return result

    monkeypatch.setattr(home_migrate, name, before_write)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "incomplete"
    assert report["unresolved"][0]["path"] == staging.name
    assert {
        "dangling": "dangling",
        "loop": "loop",
        "directory": "occupied",
        "working-link": "occupied",
        "invalid-target": "not a directory",
        "denied-stat": "inspection denied",
        "denied-lstat": "inspection denied",
    }[obstacle] in report["unresolved"][0]["detail"]
    assert report["receipt"] is None
    assert receipt.read_bytes() == old_receipt
    assert source.read_bytes() == old_source
    assert (dest.read_bytes() if dest.exists() else None) == old_dest
    assert placed
    if link_target is not None:
        assert staging.readlink() == link_target
    if obstacle == "directory":
        assert (staging / "sentinel").read_bytes() == b"keep"
    elif obstacle == "working-link":
        assert (target / "sentinel").read_bytes() == b"keep"
    elif obstacle == "invalid-target":
        assert target.read_bytes() == b"keep"
    if obstacle.startswith("denied-"):
        placed = False
        assert not staging.exists()
    if obstacle not in {"working-link", "invalid-target"}:
        assert not target.exists()


@pytest.mark.parametrize("stage", ["yaml-side"])
def test_stage_conflict_after_side_copy_in_same_entry(staged_migration, monkeypatch, capsys):
    source, dest, _, _, old_source, old_dest, _ = staged_migration
    side = dest.with_name(dest.name + ".legacy")
    stage = dest.with_name(f".{dest.name}.migrate-tmp")
    replace = os.replace

    def replace_then_occupy(path, target):
        replace(path, target)
        if Path(target) == side:
            stage.mkdir()
            (stage / "keep").write_bytes(b"occupied")

    monkeypatch.setattr(os, "replace", replace_then_occupy)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    report = json.loads(capsys.readouterr().out)
    assert report["receipt"] == "written"
    assert report["outcome"] == "incomplete"
    assert report["unresolved"][0]["path"] == stage.name
    assert _paths.read_migration_receipt()["status"] == "incomplete"
    assert side.read_bytes() == source.read_bytes() == old_source
    assert dest.read_bytes() == old_dest
    assert (stage / "keep").read_bytes() == b"occupied"


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
@pytest.mark.parametrize("publication_fails", [False, True])
def test_stage_occupied_after_partial_write(
    homes, staged_migration, staging_link, publication_fails, monkeypatch, capsys
):
    legacy, canonical = homes
    source, dest, receipt, staging, old_source, old_dest, _ = staged_migration
    early = legacy / "alert_state.json"
    early.write_bytes(b'{"copied": true}')
    target = staging.parent.with_name("late-missing")
    receipt_stage = canonical / f".{receipt.name}.occupied.tmp"
    receipt_stage.write_bytes(b"another receipt attempt")
    if publication_fails:
        monkeypatch.setattr(home_migrate.uuid, "uuid4", lambda: SimpleNamespace(hex="occupied"))
    replace = os.replace

    def place_after_write(src, dst):
        replace(src, dst)
        if Path(dst) == canonical / early.name:
            target.mkdir()
            staging_link(staging, target)
            target.rmdir()

    monkeypatch.setattr(os, "replace", place_after_write)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["outcome"] == "incomplete"
    assert report["unresolved"][0]["path"] == staging.name
    assert report["receipt"] == ("failed" if publication_fails else "written")
    if publication_fails:
        assert not receipt.exists()
        assert str(receipt_stage) in output.err
        assert os.strerror(errno.EEXIST) in output.err
    else:
        assert _paths.read_migration_receipt()["status"] == "incomplete"
    assert (canonical / early.name).read_bytes() == early.read_bytes()
    assert source.read_bytes() == old_source
    assert (dest.read_bytes() if dest.exists() else None) == old_dest
    assert staging.readlink()
    assert not target.exists()
    assert receipt_stage.read_bytes() == b"another receipt attempt"


@pytest.mark.parametrize("retired", [False, True], ids=["random-candidate", "retired-stage"])
def test_receipt_stage_dangling_link_is_preserved(
    homes, staging_link, retired, monkeypatch, capsys
):
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.json"
    source.write_bytes(b'{"legacy": true}')
    receipt = canonical / _paths.MIGRATION_RECEIPT
    receipt.write_bytes(b'{"status":"complete"}\n')
    old_receipt = receipt.read_bytes()
    name = f".{receipt.name}.tmp" if retired else f".{receipt.name}.occupied.tmp"
    staging = canonical / name
    target = canonical.with_name("missing-receipt-target")
    target.mkdir()
    staging_link(staging, target)
    target.rmdir()
    before = staging.readlink(), staging.lstat().st_mode
    candidates = iter(("occupied", "available"))
    monkeypatch.setattr(home_migrate.uuid, "uuid4", lambda: SimpleNamespace(hex=next(candidates)))

    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["summary"] == {"COPY": 1}
    assert receipt.read_bytes() == old_receipt
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "complete"
    assert (staging.readlink(), staging.lstat().st_mode) == before
    assert not target.exists()
    assert (canonical / source.name).read_bytes() == source.read_bytes()
    assert _paths.read_migration_receipt()["status"] == "complete"
    assert not (canonical / f".{receipt.name}.available.tmp").exists()


@pytest.mark.parametrize("occupied", [False, True])
def test_receipt_permission_error_retries_only_occupied_windows_candidate(
    homes, monkeypatch, capsys, occupied
):
    legacy, canonical = homes
    canonical.mkdir()
    (legacy / "config.json").write_bytes(b"{}")
    receipt = canonical / _paths.MIGRATION_RECEIPT
    receipt.write_bytes(b'{"status":"complete"}\n')
    candidate = receipt.with_name(f".{receipt.name}.denied.tmp")
    if occupied:
        candidate.write_bytes(b"other attempt")
    suffixes = iter(("denied", "available"))
    monkeypatch.setattr(home_migrate.uuid, "uuid4", lambda: SimpleNamespace(hex=next(suffixes)))
    original_open = os.open
    calls = []

    def open_candidate(path, flags, *args, **kwargs):
        if Path(path) == candidate:
            assert flags & os.O_EXCL
            calls.append(path)
            raise PermissionError(errno.EACCES, "candidate access denied", str(candidate))
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_candidate)
    retry = occupied and os.name == "nt"
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == (
        0 if retry else EXIT_FAILURE
    )
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert calls == [candidate]
    assert report["receipt"] == ("written" if retry else "failed")
    if retry:
        assert _paths.read_migration_receipt()["status"] == "complete"
    else:
        assert report["outcome"] == "unrecorded"
        assert str(candidate) in output.err
        assert "candidate access denied" in output.err
        assert not receipt.exists()
    if occupied:
        assert candidate.read_bytes() == b"other attempt"
    else:
        assert not candidate.exists()
    assert not receipt.with_name(f".{receipt.name}.available.tmp").exists()


@pytest.mark.parametrize("stage", ["copy", "sqlite", "side-copy", "yaml", "yaml-side", "virtual"])
@pytest.mark.parametrize("problem", ["loop", "file-target"])
def test_invalid_state_staging_link(staged_migration, directory_link, problem, capsys):
    source, dest, receipt, staging, old_source, old_dest, old_receipt = staged_migration
    if problem == "file-target" and directory_link is not make_junction:
        pytest.skip("a junction requires a directory target")
    target = staging.parent.with_name("invalid-stage-target")
    if problem == "loop":
        directory_link(staging, staging)
    else:
        target.mkdir()
        directory_link(staging, target)
        target.rmdir()
        target.write_bytes(b"target file")
    before = staging.readlink(), staging.lstat().st_mode
    with pytest.raises(OSError) as raised:
        staging.stat()
    if os.name == "nt":
        assert raised.value.winerror == (1921 if problem == "loop" else 267)
    else:
        assert raised.value.errno == errno.ELOOP
    for apply in (False, True):
        assert cmd_home_migrate(argparse.Namespace(apply=apply, as_json=True)) == (
            EXIT_FAILURE if apply else 0
        )
        report = json.loads(capsys.readouterr().out)
        assert report["summary"] == {"CONFLICT": 1}
        assert report["receipt"] is None
        assert report["unresolved"][0]["path"] == staging.name
        assert ("loop" if problem == "loop" else "not a directory") in report["items"][0]["detail"]
        assert (staging.readlink(), staging.lstat().st_mode) == before
        assert source.read_bytes() == old_source
        assert (dest.read_bytes() if dest.exists() else None) == old_dest
        assert receipt.read_bytes() == old_receipt
        if problem == "file-target":
            assert target.read_bytes() == b"target file"


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize(
    "operation",
    ["stat", "lstat", "iterdir", "read_bytes", "copyfile", "copy2", "replace", "mkdir", "open"],
)
def test_apply_filesystem_failure_preserves_data(homes, monkeypatch, capsys, operation, busy):
    from tokenpak.cli.commands import update_apply

    if operation == "open" and os.name == "nt":
        pytest.skip("directory descriptor locking is POSIX-only; Windows uses a named mutex")
    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.yaml"
    dest = canonical / source.name
    source.write_bytes(b"old: keep\nnew: add\n")
    dest.write_bytes(b"old: keep\n")
    receipt = canonical / _paths.MIGRATION_RECEIPT
    receipt.write_bytes(b'{"status":"complete"}\n')
    before = {p: (p.read_bytes(), p.stat().st_mode) for p in (source, dest, receipt)}
    stage = dest.with_name(f".{dest.name}.migrate-tmp")
    if operation == "copyfile":
        source = legacy / "alert_state.json"
        source.write_bytes(b"{}")
        dest = canonical / source.name
        stage = dest.with_name(f".{dest.name}.migrate-tmp")
        before[source] = source.read_bytes(), source.stat().st_mode
    target = {
        "stat": stage,
        "lstat": canonical / ".tpk-migration-target.lock",
        "iterdir": legacy,
        "read_bytes": dest,
        "copyfile": stage,
        "copy2": dest,
        "replace": dest,
        "mkdir": canonical,
        "open": canonical,
    }[operation]
    if operation in {"stat", "lstat", "iterdir", "read_bytes", "mkdir"}:
        owner = Path
    elif operation in {"copyfile", "copy2"}:
        owner = home_migrate.shutil
    else:
        owner = os
    original = getattr(owner, operation)
    hits = []

    def denied(*args, **kwargs):
        path = Path(args[1] if operation in {"copyfile", "replace"} else args[0])
        if path == target:
            hits.append(path)
            raise PermissionError(errno.EACCES, "injected access denial", str(target))
        return original(*args, **kwargs)

    locked = canonical / "monitor.db"
    connection = sqlite3.connect(locked)
    try:
        connection.execute("CREATE TABLE requests (id INTEGER)")
        connection.commit()
        if busy:
            connection.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
            monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
            monkeypatch.setattr(update_apply, "sample", lambda port=None: {"up": False})
        with monkeypatch.context() as patch:
            patch.setattr(owner, operation, denied)
            code = cmd_home_migrate(argparse.Namespace(apply=True, as_json=True))
        output = capsys.readouterr()
        if busy:
            assert code == EXIT_BUSY
            assert "monitor.db is locked" in output.err
            assert receipt.read_bytes() == before[receipt][0]
            assert not hits  # The earlier writer blocks the later filesystem operation.
        else:
            assert hits
            assert code == (EXIT_BUSY if operation in {"lstat", "mkdir", "open"} else EXIT_FAILURE)
            if operation == "read_bytes":
                # An unreadable YAML merge keeps the established side-copy fallback.
                report = json.loads(output.out)
                assert report["unresolved"][0]["path"] == dest.name
                assert dest.with_name(dest.name + ".legacy").read_bytes() == source.read_bytes()
            else:
                if output.out:
                    report = json.loads(output.out)
                    diagnostic = "\n".join(entry["detail"] for entry in report["unresolved"])
                else:
                    diagnostic = output.err
                expected_error = PermissionError(
                    errno.EACCES, "injected access denial", str(target)
                )
                assert str(expected_error) in diagnostic
            if operation in {"stat", "lstat", "iterdir", "mkdir", "open"}:
                assert receipt.read_bytes() == before[receipt][0]
            else:
                assert _paths.read_migration_receipt()["status"] == "incomplete"
        for path, (data, mode) in before.items():
            if path != receipt:
                assert (path.read_bytes(), path.stat().st_mode) == (data, mode)
    finally:
        connection.close()


@pytest.mark.parametrize("lock_location", ["profile", "target"])
@pytest.mark.parametrize("occupant", ["directory", "directory-link", "dangling-link"])
@pytest.mark.parametrize("busy", [False, True])
def test_occupied_lock_preserves_receipt(
    homes, directory_link, lock_location, occupant, busy, monkeypatch, capsys
):
    from tokenpak.cli.commands import update_apply

    legacy, canonical = homes
    canonical.mkdir()
    source = legacy / "config.json"
    source.write_bytes(b"{}")
    receipt = canonical / _paths.MIGRATION_RECEIPT
    receipt.write_bytes(b'{"status":"complete"}\n')
    prior = receipt.read_bytes()
    lock = (
        canonical.parent / ".tpk-home-migrate.lock"
        if lock_location == "profile"
        else canonical / ".tpk-migration-target.lock"
    )
    target = lock if occupant == "directory" else canonical.with_name("lock-target")
    target.mkdir()
    if occupant != "directory":
        directory_link(lock, target)
    if occupant == "dangling-link":
        target.rmdir()
    else:
        (target / "keep").write_bytes(b"occupied")
    before = lock.lstat().st_mode
    link_target = lock.readlink() if occupant != "directory" else None
    connection = sqlite3.connect(canonical / "monitor.db")
    try:
        connection.execute("CREATE TABLE requests (id INTEGER)")
        connection.commit()
        if busy:
            connection.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(home_migrate, "busy_reasons", _real_busy_reasons)
            monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
            monkeypatch.setattr(update_apply, "sample", lambda port=None: {"up": False})
        assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_BUSY
        error = capsys.readouterr().err
        assert ("monitor.db" if busy and lock_location == "target" else str(lock)) in error
        assert receipt.read_bytes() == prior
        assert lock.lstat().st_mode == before
        if link_target is not None:
            assert lock.readlink() == link_target
        if occupant == "dangling-link":
            assert not target.exists()
        else:
            assert (target / "keep").read_bytes() == b"occupied"
        assert source.read_bytes() == b"{}"
        assert not (canonical / source.name).exists()
    finally:
        connection.close()


@pytest.mark.parametrize("side_state", ["absent", "identical", "different"])
def test_yaml_side_stage_only_required_when_side_copy_needed(homes, side_state, capsys):
    legacy, canonical = homes
    canonical.mkdir()
    data = b"x: legacy\ny: added\n"
    (legacy / "config.yaml").write_bytes(data)
    (canonical / "config.yaml").write_bytes(b"x: canonical\n")
    side = canonical / "config.yaml.legacy"
    if side_state != "absent":
        side.write_bytes(data if side_state == "identical" else b"x: other\n")
    (canonical / ".config.yaml.legacy.migrate-tmp").mkdir()

    assert cmd_home_migrate(argparse.Namespace(apply=False, as_json=True)) == 0
    report = json.loads(capsys.readouterr().out)
    if side_state == "identical":
        assert report["items"][0]["action"] == "MERGE"
    else:
        assert report["unresolved"][0]["path"] == ".config.yaml.legacy.migrate-tmp"


def test_migration_lock_allows_absent_marker_and_reports_os_failure(tmp_path, monkeypatch):
    marker = tmp_path / "marker"
    with home_migrate._migration_lock(marker):
        assert not marker.exists()
    marker.write_bytes(b"old lock")
    with home_migrate._migration_lock(marker):
        assert marker.read_bytes() == b"old lock"

    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, "lock access denied")

    monkeypatch.setattr(
        home_migrate if os.name == "nt" else os,
        "_windows_migration_lock" if os.name == "nt" else "open",
        denied,
    )
    with pytest.raises(home_migrate._Busy, match="lock access denied"):
        with home_migrate._migration_lock(marker):
            pytest.fail("an inaccessible lock must refuse the writer")
