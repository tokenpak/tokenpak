# SPDX-License-Identifier: Apache-2.0
"""Deterministic tests for Codex session-home selection and lifecycle."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.companion._private_homes import needs_private_homes
from tokenpak.companion.codex import launcher, uninstall
from tokenpak.companion.codex import session_home as sh


@pytest.fixture
def homes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    user_home = tmp_path / "user"
    source = user_home / ".codex"
    source.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.delenv(sh.ENV_CODEX_HOME, raising=False)
    monkeypatch.delenv(sh.ENV_SESSION_MODE, raising=False)
    (source / "config.toml").write_text('model = "gpt-test"\n', encoding="utf-8")
    (source / "auth.json").write_text('{"test": true}\n', encoding="utf-8")
    (source / "auth.json").chmod(0o600)
    return source, tmp_path / "tokenpak"


# Another start time than each running process has. A small one is from Linux: on
# another system, such a record can come from a container and proves nothing.
ENDED_START = 1 if sys.platform.startswith("linux") else 2**40


@pytest.fixture(params=["absent", "reused"])
def ended_pid(request: pytest.FixtureRequest) -> int:
    """The number of an ended process, for a record with the start time ``ENDED_START``."""
    if request.param == "reused":
        return os.getpid()
    if not sys.platform.startswith("linux"):
        pytest.skip("only Linux takes the absence of a process as proof")
    return 2_000_000_000


@pytest.mark.parametrize("mode", sh.VALID_MODES)
def test_resolve_mode_accepts_only_advertised_values(mode: str) -> None:
    assert sh.resolve_mode(mode) == mode


@pytest.mark.parametrize(
    "mode",
    ["", "auto", "attach", "per-project", "bogus", " Shared", "WORKSPACE", "isolated "],
)
def test_invalid_mode_fails_closed(mode: str) -> None:
    with pytest.raises(sh.InvalidSessionMode, match="expected shared\\|workspace\\|isolated"):
        sh.resolve_mode(mode)


def test_shared_retains_existing_codex_home(
    homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    custom = source.parent / "custom-codex"
    monkeypatch.setenv(sh.ENV_CODEX_HOME, str(custom))
    paths = sh.select_paths("shared", tokenpak_home=tokenpak_home)
    assert paths.home == custom
    assert sh.provision(paths).created is False
    assert not custom.exists()


@needs_private_homes
def test_workspace_homes_are_stable_per_project_and_database_separate(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    (project_a / ".git").mkdir()
    nested_a = project_a / "packages" / "component"
    nested_a.mkdir(parents=True)

    a1 = sh.select_paths(
        "workspace",
        workspace_dir=project_a,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    a2 = sh.select_paths(
        "workspace",
        workspace_dir=nested_a,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    b = sh.select_paths(
        "workspace",
        workspace_dir=project_b,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )

    assert a1.home == a2.home
    assert a1.workspace == project_a.resolve()
    assert a1.home != b.home
    assert a1.home.parent == tokenpak_home / "companion" / "codex" / "workspaces"
    assert a1.home / "state_5.sqlite" != b.home / "state_5.sqlite"
    assert a1.home / "logs_2.sqlite" != b.home / "logs_2.sqlite"

    for paths, marker in ((a1, "project-a"), (b, "project-b")):
        sh.provision(paths)
        with sqlite3.connect(paths.home / "state_5.sqlite") as connection:
            connection.execute("CREATE TABLE marker (value TEXT NOT NULL)")
            connection.execute("INSERT INTO marker VALUES (?)", (marker,))
    with sqlite3.connect(a1.home / "state_5.sqlite") as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("project-a",)
    with sqlite3.connect(b.home / "state_5.sqlite") as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("project-b",)


def test_workspace_inspection_ignores_inherited_codex_home(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    monkeypatch.setenv(sh.ENV_CODEX_HOME, str(tmp_path / "unrelated-home"))
    paths = sh.current_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    assert paths.home == sh.workspaces_root(tokenpak_home) / sh.workspace_hash(
        sh.project_root(tmp_path)
    )


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
def test_an_isolated_home_starts_after_the_first_folder_of_another_launch(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    """The first launch makes ``companion``, and another user must not read below it."""
    from tokenpak.status.binding import create_launch_dir

    source, tokenpak_home = homes
    assert not (tokenpak_home / "companion").exists()
    before = os.umask(0o022)
    try:
        folder = create_launch_dir(tokenpak_home / "companion" / "run")
    finally:
        os.umask(before)
    assert stat.S_IMODE((tokenpak_home / "companion").stat().st_mode) == 0o700
    assert folder.parent == tokenpak_home / "companion" / "run"
    paths = sh.select_paths(
        "isolated", workspace_dir=tmp_path, tokenpak_home=tokenpak_home, source_home=source
    )
    sh.provision(paths)
    assert paths.home.is_dir()


def test_isolated_sessions_always_receive_unique_homes(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    ids = iter(["fixed-session-one", "fixed-session-two"])
    monkeypatch.setattr(sh.uuid, "uuid4", lambda: type("UUID", (), {"hex": next(ids)})())
    first = sh.select_paths(
        "isolated", workspace_dir=tmp_path, tokenpak_home=tokenpak_home, source_home=source
    )
    second = sh.select_paths(
        "isolated", workspace_dir=tmp_path, tokenpak_home=tokenpak_home, source_home=source
    )
    assert first.home != second.home
    assert first.home.parent == tokenpak_home / "companion" / "codex" / "sessions"


@needs_private_homes
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"[" * 100_000 + b"0" + b"]" * 100_000, id="nested-arrays"),
        pytest.param(b'{"a":' * 100_000 + b"0" + b"}" * 100_000, id="nested-objects"),
        pytest.param(
            b'{"a":' + b"9" * 5000 + b"}",
            marks=pytest.mark.skipif(
                not 0 < getattr(sys, "get_int_max_str_digits", lambda: 0)() < 5000,
                reason="decoder accepts 5000-digit integers",
            ),
            id="oversized-integer",
        ),
        pytest.param(b'{"a":"\xff"}', id="invalid-utf8"),
        pytest.param(b"", id="empty"),
        pytest.param(b"[]", id="empty-list"),
        pytest.param(b"[{}]", id="list"),
        pytest.param(b"null", id="null"),
        pytest.param(b'""', id="string"),
        pytest.param(b"0", id="number"),
        pytest.param(b"false", id="bool"),
    ],
)
def test_provision_skips_unreadable_credentials(
    homes: tuple[Path, Path], tmp_path: Path, payload: bytes
) -> None:
    source, tokenpak_home = homes
    (source / "auth.json").write_bytes(payload)
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="unreadable-auth",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )

    assert sh.provision(paths).linked_credentials == ()
    assert not paths.auth.is_symlink()


@needs_private_homes
def test_provision_uses_closed_allowlist_and_never_copies_runtime_state(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    forbidden = (
        "state_5.sqlite",
        "state_5.sqlite-wal",
        "state_5.sqlite-shm",
        "logs_2.sqlite",
        "logs_2.sqlite-wal",
        "logs_2.sqlite-shm",
        "history.jsonl",
        "session_index.jsonl",
    )
    for name in forbidden:
        (source / name).write_bytes(b"must-not-copy")
    (source / "sessions").mkdir()
    (source / "sessions" / "live.jsonl").write_text("must-not-copy", encoding="utf-8")

    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="allowlist-test",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    result = sh.provision(paths)

    assert result.seeded == ("config.toml",)
    assert result.linked_credentials == ("auth.json",)
    assert paths.config.read_text(encoding="utf-8") == 'model = "gpt-test"\n'
    assert paths.config.stat().st_mode & 0o777 == 0o600
    assert paths.auth.is_symlink()
    assert paths.auth.resolve() == (source / "auth.json").resolve()
    assert not any((paths.home / name).exists() for name in forbidden)
    assert not (paths.home / "sessions").exists()
    assert {entry.name for entry in paths.home.iterdir()} == {"config.toml", "auth.json"}


@needs_private_homes
def test_config_symlink_cannot_smuggle_database_bytes(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="symlink-source",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    source_config = source / "config.toml"
    source_config.unlink()
    database = source / "state_9.sqlite"
    database.write_bytes(b"SQLite format 3\x00runtime")
    source_config.symlink_to(database)

    result = sh.provision(paths)
    assert result.seeded == ()
    assert not paths.config.exists()
    assert not (paths.home / database.name).exists()


@needs_private_homes
def test_config_seed_removes_storage_overrides_that_break_isolation(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    (source / "config.toml").write_text(
        'model = "gpt-test"\n'
        f'sqlite_home = "{source}"\n'
        f'log_dir = "{source / "log"}"\n'
        "\n[tui]\n"
        "animations = false\n",
        encoding="utf-8",
    )
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )

    result = sh.provision(paths)
    seeded = paths.config.read_text(encoding="utf-8")
    assert result.seeded == ("config.toml",)
    assert 'model = "gpt-test"' in seeded
    assert "[tui]" in seeded
    assert "animations = false" in seeded
    assert "sqlite_home" not in seeded
    assert "log_dir" not in seeded


LINES = [
    'model = "mine"\n[x]\ny = 1\n',
    'model = "mine"\r\n\r\n[x]\r\ny = 1\r\n',
    '# a\r\nmodel = "mine"\n[x]\r\ny = 1\n',
    'model = "mine"\n[x]\ny = 1',
    'model = "a\u2028b\u0085c"\r\n\r\n',
    "\n\n# only a comment",
]


@pytest.mark.parametrize("text", LINES)
@pytest.mark.parametrize("redirect", ["", 'sqlite_home = "/tmp"\r\n', "log_dir = '/tmp'\n"])
def test_a_config_keeps_its_line_ends(text: str, redirect: str) -> None:
    assert sh._sanitized_config((redirect + text).encode()) == text.encode()


@pytest.mark.parametrize("redirect", ["", 'sqlite_home = "/tmp"\n', 'log_dir = """\n/tmp"""\n'])
def test_a_text_that_looks_like_a_storage_setting_stays(redirect: str) -> None:
    text = 'note = """\nlog_dir = 1\n[x]\n"""\n'
    assert sh._sanitized_config((text + redirect).encode()) == text.encode()
    commented = redirect.replace("\n", "  # mine: '/tmp'\n") if redirect.count("\n") == 1 else ""
    comment = "# mine: '/tmp'\n" if commented else ""
    assert sh._sanitized_config((commented + text).encode()) == (comment + text).encode()
    # Nobody can remove this one by its line. The start stops with its message about the file.
    assert sh._sanitized_config((text + "log_dir.x = 1\n").encode()) is None


@needs_private_homes
def test_existing_config_is_revalidated_and_storage_redirects_are_removed(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    paths.config.write_text(
        f'model = "gpt-test"\nsqlite_home = "{source}"\nlog_dir = "{source}"\n',
        encoding="utf-8",
    )

    sh.provision(paths)

    selected = paths.config.read_text(encoding="utf-8")
    assert "sqlite_home" not in selected
    assert "log_dir" not in selected
    assert paths.config.stat().st_mode & 0o777 == 0o600


@needs_private_homes
def test_preexisting_selected_config_symlink_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    paths.config.unlink()
    paths.config.symlink_to(source / "config.toml")

    with pytest.raises(RuntimeError, match="not a regular file"):
        sh.provision(paths)
    assert paths.config.is_symlink()


@needs_private_homes
def test_auth_source_and_existing_target_links_must_be_exact_and_safe(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    database = source / "state_8.sqlite"
    database.write_bytes(b"SQLite format 3\x00runtime")
    source_auth = source / "auth.json"
    source_auth.unlink()
    source_auth.symlink_to(database)
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="unsafe-auth-source",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    result = sh.provision(paths)
    assert result.linked_credentials == ()
    assert not paths.auth.exists()

    source_auth.unlink()
    source_auth.write_text('{"safe": true}\n', encoding="utf-8")
    source_auth.chmod(0o600)
    paths.auth.symlink_to(database)
    with pytest.raises(RuntimeError, match="unsafe target"):
        sh.provision(paths)
    assert paths.auth.resolve() == database


@needs_private_homes
def test_live_0700_tokenpak_and_0775_companion_create_private_codex_boundary(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    tokenpak_home.mkdir(mode=0o700)
    companion = tokenpak_home / "companion"
    companion.mkdir(mode=0o775)
    tokenpak_home.chmod(0o700)
    companion.chmod(0o775)
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="private-chain",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    old_umask = os.umask(0o022)
    try:
        sh.provision(paths)
    finally:
        os.umask(old_umask)

    assert tokenpak_home.stat().st_mode & 0o777 == 0o700
    assert companion.stat().st_mode & 0o777 == 0o775
    for directory in (
        tokenpak_home / "companion" / "codex",
        tokenpak_home / "companion" / "codex" / "sessions",
        paths.home,
    ):
        assert directory.stat().st_mode & 0o777 == 0o700

    paths.home.chmod(0o755)
    with pytest.raises(sh.HomeInUseError, match="owned 0700 directory"):
        sh.provision(paths)


@needs_private_homes
def test_existing_nonprivate_codex_boundary_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    (tokenpak_home / "companion" / "codex").mkdir(parents=True)
    tokenpak_home.chmod(0o700)
    (tokenpak_home / "companion").chmod(0o775)
    (tokenpak_home / "companion" / "codex").chmod(0o775)
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="broad-codex-boundary",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )

    with pytest.raises(sh.HomeInUseError, match="owned 0700 directory"):
        sh.provision(paths)


@needs_private_homes
@pytest.mark.parametrize("name", ["hooks.json", "AGENTS.md"])
def test_selected_managed_file_symlink_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path, name: str
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    outside = tmp_path / f"outside-{name}"
    outside.write_text("must not change", encoding="utf-8")
    (paths.home / name).symlink_to(outside)

    with pytest.raises(RuntimeError, match="managed file is unsafe"):
        sh.provision(paths)
    assert outside.read_text(encoding="utf-8") == "must not change"


@needs_private_homes
@pytest.mark.parametrize("alias_kind", ["symlink", "hardlink"])
@pytest.mark.parametrize(
    "database_name",
    ["state_99.sqlite", "state_99.sqlite-wal", "state_99.sqlite-shm", "state_99.sqlite-journal"],
)
def test_selected_runtime_database_alias_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path, alias_kind: str, database_name: str
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    shared_database = source / database_name
    shared_database.write_bytes(b"SQLite format 3\x00shared")
    selected_database = paths.home / database_name
    if alias_kind == "symlink":
        selected_database.symlink_to(shared_database)
    else:
        os.link(shared_database, selected_database)

    with pytest.raises(RuntimeError, match="runtime database is aliased or unsafe"):
        sh.provision(paths)
    assert shared_database.read_bytes() == b"SQLite format 3\x00shared"


@needs_private_homes
def test_selected_home_symlink_fails_closed(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    target = tmp_path / "redirect-target"
    target.mkdir()
    selected = tmp_path / "selected-link"
    selected.symlink_to(target, target_is_directory=True)
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        selected_home=selected,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    with pytest.raises(RuntimeError, match="unsafe"):
        sh.provision(paths)
    assert list(target.iterdir()) == []


def test_selected_environment_and_report_cover_every_managed_path(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    env = paths.environment({"PATH": "/test/bin"})
    report = dict(paths.report_rows())

    assert env[sh.ENV_CODEX_HOME] == str(paths.home)
    assert env[sh.ENV_SESSION_MODE] == "workspace"
    assert env["PATH"] == "/test/bin"
    for expected in (
        paths.home,
        paths.config,
        paths.auth,
        paths.mcp_config,
        paths.hooks,
        paths.agents,
        paths.skills_root,
        paths.pid_sentinel,
    ):
        assert str(expected) in report.values()


@needs_private_homes
def test_pid_sentinel_is_validated_transferred_and_cleaned(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="lease-test",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)

    lease = sh.SessionLease.acquire(paths, session_id="lease-test")
    launcher_record = sh.read_pid_sentinel(paths.pid_sentinel)
    assert launcher_record is not None
    assert launcher_record.pid == os.getpid()
    assert sh.sentinel_is_live(launcher_record, expected_home=paths.home)

    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; print('ready', flush=True); sys.stdin.readline()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        lease.transfer_to(child.pid)
        child_record = sh.read_pid_sentinel(paths.pid_sentinel)
        assert child_record is not None
        assert child_record.pid == child.pid
        assert child_record.session_id == launcher_record.session_id
        assert sh.sentinel_is_live(child_record, expected_home=paths.home)
        assert child.stdin is not None
        child.stdin.write("\n")
        child.stdin.close()
        assert child.wait(timeout=5) == 0
    finally:
        if child.poll() is None and child.stdin is not None and not child.stdin.closed:
            child.stdin.close()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()
        lease.release()

    assert not paths.pid_sentinel.exists()


def test_shared_home_lease_admits_parallel_sessions(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    """The user's own home is not an exclusive resource.

    Codex coordinates concurrent sessions on it and TokenPak never deletes it,
    so a second launch joins instead of being refused. The sentinel is a single
    slot, so only the first session owns it.
    """
    _source, tokenpak_home = homes
    paths = sh.select_paths("shared", tokenpak_home=tokenpak_home)
    first = sh.SessionLease.acquire(paths, session_id="first")
    try:
        assert first.owns_sentinel is True
        second = sh.SessionLease.acquire(paths, session_id="second")
        try:
            assert second.owns_sentinel is False
            third = sh.SessionLease.acquire(paths, session_id="third")
            assert third.owns_sentinel is False
            third.release()
        finally:
            second.release()
        # A non-owner must never remove the live owner's sentinel.
        assert paths.pid_sentinel.exists()
        assert sh.read_pid_sentinel(paths.pid_sentinel) == first.sentinel
    finally:
        first.release()
    assert not paths.pid_sentinel.exists()


def test_shared_home_admits_a_session_during_another_handoff_window(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    """The handoff window must not re-serialize what the lease change opened.

    Between ``begin_transfer()`` and ``transfer_to()`` the owner has published a
    live transfer marker and released the lease guard across the spawn. A second
    shared session arriving in that window previously died on ``live sentinel
    recovery artifact claims PID N`` — a refusal on the exact path every
    parallel launch passes through. Milliseconds wide, but any scripted fan-out
    of `tokenpak codex` will land in it.
    """
    _source, tokenpak_home = homes
    paths = sh.select_paths("shared", tokenpak_home=tokenpak_home)
    owner = sh.SessionLease.acquire(paths, session_id="owner")
    try:
        owner.begin_transfer()  # live transfer marker now on disk
        markers = [name.name for name in paths.home.iterdir() if "transfer" in name.name]
        assert markers, "fixture precondition: a live transfer marker should exist"

        joiner = sh.SessionLease.acquire(paths, session_id="mid-handoff")
        try:
            assert joiner.owns_sentinel is False
        finally:
            joiner.release()

        # The joiner must not disturb the owner's in-flight handoff.
        assert sh.read_pid_sentinel(paths.pid_sentinel) == owner.sentinel
        assert [name.name for name in paths.home.iterdir() if "transfer" in name.name] == markers
    finally:
        owner.release()


def test_shared_home_non_owner_lease_never_mutates_the_sentinel(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    """Transfer is a no-op for a non-owner, so it cannot hijack the slot."""
    _source, tokenpak_home = homes
    paths = sh.select_paths("shared", tokenpak_home=tokenpak_home)
    owner = sh.SessionLease.acquire(paths, session_id="owner")
    try:
        joiner = sh.SessionLease.acquire(paths, session_id="joiner")
        try:
            joiner.begin_transfer()
            joiner.transfer_to(os.getpid())
            assert sh.read_pid_sentinel(paths.pid_sentinel) == owner.sentinel
        finally:
            assert joiner.release() is False
        assert sh.read_pid_sentinel(paths.pid_sentinel) == owner.sentinel
    finally:
        owner.release()


@pytest.fixture
def leftover(homes: tuple[Path, Path]) -> tuple[sh.SessionPaths, sh.PidSentinel]:
    """The shared home, and the record of a session whose program was killed."""
    source, tokenpak_home = homes
    paths = sh.select_paths("shared", tokenpak_home=tokenpak_home, source_home=source)
    program = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    identity = sh._proc_identity(program.pid)
    program.kill()
    program.communicate()
    assert identity is not None
    return paths, sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=program.pid,
        start_time_ticks=identity[1],
        session_id="killed",
        mode="shared",
        home=str(paths.home.resolve()),
    )


def _session_files(home: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in home.glob("*codex.pid*")}


def _run_beside(paths: sh.SessionPaths) -> None:
    """A whole session that must leave the files of the other one alone."""
    before = _session_files(paths.home)
    lease = sh.SessionLease.acquire(paths, session_id="next")
    assert lease.owns_sentinel is False
    lease.begin_transfer()
    lease.transfer_to(os.getpid())
    assert lease.release() is False
    assert _session_files(paths.home) == before


def test_shared_start_after_a_kill(leftover) -> None:
    """macOS refused each start, and Windows kept the record for good."""
    paths, record = leftover
    _write_private_sentinel(paths.pid_sentinel, record)
    lease = sh.SessionLease.acquire(paths, session_id="next")
    assert lease.owns_sentinel is True
    assert lease.release() is True
    assert _session_files(paths.home) == {}


def test_shared_start_beside_a_session_in_an_unknown_state(
    leftover, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, record = leftover
    _write_private_sentinel(paths.pid_sentinel, record)
    unknown = (sh._PROCESS_UNKNOWN, None)
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: unknown)
    _run_beside(paths)
    (notice,) = capsys.readouterr().err.splitlines()
    for text in (f"{paths.pid_sentinel} (PID {record.pid})", "only when no Codex uses"):
        assert text in notice
    with pytest.raises(sh.HomeInUseError) as refusal:
        sh.SessionLease.acquire(paths, session_id="uninstall", join_unknown=False)
    for text in (str(paths.pid_sentinel), f"PID {record.pid};", "only when no Codex uses"):
        assert text in str(refusal.value)
    assert sh.read_pid_sentinel(paths.pid_sentinel) == record


def _uninstall(paths: sh.SessionPaths, monkeypatch: pytest.MonkeyPatch) -> int | None:
    """Remove nothing but the record: the other steps have their own tests."""
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda _home: "absent")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))
    return uninstall._run_selected(paths=paths, remove_global_skills=False)


def test_an_older_folder_that_nobody_can_look_into_keeps_the_global_skills(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It can have a private home that still uses them."""
    old, denied = tmp_path / "old", tmp_path / "old" / "companion" / "codex"
    denied.parent.mkdir(parents=True)
    for folder in (old, denied.parent):
        folder.chmod(0o700)
    monkeypatch.setattr(uninstall._paths, "read_candidates", lambda: [old])
    monkeypatch.setattr(sh, "_tokenpak_home", lambda: homes[1])
    paths = sh.select_paths("shared", workspace_dir=tmp_path, source_home=homes[0])
    assert uninstall._global_skill_removal_is_safe(paths)[0]
    lstat = Path.lstat

    def refused(path: Path) -> os.stat_result:
        if path == denied:
            raise PermissionError(errno.EACCES, "denied")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", refused)
    assert uninstall._global_skill_removal_is_safe(paths) == (
        False,
        f"cannot safely inspect managed homes at {denied}",
    )


