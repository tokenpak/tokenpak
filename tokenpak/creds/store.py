# SPDX-License-Identifier: Apache-2.0
"""Read/write helpers for ``~/.tokenpak/credentials.toml``.

Writing TOML is narrow enough here that we hand-serialise rather than
pull in a new dep (``tomli_w`` isn't in pyproject). If the schema ever
gains nested structures, switch to ``tomli_w`` and declare it.

Concurrency: writes go through a temp-file-then-rename dance so a
concurrent reader never sees a half-written file. We don't lock —
writes from multiple `tokenpak creds add` processes would still be
racy, but the write surface isn't expected to run concurrently.
"""

from __future__ import annotations

import contextlib
import os
import re
import struct
import sys
from functools import partial
from pathlib import Path
from typing import cast

from tokenpak import _paths

try:
    import tomllib  # py311+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]  # tomli backport stands in for the stdlib tomllib name on Python < 3.11


CONFIG_PATH = _paths.write_home() / "credentials.toml"
CredentialEntry = dict[str, object]
CredentialStore = dict[str, CredentialEntry]

# Ids are slugs we embed in TOML table headers + use as CLI args, so
# restrict to a safe character set. Matches what the CLI's add step
# validates before calling us.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def load() -> CredentialStore:
    """Return the parsed creds table (``{id: {fields...}}``) or ``{}``."""
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = tomllib.loads(CONFIG_PATH.read_text())
    except Exception:
        return {}
    creds = data.get("creds") or {}
    return cast(CredentialStore, creds) if isinstance(creds, dict) else {}


def save(creds: CredentialStore) -> Path:
    """Write ``creds`` atomically to the config file, which only the user can read."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)

    body = _serialise(creds)
    tmp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    tmp.unlink(missing_ok=True)  # What a stopped command left can have other rights.
    with open(tmp, "x", opener=partial(os.open, mode=0o600)) as stream:
        # Before the keys are in it. On a disk without access rights the file has those of
        # its folder, and `tokenpak creds doctor` reports it.
        with contextlib.suppress(OSError):
            _limit_windows_rights(tmp)
        stream.write(body)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)
    # os.replace preserves perms of the src, but belt-and-braces:
    os.chmod(CONFIG_PATH, 0o600)
    return CONFIG_PATH


#: The accounts of the system and of the administrators on Windows (S-1-5-18, S-1-5-32-544).
_SYSTEM = bytes([1, 1, 0, 0, 0, 0, 0, 5]) + struct.pack("<I", 18)
_ADMINISTRATORS = bytes([1, 2, 0, 0, 0, 0, 0, 5]) + struct.pack("<2I", 32, 544)
#: OWNER RIGHTS (S-1-3-4) stands for the owner of the file.
_OWNER_RIGHTS = bytes([1, 1, 0, 0, 0, 0, 0, 3]) + struct.pack("<I", 4)
_ANYBODY = b""
#: To read a file, or to change its access rights or its owner and then read it: all rights,
#: generic read, WRITE_OWNER, WRITE_DAC and FILE_READ_DATA.
_CAN_READ = 0x10000000 | 0x80000000 | 0x00080000 | 0x00040000 | 0x1


def _account(data: bytes, start: int = 0) -> bytes:
    """The binary form of the account (SID) that begins at *start*."""
    return data[start : start + 8 + 4 * data[start + 1]]


def _windows_user() -> bytes:
    """The account of this process on Windows."""
    if sys.platform != "win32":
        raise OSError("not on Windows")
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(wintypes.HANDLE(-1), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # TOKEN_USER starts with the pointer to the account, which is in the same buffer.
        user = (ctypes.c_void_p * 64)()
        size = wintypes.DWORD()
        if not security.GetTokenInformation(
            token, 1, user, ctypes.sizeof(user), ctypes.byref(size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return _account(ctypes.string_at(user[0], 68))
    finally:
        kernel.CloseHandle(token)


def _limit_windows_rights(path: Path) -> None:
    """Give a file on Windows its own rights: the user, the system and administrators.

    The replacement of the config file keeps them. Other systems use the file mode.
    """
    if sys.platform != "win32":
        return
    import ctypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    # An access list: revision 2 and its entries, each with all rights for one account.
    entries = b"".join(
        struct.pack("<BBHI", 0, 0, 8 + len(account), 0x1F01FF) + account
        for account in (_windows_user(), _SYSTEM, _ADMINISTRATORS)
    )
    rights = struct.pack("<BBHHH", 2, 0, 8 + len(entries), 3, 0) + entries
    # A descriptor with this list only. 0x9004: self-relative, protected from the folder.
    descriptor = struct.pack("<BBH4I", 1, 0, 0x9004, 0, 0, 0, 20) + rights
    if not security.SetFileSecurityW(str(path), 0x4, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _readers(descriptor: bytes) -> set[bytes]:
    """The accounts that can read a file with this security descriptor of Windows.

    The owner always counts, because it can change the access rights.
    """
    owner, _, _, rights = struct.unpack_from("<4I", descriptor, 4)
    readers = {_account(descriptor, owner) if owner else _ANYBODY}
    if not rights:  # No list: no limit.
        return {_ANYBODY}
    [count] = struct.unpack_from("<H", descriptor, rights + 4)
    entry = rights + 8
    for _ in range(count):
        kind, flags, size, mask = struct.unpack_from("<BBHI", descriptor, entry)
        # Not an entry that refuses a right (1), or that is only for new files in a folder (8).
        if kind != 1 and not flags & 0x8 and mask & _CAN_READ:
            readers.add(_account(descriptor, entry + 8) if kind == 0 else _ANYBODY)
        entry += size
    return readers - {_OWNER_RIGHTS}


def _is_private_on_windows(path: Path) -> bool:
    """Whether only the user, the system and administrators can read a file on Windows."""
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    parts = 0x1 | 0x4  # The owner and the access list.
    size = wintypes.DWORD()
    security.GetFileSecurityW(str(path), parts, None, 0, ctypes.byref(size))
    found = ctypes.create_string_buffer(size.value)
    if not size.value or not security.GetFileSecurityW(
        str(path), parts, found, size, ctypes.byref(size)
    ):
        return False
    try:
        return _readers(found.raw) <= {_windows_user(), _SYSTEM, _ADMINISTRATORS}
    except (OSError, IndexError, struct.error):
        return False


def add(cred_id: str, entry: CredentialEntry) -> None:
    """Insert or replace one credential entry. Caller validates shape."""
    creds = load()
    creds[cred_id] = entry
    save(creds)


def remove(cred_id: str) -> bool:
    """Return True if ``cred_id`` was present and is now gone."""
    creds = load()
    if cred_id not in creds:
        return False
    del creds[cred_id]
    if creds:
        save(creds)
    else:
        # Leave an empty but valid file rather than deleting — keeps
        # the 0600 perms + user's file-creation decisions intact.
        save({})
    return True


def validate_id(cred_id: str) -> None:
    """Raise ValueError if ``cred_id`` isn't a safe slug."""
    if not _ID_RE.match(cred_id):
        raise ValueError(f"invalid id {cred_id!r} — must match [a-z0-9][a-z0-9._-]*")


