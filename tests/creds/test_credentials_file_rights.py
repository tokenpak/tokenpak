# SPDX-License-Identifier: Apache-2.0
"""Only the user can read the file with the keys that `tokenpak creds add` keeps."""

from __future__ import annotations

import os
import struct
import subprocess
import sys

import pytest

from tokenpak.creds import doctor, store
from tokenpak.creds.providers import user_config

WINDOWS = sys.platform == "win32"
EVERYBODY = "S-1-1-0"
ENTRY = {"platform": "openai", "kind": "api_key", "key": "synthetic"}


@pytest.fixture
def file(tmp_path, monkeypatch):
    """The path of the file, in a folder that each user can read."""
    home = tmp_path / "home"
    home.mkdir()
    if WINDOWS:
        grant(home, "/grant", f"*{EVERYBODY}:(OI)(CI)R")
    else:
        home.chmod(0o755)
    path = home / "credentials.toml"
    for module, name in (
        (store, "CONFIG_PATH"),
        (user_config, "CONFIG_PATH"),
        (doctor, "USER_CONFIG_PATH"),
    ):
        monkeypatch.setattr(module, name, path)
    return path


def grant(path, *rights):
    subprocess.run(["icacls", str(path), *rights], check=True, capture_output=True)


def others_can_read(path):
    if not WINDOWS:
        return bool(path.stat().st_mode & 0o077)
    command = ["icacls", str(path), "/findsid", f"*{EVERYBODY}"]
    shown = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return str(path) in shown


def test_a_new_file_is_for_the_user_only(file):
    store.add("work", dict(ENTRY))
    assert not others_can_read(file)
    assert store.load() == {"work": ENTRY}
    assert doctor.check_user_config_perms() == []
    assert os.listdir(file.parent) == [file.name]


@pytest.mark.parametrize("change", ["add", "remove"])
def test_the_next_write_limits_an_older_file(file, change):
    file.write_text(store._serialise({"old": ENTRY}))
    file.chmod(0o644)
    assert others_can_read(file)
    [issue] = doctor.check_user_config_perms()
    assert ("tokenpak creds add" in issue.detail) == WINDOWS
    assert ("chmod 600" in issue.detail) != WINDOWS
    store.add("work", dict(ENTRY)) if change == "add" else store.remove("old")
    assert not others_can_read(file)
    assert doctor.check_user_config_perms() == []
    # The user can still change and delete it.
    store.add("more", dict(ENTRY))
    file.unlink()


def test_the_file_is_limited_before_the_keys_are_in_it(file, monkeypatch):
    seen = []
    real = store._limit_windows_rights

    def limit(path):
        real(path)
        seen.append((path.read_text(), others_can_read(path)))

    monkeypatch.setattr(store, "_limit_windows_rights", limit)
    store.add("work", dict(ENTRY))
    assert seen == [("", False)]


def test_a_copy_that_a_stopped_command_left_gives_no_rights(file):
    left = file.with_name(file.name + ".tmp")
    left.write_text("old")
    left.chmod(0o644)
    store.add("work", dict(ENTRY))
    assert not others_can_read(file)
    assert not left.exists()


def test_a_disk_without_access_rights_is_no_failure(file, monkeypatch):
    def refuse(path):
        raise OSError("this disk has no access rights")

    monkeypatch.setattr(store, "_limit_windows_rights", refuse)
    store.add("work", dict(ENTRY))
    assert store.load() == {"work": ENTRY}
    # The rights of its folder apply, and the doctor says it.
    assert others_can_read(file) == WINDOWS
    assert bool(doctor.check_user_config_perms()) == WINDOWS


@pytest.mark.skipif(not WINDOWS, reason="access lists of Windows")
def test_the_doctor_checks_who_can_read(file):
    """Rights of the file itself can let others read it, and those of a folder can be fine."""
    store.add("work", dict(ENTRY))
    grant(file, "/grant", f"*{EVERYBODY}:R")
    assert len(doctor.check_user_config_perms()) == 1
    grant(file, "/remove", f"*{EVERYBODY}")
    assert doctor.check_user_config_perms() == []
    grant(file, "/grant", f"*{EVERYBODY}:(WDAC)")  # Can give itself the right to read.
    assert len(doctor.check_user_config_perms()) == 1

    # A normal folder of a user, whose rights the file takes over.
    user = store._windows_user()
    numbers = [int.from_bytes(user[2:8], "big"), *struct.unpack(f"<{user[1]}I", user[8:])]
    name = "*S-1-" + "-".join(map(str, numbers))
    accounts = [f"{who}:(OI)(CI)F" for who in (name, "*S-1-5-18", "*S-1-5-32-544")]
    grant(file.parent, "/inheritance:r", "/grant:r", *accounts)
    grant(file.parent, "/remove", f"*{EVERYBODY}")
    file.unlink()
    file.write_text(store._serialise({"old": ENTRY}))
    assert doctor.check_user_config_perms() == []


def _descriptor(*entries, owner, limited=True):
    """A security descriptor with (kind, flags, mask, account) for each entry of its list."""
    listed = b"".join(
        struct.pack("<BBHI", kind, flags, 8 + len(account), mask) + account
        for kind, flags, mask, account in entries
    )
    rights = struct.pack("<BBHHH", 2, 0, 8 + len(listed), len(entries), 0) + listed
    start = 20 + len(owner)
    head = struct.pack("<BBH4I", 1, 0, 0x8004, 20, 0, 0, start if limited else 0)
    return head + owner + rights


def test_who_can_read_by_an_access_list():
    guests = bytes([1, 2, 0, 0, 0, 0, 0, 5]) + struct.pack("<2I", 32, 546)
    owner, other, everything = store._ADMINISTRATORS, store._SYSTEM, 0x1F01FF
    cases = [
        ((), {owner}),
        ([(0, 0, everything, other)], {owner, other}),
        ([(0, 0x10, 0x1, guests)], {owner, guests}),
        ([(0, 0, 0x80000000, guests), (0, 0, everything, other)], {owner, guests, other}),
        ([(0, 0, 0x40000, guests)], {owner, guests}),
        ([(0, 0, 0x100080, guests)], {owner}),  # Only its attributes.
        ([(0, 0x8, everything, guests)], {owner}),  # Only for new files in a folder.
        ([(1, 0, everything, guests)], {owner}),  # Refused.
        ([(9, 0, everything, guests)], {owner, store._ANYBODY}),  # With a condition.
        ([(0, 0, everything, store._OWNER_RIGHTS)], {owner}),
    ]
    for entries, readers in cases:
        assert store._readers(_descriptor(*entries, owner=owner)) == readers, entries
    assert store._readers(_descriptor(owner=guests)) == {guests}
    assert store._readers(_descriptor(owner=owner, limited=False)) == {store._ANYBODY}