@pytest.mark.parametrize("absent", [True, False])
def test_uninstall_after_a_kill_without_procfs(
    leftover, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], absent: bool
) -> None:
    """macOS has no procfs, and the uninstall refused until the user deleted the file."""
    paths, record = leftover
    record = replace(record, start_time_ticks=2**60)
    _write_private_sentinel(paths.pid_sentinel, record)
    monkeypatch.setattr(sys, "platform", "darwin")
    own = sh._proc_identity(os.getpid())
    monkeypatch.setattr(sh, "_proc_identity", lambda pid, *_: own if pid == os.getpid() else None)
    monkeypatch.setattr(sh, "_process_is_absent", lambda _pid: absent, raising=False)
    assert _uninstall(paths, monkeypatch) == (0 if absent else 1)
    assert paths.pid_sentinel.exists() is not absent
    assert ("active or unsafe" in capsys.readouterr().err) is not absent


@pytest.mark.parametrize("state", ["ended", "running", "other-program"])
def test_uninstall_asks_the_system_for_the_process(
    leftover, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    paths, record = leftover
    record = replace(record, start_time_ticks=2**60)
    monkeypatch.setattr(sys, "platform", "darwin")
    program = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        if state != "ended":
            identity = sh._proc_identity(program.pid)
            assert identity is not None
            start = 2**60 if state == "other-program" else identity[1]
            record = replace(record, pid=program.pid, start_time_ticks=start)
        _write_private_sentinel(paths.pid_sentinel, record)
        refused = state == "running"
        if refused:
            (paths.home / "state_5.sqlite").touch()  # Codex makes it at its first start.
        assert _uninstall(paths, monkeypatch) == int(refused)
        assert paths.pid_sentinel.exists() is refused
        assert not refused or sh._sentinel_liveness(record) == sh._PROCESS_LIVE
    finally:
        program.kill()
        program.communicate()


@pytest.mark.parametrize("database", [False, True], ids=["no-database", "closed-database"])
def test_uninstall_refuses_beside_another_live_session(
    leftover, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], database: bool
) -> None:
    """The shared home lets a start go on beside it. An uninstall must not."""
    paths, record = leftover
    program = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        identity = sh._proc_identity(program.pid)
        assert identity is not None
        record = replace(record, pid=program.pid, start_time_ticks=identity[1])
        _write_private_sentinel(paths.pid_sentinel, record)
        if database:  # No process has it open.
            sqlite3.connect(paths.home / "state_5.sqlite").close()
        assert _uninstall(paths, monkeypatch) == 1
        error = capsys.readouterr().err
        if not database or sys.platform.startswith("linux"):
            assert f"already claimed by PID {program.pid}" in error
        assert sh.read_pid_sentinel(paths.pid_sentinel) == record
        _run_beside(paths)
    finally:
        program.kill()
        program.communicate()