# ── serialisation ──────────────────────────────────────────────────


def _serialise(creds: CredentialStore) -> str:
    """Hand-write TOML for our narrow schema.

    Each entry is a subtable ``[creds.<id>]`` with primitive values.
    Keys are emitted in a stable display order so diffs stay readable.
    """
    lines: list[str] = [
        "# tokenpak credentials — managed by `tokenpak creds add/remove`",
        "# only you should be able to read it (0600); `tokenpak creds doctor` checks this",
        "",
    ]
    display_order = (
        "platform",
        "kind",
        "key",
        "token",
        "scope_hosts",
        "account_hint",
        "expires_at",
    )

    for cred_id in sorted(creds):
        body = creds[cred_id] or {}
        lines.append(f"[creds.{_quote_key(cred_id)}]")

        emitted_keys: set[str] = set()
        for key in display_order:
            if key in body:
                lines.append(_toml_assign(key, body[key]))
                emitted_keys.add(key)
        for key in sorted(body):
            if key in emitted_keys:
                continue
            lines.append(_toml_assign(key, body[key]))

        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _quote_key(k: str) -> str:
    """Quote a TOML key only when non-bare chars are present."""
    if re.match(r"^[A-Za-z0-9_-]+$", k):
        return k
    return f'"{k}"'


def _toml_assign(key: str, value: object) -> str:
    return f"{_quote_key(key)} = {_toml_value(value)}"


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_toml_value(v) for v in value)
        return f"[{inner}]"
    # Fallback: stringify anything else.
    return _toml_string(str(value))


def _toml_string(s: str) -> str:
    """Emit a basic TOML string, escaping the characters that matter."""
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'
