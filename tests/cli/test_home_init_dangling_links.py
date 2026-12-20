import errno
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tokenpak import _paths
from tokenpak.cli.commands.home_cmd import cmd_home_init


def _make_directory_link(link, target):
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=True,
            timeout=30,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def _link_info(path):
    info = path.lstat()
    if os.name == "nt":
        kind = info.st_reparse_tag
        assert kind == stat.IO_REPARSE_TAG_MOUNT_POINT
    else:
        kind = stat.S_IFMT(info.st_mode)
        assert kind == stat.S_IFLNK
    return kind, path.readlink()


@pytest.fixture
def run_home_init(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    env.pop("TOKENPAK_HOME", None)

    def run(*options, override=None):
        return subprocess.run(
            [sys.executable, "-m", "tokenpak", "home", "init", *options],
            cwd=tmp_path,
            env=env if override is None else {**env, "TOKENPAK_HOME": str(override)},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )

    return run


@pytest.mark.parametrize("options", [(), ("--force",)], ids=["default", "force"])
def test_rejects_dangling_canonical_link(tmp_path, run_home_init, options):
    canonical = tmp_path / ".tpk"
    target = tmp_path / "missing-target"
    _make_directory_link(canonical, target)
    before = _link_info(canonical)
    assert not canonical.exists()

    result = run_home_init(*options)

    assert result.returncode == 1
    assert result.stderr == f"Cannot initialize TokenPak home at {canonical}: dangling link.\n"
    assert _link_info(canonical) == before
    assert not canonical.exists()
    assert not target.exists()
    assert not (tmp_path / ".tokenpak").exists()


@pytest.mark.parametrize("linked", [True, False], ids=["working-link", "absent-home"])
def test_provisions_canonical_home(tmp_path, run_home_init, linked):
    canonical = tmp_path / ".tpk"
    target = tmp_path / "existing-target"
    if linked:
        target.mkdir()
        _make_directory_link(canonical, target)
        before = _link_info(canonical)
    else:
        assert not os.path.lexists(canonical)

    result = run_home_init()

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    config = canonical / "config.yaml"
    assert isinstance(yaml.safe_load(config.read_bytes()), dict)
    if linked:
        assert _link_info(canonical) == before
        assert config.samefile(target / "config.yaml")
    else:
        assert config.parent.is_dir()
        assert not config.parent.is_symlink()
        assert not target.exists()


@pytest.mark.parametrize("use_override", [True, False], ids=["override", "legacy"])
def test_provisions_selected_noncanonical_home(tmp_path, run_home_init, use_override):
    canonical = tmp_path / ".tpk"
    target = tmp_path / "missing-target"
    _make_directory_link(canonical, target)
    before = _link_info(canonical)
    if use_override:
        destination = tmp_path / "override"
        result = run_home_init(override=destination)
    else:
        destination = tmp_path / ".tokenpak"
        destination.mkdir()
        (destination / "config.yaml").write_text("{}", encoding="utf-8")
        result = run_home_init()

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    config = (destination / "config.yaml").read_text(encoding="utf-8")
    assert "port:" in config if use_override else config == "{}"
    assert not (destination / "config.json").exists()
    assert _link_info(canonical) == before
    assert not target.exists()


def test_existing_canonical_file_keeps_original_error(tmp_path, run_home_init):
    canonical = tmp_path / ".tpk"
    canonical.write_bytes(b"keep")

    result = run_home_init()

    assert result.returncode == 1
    assert "FileExistsError" in result.stderr
    assert "dangling link" not in result.stderr
    assert canonical.read_bytes() == b"keep"


def test_disappeared_canonical_entry_keeps_original_error(tmp_path, monkeypatch):
    canonical = tmp_path / ".tpk"
    error = FileExistsError(errno.EEXIST, "File exists", str(canonical))

    def collide():
        # Simulate an entry removed by another process after mkdir failed.
        raise error

    monkeypatch.setattr(_paths, "canonical_home", lambda: canonical)
    monkeypatch.setattr(_paths, "ensure_home", collide)

    with pytest.raises(FileExistsError) as caught:
        cmd_home_init(SimpleNamespace(force=False))
    assert caught.value is error


def test_collision_in_override_keeps_original_error(tmp_path, run_home_init):
    canonical = tmp_path / ".tpk"
    target = tmp_path / "missing-target"
    _make_directory_link(canonical, target)
    before = _link_info(canonical)
    override = tmp_path / "override"
    override.write_bytes(b"keep")

    result = run_home_init(override=override)

    assert result.returncode == 1
    assert "FileExistsError" in result.stderr
    assert "dangling link" not in result.stderr
    assert override.read_bytes() == b"keep"
    assert _link_info(canonical) == before
    assert not target.exists()


@pytest.mark.skipif(os.name == "nt", reason="NTFS junctions target directories")
def test_link_to_existing_file_keeps_original_error(tmp_path, run_home_init):
    canonical = tmp_path / ".tpk"
    target = tmp_path / "existing-file"
    target.write_bytes(b"keep")
    canonical.symlink_to(target)
    before = _link_info(canonical)

    result = run_home_init()

    assert result.returncode == 1
    assert "FileExistsError" in result.stderr
    assert "dangling link" not in result.stderr
    assert _link_info(canonical) == before
    assert target.read_bytes() == b"keep"