def test_uninstall_goes_on_inside_its_own_session(leftover, monkeypatch) -> None:
    paths, _record = leftover
    monkeypatch.setitem(sys.modules, "psutil", None)  # A normal installation has none.
    with sh.SessionLease.acquire(paths) as own:
        assert _uninstall(paths, monkeypatch) == 0
        assert sh.read_pid_sentinel(paths.pid_sentinel) == own.sentinel


# The process that asks is a child of a shell, and the shell is a child of the session.
IN_A_SHELL = """
import subprocess, sys
sys.modules["psutil"] = None  # A normal installation has none.
place, system, *pids = sys.argv[1:]
if place == "shell":
    again = [sys.executable, __file__, "program", system, *pids]
    raise SystemExit(subprocess.run(again).returncode)
from tokenpak.companion.codex import session_home
sys.platform = system
print(*(session_home._is_own_session(int(pid)) for pid in pids))
"""


@pytest.mark.parametrize(
    "system",
    [
        sys.platform,
        pytest.param(
            "darwin",
            marks=pytest.mark.skipif(not Path("/bin/ps").exists(), reason="needs /bin/ps"),
        ),
    ],
)
def test_the_shell_of_a_session_belongs_to_it(leftover, tmp_path: Path, system: str) -> None:
    _paths, ended = leftover
    script = tmp_path / "in_a_shell.py"
    script.write_text(IN_A_SHELL, encoding="utf-8")
    other = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        pids = [str(pid) for pid in (os.getpid(), other.pid, ended.pid)]
        result = subprocess.run(
            [sys.executable, str(script), "shell", system, *pids],
            env={**os.environ, "PYTHONPATH": str(Path(sh.__file__).parents[3])},
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        other.kill()
        other.communicate()
    assert result.stdout.split() == ["True", "False", "False"]


@pytest.mark.parametrize(
    "answer",
    [
        lambda pid: 0,
        lambda pid: 10 if pid == 11 else 11,  # A circle.
        lambda pid: 1 / 0,
        lambda pid: int(""),
        lambda pid: subprocess.run([sys.executable, "-c", "input()"], input=b"", check=True).pid,
    ],
    ids=["none", "circle", "error", "no number", "failed program"],
)
def test_in_doubt_a_session_is_another_one(monkeypatch: pytest.MonkeyPatch, answer) -> None:
    monkeypatch.setattr(sh, "_parent_pid", answer)
    assert sh._is_own_session(os.getpid()) is True
    assert sh._is_own_session(2**30) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows process check")
def test_windows_takes_no_later_process_for_the_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows gives the number of an ended parent to a later process."""
    own, parent = os.getpid(), os.getppid()
    identity = sh._portable_process_identity
    start = identity(own)[1]
    assert sh._parent_pid(own) == parent and sh._is_own_session(parent)
    assert sh._parent_pid(4) == 0  # The system process refuses each look.
    for of_parent, certain in (
        (("R", start), True),
        (("R", start + 1), False),
        (None, False),  # It has ended, or it refuses the look.
    ):
        monkeypatch.setattr(
            sh,
            "_portable_process_identity",
            lambda pid: of_parent if pid == parent else ("R", start),
        )
        assert sh._parent_pid(own) == (parent if certain else 0)
        assert sh._is_own_session(parent) is certain


@pytest.mark.parametrize(
    ("answer", "absent"),
    [(None, False), (ProcessLookupError, True), (PermissionError, False), (OverflowError, False)],
)
def test_only_a_missing_process_is_absent(
    monkeypatch: pytest.MonkeyPatch, answer: type[Exception] | None, absent: bool
) -> None:
    signals: list[tuple[int, int]] = []

    def kill(pid: int, number: int) -> None:
        signals.append((pid, number))
        if answer is not None:
            raise answer

    monkeypatch.setattr(sh, "os", SimpleNamespace(name="posix", kill=kill))
    assert sh._process_is_absent(123) is absent
    assert signals == [(123, 0)]
    monkeypatch.setattr(sh, "os", SimpleNamespace(name="other", kill=kill))
    assert sh._process_is_absent(123) is False
    assert signals == [(123, 0)]


@pytest.mark.parametrize(
    ("handle", "error", "wait", "absent"),
    [
        (0, 87, None, True),  # No process has this PID.
        (0, 5, None, False),  # Access denied.
        (0, 0, None, False),
        (7, 0, 0, True),  # It has ended, but its object is still there.
        (7, 0, 258, False),  # It runs.
        (7, 0, 2**32 - 1, False),  # The question failed.
    ],
)
def test_windows_asks_the_system_and_sends_no_signal(
    monkeypatch: pytest.MonkeyPatch, handle: int, error: int, wait: int | None, absent: bool
) -> None:
    closed: list[int] = []

    class Function:
        def __init__(self, answer) -> None:
            self.answer = answer

        def __call__(self, *args):
            return self.answer(*args)

    kernel32 = SimpleNamespace(
        OpenProcess=Function(lambda access, _inherit, pid: handle if pid == 123 else 1 / 0),
        WaitForSingleObject=Function(lambda _handle, _time: wait),
        CloseHandle=Function(closed.append),
    )
    monkeypatch.setitem(sys.modules, "psutil", None)  # A normal installation has none.
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    monkeypatch.setattr(sh, "os", SimpleNamespace(name="nt"))  # It has no ``kill``.
    assert sh._process_is_absent(123) is absent
    assert closed == [handle] * bool(handle)
    assert sh._process_is_absent(2**32 + 123) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows process check")
def test_windows_sees_an_ended_process_that_still_has_a_handle() -> None:
    program = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert sh._process_is_absent(program.pid) is False
    finally:
        program.kill()
        program.communicate()
    assert sh._process_is_absent(program.pid) is True  # ``program`` keeps the handle open.
    assert sh._process_is_absent(4) is False  # The system process refuses each look.
    ended = subprocess.Popen([sys.executable, "-c", "import os; os._exit(259)"])
    ended.wait()
    assert sh._process_is_absent(ended.pid) is True  # 259 is also the code of a running one.


def test_absence_does_not_end_a_session_of_a_linux_container(
    leftover, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another system cannot see the processes of a container that shares the home."""
    paths, record = leftover
    dead = (sh._PROCESS_DEAD, None)
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: dead)
    linux = replace(record, start_time_ticks=8_000_000)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert sh._sentinel_liveness(linux) == sh._PROCESS_UNKNOWN
    assert sh._sentinel_liveness(replace(record, start_time_ticks=2**60)) == sh._PROCESS_DEAD
    monkeypatch.setattr(sys, "platform", "linux")
    assert sh._sentinel_liveness(linux) == sh._PROCESS_DEAD


