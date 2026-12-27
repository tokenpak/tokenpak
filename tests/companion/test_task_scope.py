# SPDX-License-Identifier: Apache-2.0
"""Which project a record belongs to, and what a person can read in a new session.

The folders are real, because the number of a folder comes from the file system.
"""

from __future__ import annotations

import errno
import io
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.companion import _task_scope
from tokenpak.companion._task_access import Actor
from tokenpak.companion._task_capture import CaptureKeyError, remove
from tokenpak.companion._task_scope import folder_id, root_id

from .test_task_capture import (  # noqa: F401 - host is a fixture
    DAY,
    FOLDER,
    KEY,
    ME,
    NEW,
    OTHER,
    SECOND,
    SECRET,
    SOURCE,
    START,
    TASK,
    Host,
    digest,
    file_bytes,
    host,
    note,
    rows,
    save,
    saved_ids,
    state,
)

ALPHA, BETA = TASK.project, "beta"
WINDOWS = sys.platform == "win32"
SUPPORTED = WINDOWS or (sys.platform == "linux" and platform.machine() in ("x86_64", "aarch64"))
only_supported = pytest.mark.skipif(not SUPPORTED, reason="No folder has an ID on this system")


@pytest.fixture
def disk(tmp_path, monkeypatch):
    """A folder on a disk that gives IDs, with a home folder beside the projects.

    The temporary folder of the tests can be in memory on Linux, where none has an ID.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for parent in (tmp_path, tempfile.gettempdir(), "/var/tmp"):
        if not os.path.isdir(parent):
            continue
        base = Path(tempfile.mkdtemp(prefix="scope-", dir=parent)).resolve()
        probe = base / "probe"
        probe.mkdir()
        if root_id(probe, KEY):
            break
        shutil.rmtree(base)
    else:
        message = "No disk here gives folder IDs, so nothing was proven"
        pytest.fail(message) if os.environ.get("CI") else pytest.skip(message)
    probe.rmdir()
    home = base / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    yield base
    shutil.rmtree(base, ignore_errors=True)


def git(path):
    (path / ".git").mkdir(parents=True)
    return path


class Site:
    """Folders on a disk, the list of a host, and an enrolled source at position 0."""

    def __init__(self, host, disk):  # noqa: F811
        self.host, self.disk, self.position, self.version = host, disk, 0, 1
        self.listed = {}
        for name in ("a", "a/inner", "b"):
            git(disk / name)
        for name in ("a/sub/deep", "plain/work", "mono/pack/src"):
            (disk / name).mkdir(parents=True)
        (disk / "mono" / ".git").mkdir()
        for name in ("tree", "a/tree"):  # As ``git worktree`` makes them.
            (disk / name).mkdir()
            (disk / name / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        host.capture().enroll(0)
        host.now += 5
        self.list(a=ALPHA, b=BETA)

    def list(self, **folders):
        """Give the host this list: a folder, with ``__`` for a slash, and its projects."""
        pairs = set()
        for name, projects in folders.items():
            found = root_id(self.disk / name.replace("__", "/"), KEY)
            assert found
            pairs |= {(project, found) for project in projects.split()}
        self.use(pairs)

    def use(self, pairs):
        self.host.folders, self.version = frozenset(pairs), self.version + 1
        self.host.service.replace(self.host.policy(self.version))

    def folder(self, path):
        listed = {found for _, found in self.host.folders}
        return folder_id(self.disk / path, KEY, listed)

    @property
    def own(self):
        return self.host.capture(version=self.version)

    def saved(self, *paths):
        """Whether one batch with a record from each path is saved. A refusal changes nothing."""
        start, before = self.position, state(self.host.path)
        folders = tuple(None if path is None else self.folder(path) for path in paths)
        records = tuple(
            note(f"m-{start + i}", start + i, start + i + 1, **NEW) for i in range(len(paths))
        )
        try:
            self.own.commit(start, records, start + len(paths), folders)
        except PermissionError as error:
            assert str(error) == "Task access denied"
            assert state(self.host.path) == before
            return False
        self.position += len(paths)
        assert saved_ids(self.own)[-len(paths) :] == [item.native_id for item in records]
        return True


@pytest.fixture
def site(host, disk):  # noqa: F811
    return Site(host, disk)


# The folder of a record


@only_supported
@pytest.mark.parametrize(
    ("listed", "path", "expected"),
    [
        ({"a": ALPHA}, "a", True),
        ({"a": ALPHA}, "a/sub/deep", True),
        ({"a": ALPHA}, "b", False),
        ({"a": ALPHA}, "plain/work", False),
        ({"a": ALPHA}, None, False),
        ({"a": ALPHA, "b": BETA}, "b", False),
        ({"a": ALPHA}, "a/sub/../../a/sub", True),
        ({"a": ALPHA}, "a/inner", False),
        ({"a": ALPHA, "a__inner": ALPHA}, "a/inner", True),
        ({"a": ALPHA, "a__inner": BETA}, "a/inner", False),
        ({"a": ALPHA, "a__inner": BETA}, "a/sub", True),
        ({"mono__pack": ALPHA}, "mono/pack/src", True),
        ({"mono__pack": ALPHA}, "mono", False),
        ({"a": ALPHA}, "tree", False),
        ({"a": ALPHA}, "a/tree", False),
        ({"a": ALPHA, "tree": ALPHA}, "tree", True),
        ({"a": f"{ALPHA} {BETA}"}, "a", False),
        ({"a": ALPHA, "b": ALPHA}, "b", True),
        ({}, "a", False),
        ({"a": ALPHA}, "a/gone", False),
        ({"a": ALPHA}, "a/.git/none\0", False),
    ],
)
def test_only_a_folder_of_the_one_project_is_saved(site, listed, path, expected):
    site.list(**listed)
    assert site.saved(path) is expected


@only_supported
def test_a_conversation_that_moves_between_projects(site):
    """Home, alpha, beta, alpha. A mixed batch is refused as a whole."""
    assert [site.saved(path) for path in ("home", "a", "b", "a")] == [False, True, False, True]
    assert not site.saved("a", "b") and not site.saved("b", "a")
    assert site.saved("a", "a/sub")
    assert site.own.commit(site.position, (), 50, ()) == 50  # The host passes over the others.


@only_supported
def test_a_moved_folder_stays_and_a_new_one_in_its_place_does_not(site):
    (site.disk / "a").rename(site.disk / "renamed")
    (site.disk / "renamed").rename(site.disk / "plain" / "a")
    assert site.saved("plain/a/sub")
    git(site.disk / "a")
    shutil.copytree(site.disk / "plain" / "a", site.disk / "copy")
    assert not site.saved("a") and not site.saved("copy")


@only_supported
def test_a_deleted_folder_is_not_known_again(site):
    shutil.rmtree(site.disk / "a")
    assert not site.saved("a/sub") and not site.saved("a")
    git(site.disk / "a")
    assert not site.saved("a")


@only_supported
def test_no_id_comes_again_after_2000_deleted_folders(disk):
    project, seen, places = disk / "project", set(), set()
    for turn in range(2000):
        project.mkdir()
        found = _task_scope._number(project)  # All that the ID is made of.
        assert found is not None and found[0] not in seen
        assert turn % 100 or root_id(project, KEY)
        seen.add(found[0])
        # On Windows the number has a counter above the 48 bits of the place on the disk.
        places.add(project.stat().st_ino & (2**48 - 1 if WINDOWS else -1))
        project.rmdir()
    print(f"2000 folders in {len(places)} places")


@only_supported
def test_a_link_counts_as_its_target(site):
    def link(name, target):
        if WINDOWS:
            command = ["cmd", "/c", "mklink", "/J", str(site.disk / name), str(site.disk / target)]
            subprocess.run(command, check=True, capture_output=True, timeout=20)
        else:
            (site.disk / name).symlink_to(site.disk / target, target_is_directory=True)

    link("alias", "a")
    link("a/out", "b")
    link("a/loose", "plain/work")  # Not the folder above the link, which is listed.
    assert site.saved("alias/sub")
    assert not site.saved("a/out") and not site.saved("a/loose")


@only_supported
def test_another_case_is_the_same_folder_only_if_the_system_says_so(site):
    if (site.disk / "A").exists():
        assert site.saved("A/SUB")
    else:
        git(site.disk / "A")
        assert site.saved("a") and not site.saved("A")


@only_supported
def test_the_home_folder_and_all_above_it_are_no_project(site):
    git(site.disk / "home" / "work")
    for name in ("home", "."):
        (site.disk / name / ".git").mkdir()
        assert root_id(site.disk / name, KEY) is None
        assert folder_id(site.disk / name, KEY, ()) is None
    (site.disk / "home" / "loose").mkdir()
    assert folder_id(site.disk / "home" / "loose", KEY, ()) is None
    site.list(home__work=ALPHA)
    assert site.saved("home/work")


@only_supported
@pytest.mark.parametrize("path", ["", ".", "sub", "../a", "~", *(["\\", "C:", "C:sub"] * WINDOWS)])
def test_a_path_that_is_not_absolute_does_not_mean_the_current_folder(site, monkeypatch, path):
    monkeypatch.chdir(site.disk / "a")
    listed = {root_id(site.disk / "a", KEY)}
    assert folder_id(Path.cwd(), KEY, listed) in listed
    assert root_id(path, KEY) is None and folder_id(path, KEY, listed) is None


def other_disk(monkeypatch, folder):
    """Let the system report another disk for *folder* and all in it, as for a mounted one."""
    name = "stat" if WINDOWS else "fstat"
    real = getattr(os, name)

    def stat(item, *args, **kwargs):
        found = real(item, *args, **kwargs)
        path = item if WINDOWS else os.readlink(f"/proc/self/fd/{item}")
        if not Path(path).is_relative_to(folder):
            return found
        return SimpleNamespace(st_dev=77, st_ino=found.st_ino, st_mode=found.st_mode)

    monkeypatch.setattr(os, name, stat)


@only_supported
def test_the_search_does_not_leave_a_mounted_disk(site, monkeypatch):
    git(site.disk / "a" / "sub" / "deep" / "own")
    other_disk(monkeypatch, site.disk / "a" / "sub")
    assert not site.saved("a/sub") and not site.saved("a/sub/deep")
    assert site.saved("a")
    site.list(a=ALPHA, a__sub__deep__own=ALPHA)  # A project inside the mounted disk.
    assert site.saved("a/sub/deep/own")


@pytest.mark.skipif(sys.platform != "linux" or not SUPPORTED, reason="Linux only")
@pytest.mark.parametrize("line", ["mnt_id:\t7777\n", "", None])
def test_the_search_does_not_leave_a_bind_mount(site, monkeypatch, line):
    """A bind mount has the same disk number, so only the mount ID tells it.

    The mount is simulated in what the system reports, because a real one needs root.
    """
    mounted = site.disk / "a" / "sub"
    before = root_id(mounted, KEY)

    def report(name, *args, **kwargs):
        with open(name, *args, **kwargs) as file:
            text = file.read()
        assert "mnt_id:\t" in text
        if Path(os.readlink(name.replace("fdinfo", "fd"))).is_relative_to(mounted):
            if line is None:
                raise FileNotFoundError(errno.ENOENT, "no /proc", name)
            kept = (item for item in text.splitlines(True) if not item.startswith("mnt_id:"))
            text = "".join(kept) + line
        return io.StringIO(text)

    monkeypatch.setattr(_task_scope, "open", report, raising=False)
    assert not site.saved("a/sub") and not site.saved("a/sub/deep")
    assert site.saved("a")
    # The mounted folder itself keeps its ID if its mount is known.
    assert root_id(mounted, KEY) == (before if line else None)


def test_a_root_is_no_project_also_on_another_disk_than_the_home_folder(tmp_path, monkeypatch):
    numbers = iter(range(10_000))
    monkeypatch.setattr(_task_scope, "_number", lambda folder: ((0, next(numbers)), ""))
    assert root_id(tmp_path, KEY)
    assert root_id(tmp_path.anchor, KEY) is None


@only_supported
def test_the_home_folder_is_no_project_when_its_number_was_missing_once(site, monkeypatch):
    home, real, asked = (site.disk / "home").resolve(), _task_scope._number, []

    def number(folder):
        asked.append(folder)
        return None if folder == home and asked.count(home) == 1 else real(folder)

    monkeypatch.setattr(_task_scope, "_number", number)
    git(home)
    assert root_id(home, KEY) is None
    asked.clear()
    assert folder_id(home, KEY, ()) is None
    assert asked.count(home) >= 1


def test_no_home_folder_means_no_id(site, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: site.disk / "none")
    assert root_id(site.disk / "a", KEY) is None


@only_supported
def test_a_folder_that_cannot_be_checked_has_no_id(site, monkeypatch):
    """Not to see a ``.git`` entry must not lead to the folder above."""
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path).parent.name == "inner":
            raise PermissionError(errno.EACCES, "denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    assert folder_id(site.disk / "a" / "inner", KEY, {root_id(site.disk / "a", KEY)}) is None


@only_supported
def test_a_worktree_that_is_renamed_during_the_search_is_no_part_of_the_outer_project(
    site, monkeypatch
):
    """Without its ``.git`` entry it must not look like a plain folder of the project."""
    tree, real = site.disk / "a" / "tree", os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path) == tree / ".git" and tree.exists():
            tree.rename(site.disk / "elsewhere")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    assert not site.saved("a/tree")  # This also compares the database.
    assert (site.disk / "elsewhere" / ".git").exists() and not tree.exists()
    assert site.own.cursor() == 0 and saved_ids(site.own) == []
    assert site.saved("a/sub")


# File systems


@pytest.mark.skipif(not WINDOWS, reason="Windows only")
@pytest.mark.parametrize("name", ["NTFS", "ReFS", "FAT32", "exFAT", "CDFS", ""])
def test_only_ntfs_gives_an_id_on_windows(site, monkeypatch, name):
    import ctypes

    class Kernel:
        def GetVolumePathNameW(self, *_):
            return 1

        def GetVolumeInformationW(self, *args):
            args[6].value = name
            return bool(name)

    monkeypatch.setattr(ctypes, "WinDLL", lambda _: Kernel())
    assert bool(root_id(site.disk / "a", KEY)) is (name == "NTFS")


@pytest.mark.skipif(not WINDOWS, reason="Windows only")
def test_other_windows_names_of_one_folder(site):
    import ctypes

    path = str(site.disk / "a")
    short = ctypes.create_unicode_buffer(500)
    ctypes.windll.kernel32.GetShortPathNameW(path, short, 500)
    for name in (short.value, "\\\\?\\" + path):
        assert root_id(name, KEY) == root_id(path, KEY)


@pytest.mark.skipif(not WINDOWS, reason="Windows only")
def test_a_network_path_has_no_id(site, monkeypatch):
    path = site.disk / "a"
    share = Path("\\\\localhost\\" + str(path).replace(":", "$", 1))
    for name in (share, Path("\\\\?\\UNC" + str(share)[1:])):
        # Also where this computer has no such share, and with the right number.
        with monkeypatch.context() as patch:
            patch.setattr(_task_scope.os, "stat", lambda _: path.stat())
            assert _task_scope._number(name) is None
        assert root_id(name, KEY) is None


@pytest.mark.skipif(sys.platform != "linux" or not SUPPORTED, reason="Linux only")
def test_a_linux_file_system_without_a_generation_gives_no_id(site, monkeypatch):
    import fcntl

    def refuse(*_):
        raise OSError(errno.ENOTTY, "not supported")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "ioctl", refuse)  # As overlayfs and network drives do.
        assert root_id(site.disk / "a", KEY) is None
    with monkeypatch.context() as patch:
        patch.setattr(platform, "machine", lambda: "ppc64le")
        assert root_id(site.disk / "a", KEY) is None
    assert root_id("/proc/self", KEY) is None
    # A home folder on such a system does not stop the projects on another one.
    monkeypatch.setattr(Path, "home", lambda: Path("/proc"))
    assert root_id(site.disk / "a", KEY)


def test_macos_and_other_systems_give_no_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "home").mkdir()
    for name in ("darwin", "freebsd14"):
        system = SimpleNamespace(platform=name, byteorder=sys.byteorder)
        monkeypatch.setattr(_task_scope, "sys", system)
        assert root_id(git(tmp_path.parent / f"{tmp_path.name}-{name}"), KEY) is None


@only_supported
def test_a_file_has_no_id(disk):
    (disk / "file").write_text("x", encoding="utf-8")
    assert root_id(disk / "file", KEY) is None


def test_a_wrong_key_is_an_error(tmp_path):
    for key in (b"short", "k" * 32, None):
        with pytest.raises(ValueError, match="32-byte"):
            root_id(tmp_path, key)


@only_supported
def test_the_id_depends_on_the_key_and_has_no_plain_number(site):
    path = site.disk / "a"
    found = root_id(path, KEY)
    assert found == root_id(path, KEY) != root_id(path, b"o" * 32)
    assert found not in (root_id(site.disk / "b", KEY), root_id(path / "sub", KEY))
    assert len(found) == 64


# Changes of the list


@only_supported
def test_a_folder_that_leaves_the_list_stops_new_records_only(site):
    before = site.folder("a")
    assert site.saved("a")
    batch = (note("m-0", 0, 1, **NEW),)
    old, stored = site.own, saved_ids(site.own)
    assert old.commit(0, batch, 1, (before,)) == 1
    site.list(b=BETA)
    with pytest.raises(PermissionError, match="denied"):
        old.commit(1, (), 2, ())
    assert not site.saved("a")
    with pytest.raises(PermissionError, match="denied"):
        site.own.commit(0, batch, 1, (before,))
    assert saved_ids(site.own) == stored == ["m-0"]
    site.use(())
    assert not site.saved("a")
    assert site.own.commit(1, (), 5, ()) == 5


def test_each_reference_needs_its_folder(host):  # noqa: F811
    own = host.capture()
    own.enroll(0)
    before, batch = state(host.path), (note("m-1", 0, 1, observed_at=START, effective_at=START),)
    for folders in ((), (FOLDER, FOLDER), [FOLDER], FOLDER, None):
        with pytest.raises(ValueError, match="needs its folder"):
            own.commit(0, batch, 1, folders)
    with pytest.raises(PermissionError, match="denied"):
        own.commit(0, batch, 1, (FOLDER.upper(),))
    assert state(host.path) == before


def test_a_folder_of_two_projects_does_not_block_a_withdrawal(host):  # noqa: F811
    host.folders = frozenset({(ALPHA, FOLDER), (BETA, FOLDER)})
    host.service.replace(host.policy(2))
    own = host.capture(version=2)
    own.enroll(0)
    with pytest.raises(PermissionError, match="denied"):
        save(own, 0, (note("m-1", 0, 1, observed_at=START, effective_at=START),), 1)
    host.service.replace(host.policy(3, actors=(OTHER,)))
    with pytest.raises(PermissionError, match="denied"):
        own.cursor()


@pytest.mark.parametrize(
    "folders",
    [
        {(ALPHA, FOLDER)},
        frozenset({(ALPHA, "C:\\work\\secret")}),
        frozenset({(ALPHA, FOLDER.upper())}),
        frozenset({(ALPHA, None)}),
        frozenset({("secret name", FOLDER)}),
    ],
)
def test_a_list_has_only_fixed_ids(host, folders):  # noqa: F811
    host.folders = folders
    with pytest.raises(ValueError) as error:
        host.policy(2)
    assert "secret" not in str(error.value)


# Return in a new session


@pytest.fixture
def earlier(host):  # noqa: F811
    """A person with one saved reference in ``ME.session``, and a new enrolled session."""
    own = host.capture()
    own.enroll(100)
    host.now += 5
    save(own, 100, (note(),), 120)
    host.capture(actor=SECOND).enroll(200)
    return own


def test_a_person_reads_an_earlier_session_and_cannot_write_to_it(host, earlier):  # noqa: F811
    new, before = host.capture(actor=SECOND), state(host.path)
    (stored,) = new.read(session=ME.session)
    assert (stored,) == earlier.read()
    assert new.matches(stored, digest(SECRET), session=ME.session)
    assert not new.matches(stored, digest("else"), session=ME.session)
    assert not new.matches(stored, digest(SECRET))
    assert (new.read(), new.read(101, session=ME.session)) == ((), ())
    assert new.read(session=SECOND.session) == new.read()
    assert state(host.path) == before
    save(new, 200, (note("m-2", 200, 210, **NEW),), 210)
    assert (earlier.cursor(), saved_ids(earlier), saved_ids(new)) == (120, ["m-1"], ["m-2"])


def test_nobody_else_and_no_other_source_reads_an_earlier_session(host, earlier):  # noqa: F811
    client = replace(SECOND, client="client-2")
    host.service.replace(host.policy(2, actors=(ME, SECOND, OTHER, client)))
    others = {
        "person": host.capture(actor=OTHER, version=2),
        "client": host.capture(actor=client, version=2),
        "source": host.capture(replace(SOURCE, source_id="source-2"), SECOND, 2),
        "conversation": host.capture(replace(SOURCE, conversation="else"), SECOND, 2),
        "generation": host.capture(replace(SOURCE, generation=2), SECOND, 2),
    }
    for name, own in others.items():
        own.enroll(0)
        for session in (ME.session, "unknown"):
            assert own.read(session=session) == (), name
    assert host.capture(actor=SECOND, version=2).read(session=ME.session)
    with pytest.raises(ValueError, match="opaque"):
        others["person"].read(session="a path/or title")


def test_the_new_session_must_be_enrolled_and_a_member(host, earlier):  # noqa: F811
    third = replace(ME, session="third")
    host.service.replace(host.policy(2, actors=(ME, SECOND, third)))
    with pytest.raises(PermissionError, match="not enrolled"):
        host.capture(actor=third, version=2).read(session=ME.session)
    new = host.capture(actor=SECOND, version=2)
    assert new.read(session=ME.session)
    host.service.replace(host.policy(3, actors=(ME, third)))
    with pytest.raises(PermissionError, match="denied"):
        new.read(session=ME.session)


def test_an_earlier_session_that_ended_is_still_read(host):  # noqa: F811
    """Its membership does not end the references. The source and the 30 days do."""
    ends = ((ME, 2), ("source", 20))
    host.service.replace(host.policy(2, ends=ends))
    own = host.capture(version=2)
    own.enroll(100)
    save(own, 100, (note(observed_at=START, effective_at=START),), 120)
    host.now += 3 * DAY
    new = host.capture(actor=SECOND, version=2)
    new.enroll(200)
    (stored,) = new.read(session=ME.session)
    assert stored.expires_at == START + 20 * DAY
    host.service.replace(host.policy(3, ends=(("source", 10),)))
    (stored,) = host.capture(actor=SECOND, version=3).read(session=ME.session)
    assert stored.expires_at == START + 10 * DAY
    host.service.replace(host.policy(4))
    new = host.capture(actor=SECOND, version=4)
    assert new.enroll(200) == 200
    assert new.read(session=ME.session) == (stored,)
    host.now = START + 10 * DAY
    assert new.read(session=ME.session) == ()


def test_an_earlier_reference_ends_after_30_days(host, earlier):  # noqa: F811
    new = host.capture(actor=SECOND)
    host.now = START + 5 + 30 * DAY - 1
    assert new.read(session=ME.session)
    host.now += 1
    assert new.read(session=ME.session) == ()


def test_a_removed_earlier_session_gives_nothing(host, earlier):  # noqa: F811
    new = host.capture(actor=SECOND)
    assert remove(host.path, earlier.stream)
    assert new.read(session=ME.session) == ()
    with pytest.raises(PermissionError, match="not enrolled"):
        earlier.read()


def test_an_older_policy_or_another_key_reads_no_earlier_session(host, earlier):  # noqa: F811
    old = Host(host.path)
    old.now = host.now
    host.service.replace(host.policy(2))
    assert host.capture(actor=SECOND, version=2).read(session=ME.session)
    with pytest.raises(PermissionError, match="older"):
        old.capture(actor=SECOND).read(session=ME.session)
    with pytest.raises(CaptureKeyError):
        host.capture(actor=SECOND, version=2, key=b"o" * 32).read(session=ME.session)


def test_the_role_does_not_change_whose_session_it_is(host, earlier):  # noqa: F811
    reviewer = Actor(ME.principal, ME.client, SECOND.session, "reviewer")
    host.service.replace(host.policy(2, actors=(reviewer,)))
    assert host.capture(actor=reviewer, version=2).read(session=ME.session)


# Nothing new is saved


@only_supported
def test_no_path_folder_id_or_other_project_is_saved_or_reported(site):
    heard = []
    site.host.service._audit = heard.append
    outcomes = [site.saved(path) for path in ("a", "b", "a/inner", "plain/work", None, "a/sub")]
    assert outcomes == [True, False, False, False, False, True]
    assert site.host.capture(actor=ME, version=site.version).read()
    ids = {site.folder(path) for path in ("a", "b", "a/inner")}
    texts = [*ids, BETA, site.disk.name, "inner", "deep"]
    assert None not in ids and heard
    for text in texts:
        assert text.encode() not in file_bytes(site.host.path)
        assert text not in repr(heard)


def test_the_tables_are_those_of_the_references(host):  # noqa: F811
    host.capture().enroll(0)
    streams = "stream source member key_check cursor enrolled_at ends_at"
    events = (
        "stream event native_id revision kind role issuer start_at end_at fingerprint "
        "observed_at effective_at request_id parent_id expires_at"
    )
    items = "work_item checked_at version"
    expected = {f"streams.{name}" for name in streams.split()}
    expected |= {f"events.{name}" for name in events.split()}
    expected |= {f"work_items.{name}" for name in items.split()}
    tables = "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'task_capture%'"
    assert {name for (name,) in rows(host.path, tables)} == {
        "task_capture_streams",
        "task_capture_events",
        "task_capture_work_items",
    }
    columns = {
        f"{table}.{row[1]}"
        for table in ("streams", "events", "work_items")
        for row in rows(host.path, f"PRAGMA table_info(task_capture_{table})")
    }
    assert columns == expected