def test_a_local_process_with_the_pid_of_a_container_session_proves_nothing(
    leftover, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, record = leftover
    record = replace(record, start_time_ticks=8_000_000)
    _write_private_sentinel(paths.pid_sentinel, record)
    local = (sh._PROCESS_OBSERVED, ("S", 2**60))
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: local)
    own = sh._proc_identity(os.getpid())
    monkeypatch.setattr(sh, "_proc_identity", lambda *_: own)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert _uninstall(paths, monkeypatch) == 1
    assert "active or unsafe" in capsys.readouterr().err
    assert sh.read_pid_sentinel(paths.pid_sentinel) == record


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("with_record", [True, False])
def test_shared_start_beside_an_interrupted_hand_over(
    leftover,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    complete: bool,
    with_record: bool,
) -> None:
    """Its Codex may run, and no file has the number of that process."""
    paths, record = leftover
    marker = paths.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
    _write_private_sentinel(marker, record)
    if not complete:
        marker.write_text("partial", encoding="utf-8")
    if with_record:
        _write_private_sentinel(paths.pid_sentinel, record)
    dead = (sh._PROCESS_DEAD, None)
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: dead)
    _run_beside(paths)
    (notice,) = capsys.readouterr().err.splitlines()
    number = f"PID {record.pid}" if complete else "no readable PID"
    assert f"{marker} ({number})" in notice
    with pytest.raises(sh.HomeInUseError, match="transfer sentinel.*only when no Codex uses"):
        sh.SessionLease.acquire(paths, session_id="uninstall", join_unknown=False)


@pytest.mark.parametrize("state", ["live", "other-start", "absent", "denied", "interrupted"])
@pytest.mark.parametrize("real", [True, False], ids=["disk", "simulated"])
def test_a_record_with_another_path_of_the_shared_home_is_never_replaced(
    leftover, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str, real
) -> None:
    """The process evidence can be wrong there: a start goes on, an uninstall does not.

    On macOS, other capitals name the same directory, and the path keeps them. In a
    container, a mount can do the same, and the PID of a live session is absent.
    """
    paths, record = leftover
    other = paths.home.with_name(paths.home.name.upper() if real else "same-directory")
    if real and (not other.exists() or other.resolve() == paths.home.resolve()):
        pytest.skip("this system has no second path for the directory")
    if not real:
        monkeypatch.setattr(Path, "samefile", lambda path, _home: path == other)
    record = replace(record, home=str(other))
    _write_private_sentinel(paths.pid_sentinel, record)
    if state == "interrupted":
        marker = paths.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
        _write_private_sentinel(marker, record)
    evidence = {
        "live": (sh._PROCESS_OBSERVED, ("S", record.start_time_ticks)),
        "other-start": (sh._PROCESS_OBSERVED, ("S", record.start_time_ticks + 1)),
        "absent": (sh._PROCESS_DEAD, None),
        "denied": (sh._PROCESS_UNKNOWN, None),
        "interrupted": (sh._PROCESS_DEAD, None),
    }[state]
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: evidence)
    _run_beside(paths)
    (notice,) = capsys.readouterr().err.splitlines()
    assert f"{paths.pid_sentinel} (PID {record.pid})" in notice
    before = _session_files(paths.home)
    assert uninstall._run_selected(paths=paths) == 1
    assert "selected home is active or unsafe" in capsys.readouterr().err
    assert _session_files(paths.home) == before


@pytest.mark.parametrize("own", ["sessions", "workspaces", "SESSIONS", "link", "record"])
@pytest.mark.parametrize("hand_over", ["no", "complete", "partial"])
def test_start_in_the_home_of_one_session_is_not_a_shared_start(
    leftover,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    own: str,
    hand_over: str,
) -> None:
    """CODEX_HOME can name a home that TokenPak made, while the mode is the default."""
    paths, record = leftover
    if own != "record":
        folder = "sessions" if own == "link" else own
        home = tmp_path / "tokenpak" / "companion" / "codex" / folder / "one"
        home.mkdir(parents=True)
        if own == "link":
            link = tmp_path / "link"
            try:
                link.symlink_to(home, target_is_directory=True)
            except OSError:
                pytest.skip("this account cannot make links")
            home = link
        monkeypatch.setenv(sh.ENV_CODEX_HOME, str(home))
        paths = sh.select_paths()
        assert (paths.mode, paths.home) == (sh.MODE_SHARED, home)
        record = replace(record, home=str(home.resolve()))
    else:
        record = replace(record, mode=sh.MODE_WORKSPACE)
    _write_private_sentinel(paths.pid_sentinel, record)
    state = sh._PROCESS_UNKNOWN
    if hand_over != "no":
        state = sh._PROCESS_DEAD
        marker = paths.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
        _write_private_sentinel(marker, record)
        if hand_over == "partial":
            marker.write_text("partial", encoding="utf-8")
    before = _session_files(paths.home)
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: (state, None))
    with pytest.raises(sh.HomeInUseError, match="only when no Codex uses"):
        sh.SessionLease.acquire(paths, session_id="next")
    assert _session_files(paths.home) == before
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("folder", ["sessions", "workspaces", "SESSIONS"])
@pytest.mark.parametrize("left", ["record", "marker", "both"])
def test_a_second_path_of_the_home_of_one_session_is_not_a_shared_start(
    leftover, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, folder: str, left: str
) -> None:
    """Retention sees the ended session under the first path and can delete the home."""
    paths, record = leftover
    first = tmp_path / "tokenpak" / "companion" / "codex" / folder / "one"
    record = replace(record, home=str(first))
    if left != "marker":
        _write_private_sentinel(paths.pid_sentinel, record)
    if left != "record":
        marker = paths.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
        _write_private_sentinel(marker, record)
    before = _session_files(paths.home)
    dead = (sh._PROCESS_DEAD, None)
    monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: dead)
    with pytest.raises(sh.HomeInUseError, match="only when no Codex uses"):
        sh.SessionLease.acquire(paths, session_id="next")
    assert _session_files(paths.home) == before
    assert capsys.readouterr().err == ""


@needs_private_homes
def test_own_home_refuses_an_unknown_session_and_says_what_to_do(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace", workspace_dir=tmp_path, tokenpak_home=tokenpak_home, source_home=source
    )
    sh.provision(paths)
    first = sh.SessionLease.acquire(paths, session_id="first")
    try:
        unknown = (sh._PROCESS_UNKNOWN, None)
        monkeypatch.setattr(sh, "_process_identity_evidence", lambda *_a, **_k: unknown)
        with pytest.raises(sh.HomeInUseError) as refusal:
            sh.SessionLease.acquire(paths, session_id="second")
        for text in (str(paths.pid_sentinel), f"PID {os.getpid()};", "only when no Codex uses"):
            assert text in str(refusal.value)
        assert sh.read_pid_sentinel(paths.pid_sentinel) == first.sentinel
    finally:
        first.release()


@needs_private_homes
def test_live_home_lease_refuses_parallel_owner(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    first = sh.SessionLease.acquire(paths, session_id="first")
    try:
        with pytest.raises(sh.HomeInUseError, match="already claimed"):
            sh.SessionLease.acquire(paths, session_id="second")
    finally:
        first.release()


@needs_private_homes
def test_invalid_pid_sentinel_is_never_replaced(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    paths.pid_sentinel.write_text("not validated json\n", encoding="utf-8")
    with pytest.raises(sh.HomeInUseError, match="refusing unsafe replacement"):
        sh.SessionLease.acquire(paths)
    assert paths.pid_sentinel.read_text(encoding="utf-8") == "not validated json\n"


@needs_private_homes
@pytest.mark.parametrize("kind", ["symlink", "fifo", "oversized"])
def test_nonregular_or_oversized_pid_sentinel_fails_closed_without_blocking(
    homes: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    if kind == "symlink":
        outside = tmp_path / "outside-sentinel"
        outside.write_text("do not read", encoding="utf-8")
        paths.pid_sentinel.symlink_to(outside)
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO sentinel test requires POSIX")
        os.mkfifo(paths.pid_sentinel, 0o600)
    else:
        paths.pid_sentinel.write_bytes(b"x" * (sh._MAX_SENTINEL_BYTES + 1))
        paths.pid_sentinel.chmod(0o600)

    with pytest.raises(sh.HomeInUseError, match="refusing unsafe replacement"):
        sh.SessionLease.acquire(paths)


@needs_private_homes
def test_stale_valid_sentinel_is_reclaimed_without_signalling(
    homes: tuple[Path, Path], tmp_path: Path, ended_pid: int
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="stale-test",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    stale = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=ended_pid,
        start_time_ticks=ENDED_START,
        session_id="stale",
        mode="isolated",
        home=str(paths.home.resolve()),
    )
    paths.pid_sentinel.write_text(json.dumps(asdict(stale)) + "\n", encoding="utf-8")
    paths.pid_sentinel.chmod(0o600)

    lease = sh.SessionLease.acquire(paths, session_id="replacement")
    try:
        current = sh.read_pid_sentinel(paths.pid_sentinel)
        assert current is not None
        assert current.pid == os.getpid()
        assert current.session_id == "replacement"
    finally:
        lease.release()


@needs_private_homes
def test_initial_sentinel_short_write_never_publishes_partial_canonical(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    guard = paths.home / sh._LEASE_GUARD_NAME
    guard.write_bytes(b"\0")
    guard.chmod(0o600)
    original = sh._write_all

    def fail_sentinel(fd: int, data: bytes) -> None:
        if data.startswith(b'{"home"'):
            os.write(fd, data[:7])
            raise OSError("injected partial sentinel write")
        original(fd, data)

    monkeypatch.setattr(sh, "_write_all", fail_sentinel)
    with pytest.raises(OSError, match="injected partial"):
        sh.SessionLease.acquire(paths)
    assert not paths.pid_sentinel.exists()
    assert not any(sh._SENTINEL_TEMP_RE.fullmatch(path.name) for path in paths.home.iterdir())

    monkeypatch.setattr(sh, "_write_all", original)
    lease = sh.SessionLease.acquire(paths)
    lease.release()


@needs_private_homes
def test_initial_sentinel_post_rename_enospc_rolls_back_exact_owner_for_retry(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="post-rename-enospc",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    original = sh._fsync_directory
    calls = 0

    def fail_canonical_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "injected post-rename fsync pressure")
        original(fd)

    monkeypatch.setattr(sh, "_fsync_directory", fail_canonical_fsync)
    with pytest.raises(OSError, match="post-rename fsync pressure"):
        sh.SessionLease.acquire(paths, session_id="post-rename-enospc")
    assert not paths.pid_sentinel.exists()

    lease = sh.SessionLease.acquire(paths, session_id="post-rename-enospc-retry")
    try:
        assert sh.read_pid_sentinel(paths.pid_sentinel) == lease.sentinel
    finally:
        lease.release()


@needs_private_homes
def test_initial_sentinel_temp_fsync_enospc_leaves_no_untracked_artifact(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="temp-fsync-enospc",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    original = sh._fsync_directory

    def no_space(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "injected temp directory fsync pressure")

    monkeypatch.setattr(sh, "_fsync_directory", no_space)
    with pytest.raises(OSError, match="temp directory fsync pressure"):
        sh.SessionLease.acquire(paths, session_id="temp-fsync-enospc")
    assert not paths.pid_sentinel.exists()
    assert not any(sh._is_sentinel_temp_candidate(path.name) for path in paths.home.iterdir())

    monkeypatch.setattr(sh, "_fsync_directory", original)
    lease = sh.SessionLease.acquire(paths, session_id="temp-fsync-enospc-retry")
    lease.release()


@needs_private_homes
def test_transfer_post_rename_enospc_remains_exactly_owned_for_release(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="transfer-fsync-enospc",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    lease = sh.SessionLease.acquire(paths, session_id="transfer-fsync-enospc")
    lease.begin_transfer()
    original = sh._fsync_directory
    calls = 0

    def fail_canonical_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "injected transfer canonical fsync pressure")
        original(fd)

    monkeypatch.setattr(sh, "_fsync_directory", fail_canonical_fsync)
    with pytest.raises(OSError, match="transfer canonical fsync pressure"):
        lease.transfer_to(os.getpid())
    current = sh.read_pid_sentinel(paths.pid_sentinel)
    assert current == lease.sentinel
    assert current is not None and current.pid == os.getpid()

    monkeypatch.setattr(sh, "_fsync_directory", original)
    assert lease.release() is True
    assert not paths.pid_sentinel.exists()
    assert not any(sh._is_sentinel_temp_candidate(path.name) for path in paths.home.iterdir())


@needs_private_homes
def test_partial_acquire_temp_is_recovered_but_partial_transfer_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    acquire_temp = paths.home / f".codex.pid.acquire.{uuid.uuid4().hex}.tmp"
    acquire_temp.write_text("partial", encoding="utf-8")
    acquire_temp.chmod(0o600)

    lease = sh.SessionLease.acquire(paths)
    lease.release()
    assert not acquire_temp.exists()

    transfer_temp = paths.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
    transfer_temp.write_text("partial", encoding="utf-8")
    transfer_temp.chmod(0o600)
    with pytest.raises(sh.HomeInUseError, match="partial transfer sentinel"):
        sh.SessionLease.acquire(paths)
    assert transfer_temp.exists()


@needs_private_homes
def test_complete_stale_acquire_temp_is_reclaimed(
    homes: tuple[Path, Path], tmp_path: Path, ended_pid: int
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    stale = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=ended_pid,
        start_time_ticks=ENDED_START,
        session_id="crashed-acquire",
        mode="workspace",
        home=str(paths.home.resolve()),
    )
    temp = paths.home / f".codex.pid.acquire.{uuid.uuid4().hex}.tmp"
    temp.write_text(json.dumps(asdict(stale)) + "\n", encoding="utf-8")
    temp.chmod(0o600)

    lease = sh.SessionLease.acquire(paths)
    try:
        assert not temp.exists()
        assert sh.read_pid_sentinel(paths.pid_sentinel) == lease.sentinel
    finally:
        lease.release()


def _write_proc_stat(
    proc_root: Path, pid: int, *, state: str = "S", start_ticks: int = 100
) -> None:
    stat_path = proc_root / str(pid) / "stat"
    stat_path.parent.mkdir(parents=True)
    fields = [state, *(["0"] * 18), str(start_ticks)]
    stat_path.write_text(f"{pid} (fixture process) {' '.join(fields)}\n", encoding="utf-8")


def test_portable_posix_identity_uses_locale_stable_start_time(monkeypatch) -> None:
    if os.name != "posix":
        pytest.skip("POSIX ps fallback test")
    captured: dict[str, object] = {}

    class Result:
        returncode = 0
        stdout = "S+ Sat Jul 11 18:00:00 2026\n"

    def fake_run(*args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs["env"]
        return Result()

    monkeypatch.setattr(sh.subprocess, "run", fake_run)

    first = sh._portable_process_identity(123)
    second = sh._portable_process_identity(123)

    assert first == second
    assert first is not None and first[0] == "S" and first[1] > 0
    assert captured["env"]["LC_ALL"] == "C"


def test_proc_stat_read_failure_is_unknown_without_portable_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_root = tmp_path / "proc"
    _write_proc_stat(proc_root, 123, start_ticks=77)
    target = proc_root / "123" / "stat"
    original = Path.read_text

    def unreadable(path: Path, *args, **kwargs):
        if path == target:
            raise PermissionError(errno.EACCES, "injected unreadable proc stat")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)

    evidence, identity = sh._process_identity_evidence(123, proc_root=proc_root)

    assert evidence == sh._PROCESS_UNKNOWN
    assert identity is None


@needs_private_homes
def test_linux_proc_read_failure_never_publishes_portable_lease_identity(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="linux-proc-read-failure",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    target = Path("/proc") / str(os.getpid()) / "stat"
    original = Path.read_text

    def unreadable(path: Path, *args, **kwargs):
        if path == target:
            raise PermissionError(errno.EACCES, "injected Linux proc stat failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(
        sh,
        "_portable_process_identity",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("Linux lease publication must not cross identity domains")
        ),
    )

    with pytest.raises(RuntimeError, match="cannot validate launcher PID"):
        sh.SessionLease.acquire(paths)

    assert not paths.home.exists()
    assert not paths.pid_sentinel.exists()


def test_nonlinux_default_proc_absence_uses_portable_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = 2_000_000_000
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        sh,
        "_portable_process_identity",
        lambda candidate: ("S", 77) if candidate == pid else None,
    )

    assert sh._proc_identity(pid) == ("S", 77)


def test_shared_lease_path_backend_supports_platforms_without_directory_fds(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, _tokenpak_home = homes
    paths = sh.select_paths(
        "shared",
        workspace_dir=tmp_path,
        source_home=source,
        selected_home=source,
    )

    def path_backend(selected: sh.SessionPaths):
        selected.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        return None

    monkeypatch.setattr(sh, "_open_selected_home", path_backend)
    lease = sh.SessionLease.acquire(paths, session_id="path-backend")
    try:
        assert sh.read_pid_sentinel(paths.pid_sentinel) == lease.sentinel
    finally:
        lease.release()
    assert not paths.pid_sentinel.exists()


@needs_private_homes
def test_stopped_lease_owner_is_still_live_and_refused(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    proc_root = tmp_path / "proc"
    _write_proc_stat(proc_root, 101, state="T", start_ticks=11)
    _write_proc_stat(proc_root, 202, state="R", start_ticks=22)
    stopped = sh.SessionLease.acquire(paths, pid=101, session_id="stopped", proc_root=proc_root)
    try:
        with pytest.raises(sh.HomeInUseError, match="already claimed by PID 101"):
            sh.SessionLease.acquire(paths, pid=202, session_id="second", proc_root=proc_root)
    finally:
        stopped.release()


@needs_private_homes
def test_dead_process_cannot_acquire_or_receive_lease(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="dead-owner",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    proc_root = tmp_path / "proc"
    _write_proc_stat(proc_root, 303, state="Z", start_ticks=33)
    _write_proc_stat(proc_root, 606, state="R", start_ticks=66)
    with pytest.raises(RuntimeError, match="is not running"):
        sh.SessionLease.acquire(paths, pid=303, proc_root=proc_root)
    lease = sh.SessionLease.acquire(paths, pid=606, proc_root=proc_root)
    try:
        with pytest.raises(RuntimeError, match="is not running"):
            lease.transfer_to(303)
    finally:
        lease.release()


@needs_private_homes
@pytest.mark.parametrize(
    "next_state,next_ticks,accepted",
    [
        ("S", 33, True),
        ("D", 33, True),
        ("T", 33, True),
        ("S", 34, False),
        ("Z", 33, False),
        ("X", 33, False),
        ("x", 33, False),
        (None, 33, False),
    ],
)
def test_transfer_checks_incarnation_and_liveness_separately(
    homes, tmp_path, monkeypatch, next_state, next_ticks, accepted
):
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="state-transition",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    proc_root = tmp_path / "proc"
    _write_proc_stat(proc_root, 606, state="R", start_ticks=66)
    _write_proc_stat(proc_root, 303, state="R", start_ticks=33)
    lease = sh.SessionLease.acquire(paths, pid=606, proc_root=proc_root)
    parent = lease.sentinel
    original = sh._proc_identity
    observed_child = False

    def changing_process(pid, root=Path("/proc")):
        nonlocal observed_child
        identity = original(pid, root)
        if pid == 303 and not observed_child:
            observed_child = True
            if next_state is None:
                (proc_root / "303" / "stat").unlink()
            else:
                stat_path = proc_root / "303" / "stat"
                raw = stat_path.read_text()
                prefix, fields = raw.rsplit(")", 1)
                values = fields.split()
                values[0] = next_state
                values[19] = str(next_ticks)
                stat_path.write_text(prefix + ") " + " ".join(values))
        return identity

    monkeypatch.setattr(sh, "_proc_identity", changing_process)
    try:
        if accepted:
            lease.transfer_to(303)
            child = sh.read_pid_sentinel(paths.pid_sentinel)
            assert child.pid == 303 and child.start_time_ticks == 33
            assert sh.sentinel_is_live(child, expected_home=paths.home, proc_root=proc_root)
        else:
            with pytest.raises(sh.HomeInUseError, match="changed during handoff"):
                lease.transfer_to(303)
            assert sh.read_pid_sentinel(paths.pid_sentinel) == parent
    finally:
        lease.release()


@needs_private_homes
def test_live_wrong_home_sentinel_is_preserved(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    proc_root = tmp_path / "proc"
    _write_proc_stat(proc_root, 404, state="S", start_ticks=44)
    _write_proc_stat(proc_root, 505, state="R", start_ticks=55)
    wrong = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=404,
        start_time_ticks=44,
        session_id="wrong-home",
        mode="workspace",
        home=str(tmp_path / "different-home"),
    )
    original = json.dumps(asdict(wrong)) + "\n"
    paths.pid_sentinel.write_text(original, encoding="utf-8")
    paths.pid_sentinel.chmod(0o600)

    with pytest.raises(sh.HomeInUseError, match="bound to another home"):
        sh.SessionLease.acquire(paths, pid=505, proc_root=proc_root)
    assert paths.pid_sentinel.read_text(encoding="utf-8") == original


@needs_private_homes
def test_release_removes_only_exact_sentinel(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="exact-release",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    lease = sh.SessionLease.acquire(paths, session_id="exact-release")
    changed = sh.PidSentinel(
        schema=lease.sentinel.schema,
        pid=lease.sentinel.pid,
        start_time_ticks=lease.sentinel.start_time_ticks + 1,
        session_id=lease.sentinel.session_id,
        mode=lease.sentinel.mode,
        home=lease.sentinel.home,
    )
    paths.pid_sentinel.write_text(json.dumps(asdict(changed)) + "\n", encoding="utf-8")
    paths.pid_sentinel.chmod(0o600)

    assert lease.release() is False
    assert sh.read_pid_sentinel(paths.pid_sentinel) == changed


def _retention_home(
    source: Path,
    tokenpak_home: Path,
    tmp_path: Path,
    name: str,
    *,
    age_s: float = 120.0,
    payload_bytes: int = 0,
) -> sh.SessionPaths:
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id=name,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    if payload_bytes:
        (paths.home / "payload.bin").write_bytes(b"x" * payload_bytes)
    timestamp = time.time() - age_s
    os.utime(paths.home, (timestamp, timestamp))
    return paths


@needs_private_homes
def test_retention_enforces_five_homes_oldest_first(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    created = [
        _retention_home(source, tokenpak_home, tmp_path, f"session-{index}", age_s=600 - index)
        for index in range(6)
    ]

    result = sh.cleanup_isolated_homes(tokenpak_home)

    assert result.removed == (created[0].home,)
    assert len(result.after.homes) == sh.RETENTION_MAX_HOMES
    assert all(path.home.exists() for path in created[1:])


@needs_private_homes
def test_retention_age_and_size_thresholds(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    exact = _retention_home(
        source,
        tokenpak_home,
        tmp_path,
        "exact-age",
        age_s=sh.RETENTION_MAX_AGE_S - 10,
    )
    old = _retention_home(
        source,
        tokenpak_home,
        tmp_path,
        "over-age",
        age_s=sh.RETENTION_MAX_AGE_S + 10,
    )
    result = sh.cleanup_isolated_homes(tokenpak_home)
    assert old.home in result.removed
    assert exact.home.exists()

    sized = _retention_home(source, tokenpak_home, tmp_path, "over-size", payload_bytes=4096)
    monkeypatch.setattr(sh, "RETENTION_MAX_TOTAL_BYTES", 1)
    result = sh.cleanup_isolated_homes(tokenpak_home)
    assert sized.home in result.removed


def test_retention_plan_exact_boundaries_do_not_evict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sh, "RETENTION_MAX_TOTAL_BYTES", 100)
    info = sh._IsolatedHomeInfo(
        path=tmp_path / "exact",
        device=1,
        inode=1,
        mtime=1.0,
        age_s=sh.RETENTION_MAX_AGE_S,
        size_bytes=100,
        size_complete=True,
        state="orphan-stale",
    )
    report = sh._RetentionReport(tmp_path, (info,), 100, True)
    assert sh._retention_plan(report, preserve_home=None, remove_all_orphans=False) == []

    over = sh._IsolatedHomeInfo(
        **{**info.__dict__, "path": tmp_path / "over", "age_s": info.age_s + 1}
    )
    report = sh._RetentionReport(tmp_path, (over,), 101, True)
    assert sh._retention_plan(report, preserve_home=None, remove_all_orphans=False) == [
        (over, "age")
    ]
    over_size = sh._IsolatedHomeInfo(
        **{
            **info.__dict__,
            "path": tmp_path / "over-size",
            "age_s": sh.RETENTION_MAX_AGE_S - 1,
            "size_bytes": 101,
        }
    )
    report = sh._RetentionReport(tmp_path, (over_size,), 101, True)
    assert sh._retention_plan(report, preserve_home=None, remove_all_orphans=False) == [
        (over_size, "size")
    ]


@needs_private_homes
def test_retention_preserves_live_and_malformed_sentinel_homes(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    live = _retention_home(source, tokenpak_home, tmp_path, "live-retention")
    malformed = _retention_home(source, tokenpak_home, tmp_path, "malformed-retention")
    malformed.pid_sentinel.write_text("partial", encoding="utf-8")
    malformed.pid_sentinel.chmod(0o600)
    lease = sh.SessionLease.acquire(live, session_id="live-retention")
    try:
        result = sh.cleanup_isolated_homes(
            tokenpak_home,
            remove_all_orphans=True,
        )
        assert result.removed == ()
        assert live.home.exists()
        assert malformed.home.exists()
        states = {home.path.name: home.state for home in result.after.homes}
        assert states["live-retention"] == "active"
        assert states["malformed-retention"] == "unsafe"
    finally:
        lease.release()


def _write_private_sentinel(path: Path, sentinel: sh.PidSentinel) -> None:
    path.write_text(json.dumps(asdict(sentinel)) + "\n", encoding="utf-8")
    path.chmod(0o600)


@needs_private_homes
@pytest.mark.parametrize("phase", ["acquire", "transfer"])
def test_retention_partial_temp_artifact_protects_home(
    homes: tuple[Path, Path], tmp_path: Path, phase: str
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, f"partial-{phase}")
    artifact = candidate.home / f".codex.pid.{phase}.{uuid.uuid4().hex}.tmp"
    artifact.write_text("partial", encoding="utf-8")
    artifact.chmod(0o600)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert artifact.is_file()
    state = {home.path: home.state for home in result.after.homes}
    assert state[candidate.home] == "unsafe"
    assert result.errors and "inventory incomplete" in result.errors[-1]


@needs_private_homes
@pytest.mark.parametrize("suffix", ["not-a-publisher-uuid", "contains\nnewline"])
def test_retention_invalid_temp_pattern_is_recognized_and_protected(
    homes: tuple[Path, Path], tmp_path: Path, suffix: str
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "invalid-temp-pattern")
    artifact = candidate.home / f".codex.pid.acquire.{suffix}.tmp"
    artifact.write_text("partial", encoding="utf-8")
    artifact.chmod(0o600)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert artifact.is_file()
    assert result.after.homes[0].state == "unsafe"


@needs_private_homes
@pytest.mark.parametrize("phase", ["acquire", "transfer"])
def test_retention_live_temp_artifact_protects_before_sqlite_open(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from tokenpak.companion.codex import state_lock

    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, f"live-{phase}")
    identity = sh._proc_identity(os.getpid())
    assert identity is not None
    live = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=os.getpid(),
        start_time_ticks=identity[1],
        session_id=f"live-{phase}",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    artifact = candidate.home / f".codex.pid.{phase}.{uuid.uuid4().hex}.tmp"
    _write_private_sentinel(artifact, live)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))
    assert not list(candidate.home.glob("*.sqlite*"))
    monkeypatch.setattr(
        state_lock,
        "probe",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("temp-protected home must not reach SQLite holder probing")
        ),
    )

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    info = next(home for home in result.after.homes if home.path == candidate.home)
    assert info.state == "active"
    assert info.pid == os.getpid()


@needs_private_homes
def test_retention_dead_parent_and_live_child_transfer_temp_preserves_home(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenpak.companion.codex import state_lock

    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "dead-parent-live-child")
    dead_parent = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=2_000_000_000,
        start_time_ticks=1,
        session_id="dead-parent-live-child",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    _write_private_sentinel(candidate.pid_sentinel, dead_parent)
    identity = sh._proc_identity(os.getpid())
    assert identity is not None
    live_child = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=os.getpid(),
        start_time_ticks=identity[1],
        session_id=dead_parent.session_id,
        mode="isolated",
        home=dead_parent.home,
    )
    transfer = candidate.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
    _write_private_sentinel(transfer, live_child)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))
    assert not list(candidate.home.glob("*.sqlite*"))
    monkeypatch.setattr(
        state_lock,
        "probe",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("live transfer temp must protect before SQLite probing")
        ),
    )

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert sh.read_pid_sentinel(candidate.pid_sentinel) == dead_parent
    assert sh.read_pid_sentinel(transfer) == live_child
    info = next(home for home in result.after.homes if home.path == candidate.home)
    assert info.state == "active"
    assert info.pid == os.getpid()


@needs_private_homes
def test_retention_unknown_temp_pid_evidence_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "unknown-temp-pid")
    identity = sh._proc_identity(os.getpid())
    assert identity is not None
    live = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=os.getpid(),
        start_time_ticks=identity[1],
        session_id="unknown-temp-pid",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    artifact = candidate.home / f".codex.pid.acquire.{uuid.uuid4().hex}.tmp"
    _write_private_sentinel(artifact, live)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))
    monkeypatch.setattr(
        sh,
        "_process_identity_evidence",
        lambda *_a, **_k: (sh._PROCESS_UNKNOWN, None),
    )

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert result.after.homes[0].state == "unsafe"


@needs_private_homes
def test_retention_unknown_canonical_pid_evidence_fails_closed(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "unknown-canonical-pid")
    identity = sh._proc_identity(os.getpid())
    assert identity is not None
    canonical = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=os.getpid(),
        start_time_ticks=identity[1],
        session_id="unknown-canonical-pid",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    _write_private_sentinel(candidate.pid_sentinel, canonical)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))
    monkeypatch.setattr(
        sh,
        "_process_identity_evidence",
        lambda *_a, **_k: (sh._PROCESS_UNKNOWN, None),
    )

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert result.after.homes[0].state == "unsafe"


@needs_private_homes
def test_retention_pid_reuse_is_proven_stale_and_reclaimable(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "reused-canonical-pid")
    proc_root = tmp_path / "reuse-proc"
    _write_proc_stat(proc_root, 4242, start_ticks=22)
    reused = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=4242,
        start_time_ticks=11,
        session_id="reused-canonical-pid",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    _write_private_sentinel(candidate.pid_sentinel, reused)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))

    result = sh.cleanup_isolated_homes(
        tokenpak_home,
        remove_all_orphans=True,
        proc_root=proc_root,
    )

    assert result.removed == (candidate.home,)
    assert not candidate.home.exists()


@needs_private_homes
def test_missing_proc_root_is_unknown_and_never_reclaimable(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "missing-proc-root")
    canonical = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=4242,
        start_time_ticks=11,
        session_id="missing-proc-root",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    _write_private_sentinel(candidate.pid_sentinel, canonical)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))
    missing_proc = tmp_path / "proc-not-mounted"

    result = sh.cleanup_isolated_homes(
        tokenpak_home,
        remove_all_orphans=True,
        proc_root=missing_proc,
    )

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert result.after.homes[0].state == "unsafe"


@needs_private_homes
def test_retention_complete_dead_transfer_remains_protected_handoff(
    homes: tuple[Path, Path], tmp_path: Path, ended_pid: int
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "dead-handoff")
    handoff = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=ended_pid,
        start_time_ticks=ENDED_START,
        session_id="dead-handoff",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    artifact = candidate.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"
    _write_private_sentinel(artifact, handoff)
    old = time.time() - 300
    os.utime(candidate.home, (old, old))

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert result.after.homes[0].state == "handoff"
    assert result.errors and "inventory incomplete" in result.errors[-1]


@needs_private_homes
def test_retention_never_touches_workspace_homes(homes: tuple[Path, Path], tmp_path: Path) -> None:
    source, tokenpak_home = homes
    workspace = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(workspace)
    isolated = _retention_home(source, tokenpak_home, tmp_path, "isolated-only")

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == (isolated.home,)
    assert workspace.home.exists()


@needs_private_homes
def test_isolated_leaf_creation_and_sentinel_publication_hold_retention_guard(
    homes: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="coordinated-publication",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    entered_leaf = threading.Event()
    allow_publication = threading.Event()
    cleanup_done = threading.Event()
    original = sh._open_isolated_leaf_at
    leases: list[sh.SessionLease] = []
    cleanups: list[sh._CleanupResult] = []
    errors: list[BaseException] = []
    monkeypatch.setattr(sh, "_GUARD_LOCK_TIMEOUT_S", 30.0)

    def paused_leaf(selected: sh.SessionPaths, root_fd: int) -> int:
        entered_leaf.set()
        if not allow_publication.wait(5):
            raise RuntimeError("timed out waiting to publish isolated leaf")
        return original(selected, root_fd)

    def acquire() -> None:
        try:
            leases.append(sh.SessionLease.acquire(paths, session_id="coordinated-publication"))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    def cleanup() -> None:
        try:
            cleanups.append(sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            cleanup_done.set()

    monkeypatch.setattr(sh, "_open_isolated_leaf_at", paused_leaf)
    acquire_thread = threading.Thread(target=acquire)
    acquire_thread.start()
    assert entered_leaf.wait(5)

    cleanup_thread = threading.Thread(target=cleanup)
    cleanup_thread.start()
    assert not cleanup_done.wait(0.1)
    allow_publication.set()
    acquire_thread.join(30)
    cleanup_thread.join(30)

    assert not acquire_thread.is_alive()
    assert not cleanup_thread.is_alive()
    assert errors == []
    assert len(leases) == 1
    assert len(cleanups) == 1
    assert cleanups[0].removed == ()
    assert paths.home.is_dir()
    assert sh.read_pid_sentinel(paths.pid_sentinel) == leases[0].sentinel
    leases[0].release()


@needs_private_homes
def test_lifecycle_thread_guard_acquisition_is_bounded(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    paths = sh.select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    guard_file = tmp_path / "bounded-thread-guard"
    guard_fd = os.open(guard_file, os.O_RDWR | os.O_CREAT, 0o600)
    held = threading.Event()
    release = threading.Event()

    def hold_thread_guard() -> None:
        with sh._THREAD_LEASE_LOCK:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold_thread_guard)
    holder.start()
    assert held.wait(5)
    monkeypatch.setattr(sh, "_GUARD_LOCK_TIMEOUT_S", 0.05)
    started = time.monotonic()
    try:
        with pytest.raises(sh.HomeInUseError, match="thread guard"):
            with sh._bounded_guard_lock(guard_fd):
                raise AssertionError("bounded guard unexpectedly acquired")
        assert time.monotonic() - started < 0.25
    finally:
        os.close(guard_fd)
        release.set()
        holder.join(5)
    assert not holder.is_alive()


@needs_private_homes
def test_cleanup_failure_leaves_quarantine_and_durable_receipt(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    isolated = _retention_home(source, tokenpak_home, tmp_path, "quarantine-crash")

    def fail_cleanup(*_args, **_kwargs):
        raise sh.HomeInUseError("injected cleanup crash")

    original = sh._remove_tree_contents_at
    monkeypatch.setattr(sh, "_remove_tree_contents_at", fail_cleanup)
    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.errors and "injected cleanup crash" in result.errors[0]
    assert not isolated.home.exists()
    root = sh.sessions_root(tokenpak_home)
    assert any(path.name.startswith(sh._RETENTION_QUARANTINE_PREFIX) for path in root.iterdir())
    receipt = root / sh._RETENTION_RECEIPT_NAME
    assert '"action": "planned"' in receipt.read_text(encoding="utf-8")

    monkeypatch.setattr(sh, "_remove_tree_contents_at", original)
    recovered = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert recovered.errors == ()
    assert recovered.removed == (isolated.home,)
    assert not any(path.name.startswith(sh._RETENTION_QUARANTINE_PREFIX) for path in root.iterdir())
    assert '"action": "completed"' in receipt.read_text(encoding="utf-8")


@needs_private_homes
def test_unproven_quarantine_is_preserved_with_explicit_error(
    homes: tuple[Path, Path],
) -> None:
    _source, tokenpak_home = homes
    opened = sh._open_managed_sessions_root(tokenpak_home, create=True)
    assert opened is not None
    _root, root_fd = opened
    os.close(root_fd)
    root = sh.sessions_root(tokenpak_home)
    quarantine = root / f"{sh._RETENTION_QUARANTINE_PREFIX}{uuid.uuid4().hex}"
    quarantine.mkdir(mode=0o700)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert quarantine.is_dir()
    assert result.errors and "no planned retention receipt" in result.errors[0]


@needs_private_homes
def test_conflicting_quarantine_receipts_never_purge(
    homes: tuple[Path, Path],
) -> None:
    _source, tokenpak_home = homes
    opened = sh._open_managed_sessions_root(tokenpak_home, create=True)
    assert opened is not None
    root, root_fd = opened
    quarantine_name = f"{sh._RETENTION_QUARANTINE_PREFIX}{uuid.uuid4().hex}"
    quarantine = root / quarantine_name
    quarantine.mkdir(mode=0o700)
    (quarantine / "keep.txt").write_text("preserve", encoding="utf-8")
    info = quarantine.stat()
    base = {
        "schema": "tokenpak.codex.retention.v1",
        "action": "planned",
        "home": "receipt-victim",
        "device": info.st_dev,
        "inode": info.st_ino,
        "size_bytes": 1,
        "reason": "count",
        "quarantine": quarantine_name,
        "timestamp_ns": time.time_ns(),
    }
    try:
        sh._append_retention_receipt(root_fd, base)
        sh._append_retention_receipt(
            root_fd,
            {**base, "home": "different-home", "inode": info.st_ino + 1},
        )
    finally:
        os.close(root_fd)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert quarantine.is_dir()
    assert (quarantine / "keep.txt").read_text(encoding="utf-8") == "preserve"
    assert any("conflicting planned retention receipts" in error for error in result.errors)


@needs_private_homes
def test_malformed_quarantine_reason_is_preserved_as_invalid_receipt(
    homes: tuple[Path, Path],
) -> None:
    _source, tokenpak_home = homes
    opened = sh._open_managed_sessions_root(tokenpak_home, create=True)
    assert opened is not None
    root, root_fd = opened
    os.close(root_fd)
    quarantine_name = f"{sh._RETENTION_QUARANTINE_PREFIX}{uuid.uuid4().hex}"
    quarantine = root / quarantine_name
    quarantine.mkdir(mode=0o700)
    (quarantine / "keep.txt").write_text("preserve", encoding="utf-8")
    info = quarantine.stat()
    malformed = {
        "schema": "tokenpak.codex.retention.v1",
        "action": "planned",
        "home": "receipt-victim",
        "device": info.st_dev,
        "inode": info.st_ino,
        "size_bytes": 1,
        "quarantine": quarantine_name,
        "timestamp_ns": time.time_ns(),
    }
    receipt = root / sh._RETENTION_RECEIPT_NAME
    receipt.write_text(json.dumps(malformed) + "\n", encoding="utf-8")
    receipt.chmod(0o600)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert quarantine.is_dir()
    assert (quarantine / "keep.txt").read_text(encoding="utf-8") == "preserve"
    assert any("invalid retention receipt" in error for error in result.errors)


@needs_private_homes
def test_deeply_nested_quarantine_receipt_is_preserved_as_invalid(
    homes: tuple[Path, Path],
) -> None:
    _source, tokenpak_home = homes
    opened = sh._open_managed_sessions_root(tokenpak_home, create=True)
    assert opened is not None
    root, root_fd = opened
    os.close(root_fd)
    quarantine = root / f"{sh._RETENTION_QUARANTINE_PREFIX}{uuid.uuid4().hex}"
    quarantine.mkdir(mode=0o700)
    marker = quarantine / "keep.txt"
    marker.write_text("preserve", encoding="utf-8")

    # Newer CPython decoders can exceed sys.getrecursionlimit() before raising.
    depth = 100_000
    line = b'{"extra":' + b"[" * depth + b"0" + b"]" * depth + b"}"
    with pytest.raises(RecursionError):
        json.loads(line)
    receipt = root / sh._RETENTION_RECEIPT_NAME
    receipt.write_bytes(line + b"\n")
    receipt.chmod(0o600)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert marker.read_text(encoding="utf-8") == "preserve"
    assert receipt.read_bytes() == line + b"\n"
    assert result.errors[0] == "invalid retention receipt at line 1"


_MISSING_RECEIPT_VALUE = object()
_INVALID_RECEIPT_VALUES = [
    _MISSING_RECEIPT_VALUE,
    None,
    [],
    {},
    float("nan"),
    float("inf"),
    -1,
    0.5,
    True,
    "\ud800",
]


@needs_private_homes
@pytest.mark.parametrize("through_launcher", [False, True], ids=["cleanup", "launcher"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(field, value, id=f"{field}-{index}")
        for field in (
            "schema",
            "action",
            "quarantine",
            "home",
            "device",
            "inode",
            "size_bytes",
            "timestamp_ns",
            "reason",
        )
        for index, value in enumerate(_INVALID_RECEIPT_VALUES)
    ]
    + [
        ("schema", "tokenpak.codex.retention.v2"),
        ("action", "unknown"),
        ("action", 0),
        ("quarantine", "../outside"),
        ("home", ""),
        ("device", "0"),
        ("inode", "1"),
        ("inode", 0),
        ("size_bytes", "0"),
        ("timestamp_ns", "1"),
        ("timestamp_ns", 0),
        ("reason", ""),
        (None, b"[]"),
        (None, b"null"),
        (None, b"{"),
        (None, b'{"bad":"\xff"}'),
        (None, b"\xef\xbb\xbf"),
        (None, b""),
        pytest.param(
            None, b'{"extra":' + b"[" * 100_000 + b"0" + b"]" * 100_000 + b"}", id="recursion"
        ),
        ("oversized-integer", None),
    ],
)
def test_invalid_quarantine_receipt_preserves_inventory(
    homes: tuple[Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str | None,
    value: object,
    through_launcher: bool,
) -> None:
    source, tokenpak_home = homes
    paths = _retention_home(source, tokenpak_home, tmp_path, "ordinary-orphan")
    root = sh.sessions_root(tokenpak_home)
    quarantine = root / f"{sh._RETENTION_QUARANTINE_PREFIX}{uuid.uuid4().hex}"
    quarantine.mkdir(mode=0o700)
    marker = quarantine / "keep.txt"
    marker.write_text("preserve", encoding="utf-8")
    info = quarantine.stat()
    record = {
        "schema": "tokenpak.codex.retention.v1",
        "action": "planned",
        "quarantine": quarantine.name,
        "home": "quarantined-home",
        "device": info.st_dev,
        "inode": info.st_ino,
        "size_bytes": 0,
        "timestamp_ns": 1,
        "reason": "count",
    }
    if field == "oversized-integer":
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if not 0 < limit < sh._RETENTION_MAX_RECEIPT_BYTES - 1024:
            pytest.skip("no decimal digit limit within the receipt size limit")
        line = json.dumps(record).encode()[:-1] + b', "extra": ' + b"9" * (limit + 1) + b"}"
        with pytest.raises(ValueError, match="digit"):
            json.loads(line)
    elif field is None:
        assert isinstance(value, bytes)
        line = value
    else:
        if value is _MISSING_RECEIPT_VALUE:
            del record[field]
        else:
            record[field] = value
        line = json.dumps(record).encode()
    raw = b"\n" + line + b"\n" if line else b""
    receipt = root / sh._RETENTION_RECEIPT_NAME
    receipt.write_bytes(raw)
    receipt.chmod(0o600)

    if through_launcher:
        result = launcher._run_isolated_retention(
            sh, paths, phase="pre-sweep", preserve_home=None, remove_all_orphans=True
        )
    else:
        result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert marker.read_text(encoding="utf-8") == "preserve"
    assert receipt.read_bytes() == raw
    assert paths.home.is_dir()
    expected = "invalid retention receipt at line 2" if line else "no planned retention receipt"
    if through_launcher:
        assert expected in capsys.readouterr().err
    assert result is not None
    assert result.removed == ()
    assert expected in result.errors[0]
    assert result.errors[-1] == "isolated-home inventory incomplete; preserving all ordinary homes"


@needs_private_homes
def test_incomplete_retention_inventory_preserves_all_ordinary_homes(
    homes: tuple[Path, Path], tmp_path: Path
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "rechecked")
    outside = tmp_path / "outside-retention"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    escape = sh.sessions_root(tokenpak_home) / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert result.errors and "inventory incomplete" in result.errors[-1]
    assert candidate.home.exists()
    assert escape.is_symlink()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


@needs_private_homes
def test_retention_rechecks_candidate_before_removal(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "rechecked")
    original = sh._inspect_isolated_home_at
    calls = 0

    def becomes_active(*args, **kwargs):
        nonlocal calls
        info = original(*args, **kwargs)
        if info.path == candidate.home:
            calls += 1
            if calls == 2:
                return sh._IsolatedHomeInfo(
                    **{**info.__dict__, "state": "active", "pid": os.getpid()}
                )
        return info

    monkeypatch.setattr(sh, "_inspect_isolated_home_at", becomes_active)
    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.errors and "changed before cleanup" in result.errors[0]
    assert candidate.home.exists()


@needs_private_homes
def test_retention_rechecks_sentinel_artifacts_after_holder_probe(
    homes: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenpak.companion.codex import state_lock

    source, tokenpak_home = homes
    candidate = _retention_home(source, tokenpak_home, tmp_path, "post-probe-race")
    identity = sh._proc_identity(os.getpid())
    assert identity is not None
    live = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=os.getpid(),
        start_time_ticks=identity[1],
        session_id="post-probe-race",
        mode="isolated",
        home=str(candidate.home.resolve()),
    )
    transfer = candidate.home / f".codex.pid.transfer.{uuid.uuid4().hex}.tmp"

    def raced_probe(home, *, deadline=None):
        assert home == candidate.home
        _write_private_sentinel(transfer, live)
        return state_lock.LockStatus(
            home=home,
            db_path=home / "state.sqlite",
            exists=False,
            locked=False,
        )

    monkeypatch.setattr(state_lock, "probe", raced_probe)

    result = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)

    assert result.removed == ()
    assert candidate.home.is_dir()
    assert transfer.is_file()
    assert result.errors and "changed after holder inspection" in result.errors[0]
