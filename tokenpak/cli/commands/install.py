"""tokenpak.cli.commands.install — install/configure tokenpak for Claude Code."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, cast

from tokenpak.core import _parts

_DEFAULT_CLAUDE_PROXY_URL = "http://127.0.0.1:8766"
PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", _DEFAULT_CLAUDE_PROXY_URL)

# Records the ANTHROPIC_BASE_URL value TokenPak wrote, so uninstall can tell it
# apart from a gateway the user points Claude Code at afterwards.
_INSTALLED_BASE_URL_KEY = "TOKENPAK_INSTALLED_BASE_URL"
_INSTALLED_OPENAI_BASE_URL_KEY = "TOKENPAK_INSTALLED_OPENAI_BASE_URL"
_INSTALLED_OPENAI_ROUTE_KEY = "TOKENPAK_INSTALLED_OPENAI_ROUTE"
_INSTALLED_MODE_KEY = "TOKENPAK_INSTALLED_CLAUDE_MODE"
_UNSET: Any = object()

MODE_PROFILE_MAP: Dict[str, str] = {
    "cli": "balanced",
    "bare": "aggressive",
    "tui": "balanced",
    "tmux": "agentic",
    "ide": "safe",
    "cron": "aggressive",
}


def _settings_path() -> Path:
    """Return path to Claude Code settings.json."""
    return Path.home() / ".claude" / "settings.json"


def _check_claude_gateway(settings: Dict[str, Any], proxy_url: str) -> None:
    """Require a deliberate routing choice before replacing a Claude gateway."""
    from ._loopback_url import same_endpoint
    from .setup import _is_http_url
    from .uninstall import _owns_base_url

    def usable(url: str) -> bool:
        return _is_http_url(url) and not any(char in url for char in "@?#")

    if not usable(proxy_url):
        raise ValueError("Choose an HTTP(S) proxy URL without credentials, query or fragment.")
    env = settings.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("Cannot apply routing. Claude Code's env setting must be an object.")
    current = env.get("ANTHROPIC_BASE_URL")
    inherited = os.environ.get("ANTHROPIC_BASE_URL")
    # An address selected in the shell can have its own credentials. A settings
    # marker applies only to the value in that file, never to another address.
    # Legacy removal recognizes the default port for compatibility. That
    # heuristic cannot establish authority to replace a pre-existing gateway.
    recorded = env.get(_INSTALLED_BASE_URL_KEY)
    if current not in (None, "") and (
        not usable(current)
        or not _owns_base_url(env)
        or (not isinstance(recorded, str) and not same_endpoint(current, proxy_url))
    ):
        source = "Claude Code settings"
    elif inherited and (not usable(inherited) or not same_endpoint(inherited, proxy_url)):
        source = "the current environment"
    else:
        return
    raise ValueError(
        f"ANTHROPIC_BASE_URL in {source} selects an existing gateway. "
        "Keep that gateway or switch to TokenPak? Nothing was changed. "
        "To switch, first review the gateway and its credentials, then remove "
        "the existing address yourself and rerun this command."
    )


def _owns_openai_base_url(env: Any) -> bool:
    """Whether TokenPak affirmatively owns ``OPENAI_BASE_URL`` via its receipt."""
    from .setup import _is_http_url

    if not isinstance(env, dict):
        return False
    current = env.get("OPENAI_BASE_URL")
    recorded = env.get(_INSTALLED_OPENAI_BASE_URL_KEY)
    return (
        isinstance(current, str)
        and isinstance(recorded, str)
        and _is_http_url(recorded)
        and not any(char in recorded for char in "@?#")
        and current == recorded
    )


def _check_openai_gateway(settings: Dict[str, Any], openai_proxy_url: str) -> None:
    """Require affirmative ownership before replacing an existing OpenAI gateway.

    An identical endpoint without a receipt is treated as a no-op by callers
    without acquiring ownership; any differing unreceipted endpoint is refused
    even if it uses a loopback default port.
    """
    from ._loopback_url import same_endpoint
    from .setup import _is_http_url

    def usable(url: str) -> bool:
        return _is_http_url(url) and not any(char in url for char in "@?#")

    if not usable(openai_proxy_url):
        raise ValueError("Choose an HTTP(S) proxy URL without credentials, query or fragment.")
    env = settings.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("Cannot apply routing. Claude Code's env setting must be an object.")
    current = env.get("OPENAI_BASE_URL")
    inherited = os.environ.get("OPENAI_BASE_URL")
    if current not in (None, ""):
        if not usable(current):
            source = "Claude Code settings"
        elif _owns_openai_base_url(env) or same_endpoint(current, openai_proxy_url):
            source = ""
        else:
            source = "Claude Code settings"
    else:
        source = ""
    if (
        not source
        and inherited
        and (not usable(inherited) or not same_endpoint(inherited, openai_proxy_url))
    ):
        source = "the current environment"
    if not source:
        return
    raise ValueError(
        f"OPENAI_BASE_URL in {source} selects an existing gateway. "
        "Keep that gateway or switch to TokenPak? Nothing was changed. "
        "To switch, first review the gateway and its credentials, then remove "
        "the existing address yourself and rerun this command."
    )


def _systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "tokenpak-proxy.service"


class ClaudeSettingsError(ValueError):
    """An existing Claude Code ``settings.json`` could not be read as a JSON object.

    ``str()`` names the file and the underlying parse error, so it can be shown
    to the user as-is.
    """

    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path} could not be parsed: {reason}")


def _read_settings() -> Dict[str, Any]:
    """Best-effort read for callers that only *inspect* settings.

    Returns ``{}`` both when the file is missing and when it cannot be parsed,
    so it must not be the start of a write: use ``_load_settings_for_update``.
    """
    p = _settings_path()
    if not p.exists():
        return {}
    try:
        return cast(Dict[str, Any], json.loads(p.read_text()))
    except Exception:
        return {}


class _SettingsChangedError(ValueError):
    """Live ``settings.json`` changed between snapshot load and atomic commit."""


def _load_settings_snapshot(
    path: Optional[Path] = None,
) -> tuple[Dict[str, Any], Optional[bytes]]:
    """Read ``settings.json`` and retain its exact raw bytes for CAS commit."""
    p = path if path is not None else _settings_path()
    if not p.exists():
        return {}, None
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise ClaudeSettingsError(p, str(exc)) from exc
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ClaudeSettingsError(p, str(exc)) from exc
    if not isinstance(data, dict):
        raise ClaudeSettingsError(
            p, f"expected a JSON object at the top level, found {type(data).__name__}"
        )
    return cast(Dict[str, Any], data), raw


def _load_settings_for_update(path: Optional[Path] = None) -> Dict[str, Any]:
    """Read ``settings.json`` as the starting point of a read-modify-write.

    A missing file is ``{}`` (the caller creates it). A file that exists but
    cannot be parsed raises ``ClaudeSettingsError`` instead: treating it as
    ``{}`` made every writer replace the user's file — hand-edited settings
    with one stray comma included — with a fresh one holding only our keys.
    """
    return _load_settings_snapshot(path)[0]


def _geteuid() -> Optional[int]:
    """Return effective UID on POSIX, or None on platforms without geteuid."""
    fn = getattr(os, "geteuid", None)
    return int(fn()) if fn is not None else None


def _claude_lock_dir() -> Path:
    """Return a validated per-user lock directory outside shared temp and ~/.claude."""
    home = Path.home()
    lock_dir = home / ".cache" / "tokenpak" / "locks"
    uid = _geteuid()
    cur = home
    for part in (".cache", "tokenpak", "locks"):
        cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError:
            cur.mkdir(mode=0o700 if part == "locks" else 0o755, exist_ok=True)
            info = cur.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or (getattr(info, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not stat.S_ISDIR(info.st_mode)
        ):
            raise _SettingsChangedError(f"Unsafe lock directory: {cur}")
        mode = stat.S_IMODE(info.st_mode)
        if uid is not None:
            if part == "locks":
                if info.st_uid != uid:
                    raise _SettingsChangedError(f"Lock directory not owned by current user: {cur}")
                if mode & 0o077:
                    raise _SettingsChangedError(f"Unsafe lock directory permissions: {cur}")
            else:
                if info.st_uid not in (uid, 0):
                    raise _SettingsChangedError(f"Unsafe lock directory owner: {cur}")
                # Reject world-writable parents lacking sticky bit; permit
                # group-writable 0o775 ~/.cache under user-private-group umask 002.
                if (mode & 0o002) and not (mode & stat.S_ISVTX):
                    raise _SettingsChangedError(f"Unsafe lock directory permissions: {cur}")
    return lock_dir


@contextmanager
def _claude_settings_lock(path: Optional[Path] = None) -> Iterator[None]:
    """Coordinate concurrent TokenPak writers to Claude Code ``settings.json``.

    Uses a per-user lock directory (independent of TMPDIR/TEMP/TOKENPAK_HOME)
    and keys the lock by ``os.path.normcase(os.path.realpath(str(p)))`` so all
    path spellings, symlinks, and case variants serialize on one canonical lock.
    """
    p = path if path is not None else _settings_path()
    canonical = os.path.normcase(os.path.realpath(str(p)))
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    try:
        lock_dir = _claude_lock_dir()
    except OSError as exc:
        raise _SettingsChangedError(
            f"Could not prepare lock directory for {p.name}: {exc}"
        ) from exc
    lock_path = lock_dir / f"claude-settings-{key}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise _SettingsChangedError(f"Could not acquire lock for {p.name}: {exc}") from exc
    try:
        info = os.fstat(fd)
        uid = _geteuid()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (uid is not None and info.st_uid != uid)
        ):
            raise _SettingsChangedError(f"Unsafe lock file identity for {p.name}")
        try:
            on_disk = lock_path.lstat()
        except OSError as exc:
            raise _SettingsChangedError(f"Lock file disappeared for {p.name}: {exc}") from exc
        if (
            stat.S_ISLNK(on_disk.st_mode)
            or (getattr(on_disk, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not os.path.samestat(info, on_disk)
        ):
            raise _SettingsChangedError(f"Lock file identity changed for {p.name}")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise _SettingsChangedError(
                "Claude Code settings.json is being modified by another TokenPak process; "
                "no changes were written."
            ) from exc
        _parts.clear(p)
        yield
    finally:
        if os.name == "nt":
            try:
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def _atomic_replacement(
    path: Path, *, before_replace: Optional[Callable[[], None]] = None
) -> Iterator[Path]:
    """Stage a replacement beside its destination and clean up on failure."""
    fd, name = tempfile.mkstemp(".tmp", _parts.prefix(path), path.parent)
    tmp = Path(name)
    try:
        os.close(fd)
        yield tmp
        if before_replace is not None:
            before_replace()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    _parts.clear(path)  # At the end, because it can wait and not each caller has a lock.


def _atomic_write_settings(
    data: Dict[str, Any],
    path: Optional[Path] = None,
    *,
    expected_bytes: Any = _UNSET,
    trailing_newline: bool = False,
    before_replace: Optional[Callable[[], None]] = None,
) -> None:
    p = path if path is not None else _settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    def _revalidate() -> None:
        if expected_bytes is not _UNSET:
            live = p.read_bytes() if p.exists() else None
            if live != expected_bytes:
                raise _SettingsChangedError(
                    "Claude Code settings.json changed during update; no changes were written."
                )
        if before_replace is not None:
            before_replace()
            # Recheck expected_bytes AFTER before_replace() completes so
            # concurrent user edits arriving during receipt re-reads are never clobbered.
            if expected_bytes is not _UNSET:
                live = p.read_bytes() if p.exists() else None
                if live != expected_bytes:
                    raise _SettingsChangedError(
                        "Claude Code settings.json changed during update; no changes were written."
                    )

    with _atomic_replacement(p, before_replace=_revalidate) as tmp:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            if trailing_newline:
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())


def _backup_settings(
    path: Optional[Path] = None,
    *,
    record_missing: bool = False,
    expected_bytes: Any = _UNSET,
) -> Optional[Path]:
    p = path if path is not None else _settings_path()
    if expected_bytes is not _UNSET:
        live = p.read_bytes() if p.exists() else None
        if live != expected_bytes:
            raise _SettingsChangedError(
                "Claude Code settings.json changed before backup; no changes were written."
            )
        exists = expected_bytes is not None
    else:
        exists = p.exists()
    if not exists and not record_missing:
        return None
    latest = _latest_settings_backup(p)
    if not exists and latest is None:
        return None
    timestamp = time.time_ns()
    # Restore orders snapshots by their numeric suffix, even if the clock moves back.
    if latest is not None and latest.suffix != ".bak":
        timestamp = max(timestamp, int(latest.suffix[1:]) + 1)
    while True:
        bak = p.with_name(f"{p.name}.bak.{timestamp}")
        try:
            fd = os.open(bak, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            timestamp += 1
        else:
            break
    try:
        with os.fdopen(fd, "wb") as backup:
            if exists:
                if expected_bytes is not _UNSET:
                    backup.write(expected_bytes)
                else:
                    with p.open("rb") as source:
                        shutil.copyfileobj(source, backup)
            else:
                backup.write(b"{}")
            backup.flush()
            os.fsync(backup.fileno())
    except BaseException:
        bak.unlink(missing_ok=True)
        raise
    return bak


def _latest_settings_backup(path: Optional[Path] = None) -> Optional[Path]:
    p = path if path is not None else _settings_path()
    legacy = p.with_suffix(".json.bak")
    backups = (
        candidate
        for candidate in p.parent.glob(f"{legacy.name}.*")
        if candidate.suffix[1:].isascii() and candidate.suffix[1:].isdigit() and candidate.is_file()
    )
    return max(
        backups,
        key=lambda candidate: int(candidate.suffix[1:]),
        default=legacy if legacy.is_file() else None,
    )


class _ModeRecoveryError(ValueError):
    """The pinned permission backup needs repair before a retry."""


def _valid_mode_stamp(stamp: str) -> bool:
    return stamp == "0" or (
        stamp.isascii() and stamp.isdigit() and not stamp.startswith("0") and len(stamp) <= 20
    )


def _valid_backup_digest(digest: str) -> bool:
    return digest == "0" or (len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest))


def _backup_digest(backup: Optional[Path]) -> str:
    if backup is None:
        return "0"
    return hashlib.sha256(backup.read_bytes()).hexdigest()


def _legacy_unverified_mode_record(settings: Dict[str, Any]) -> tuple[str, str, str] | None:
    """Detect digest-less legacy 2- or 3-field mode records for manual reconciliation only."""
    from .permissions import CLAUDE_MODE_TO_TIER

    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    if not isinstance(raw, str):
        return None
    parts = raw.split(":")
    if len(parts) == 2:
        mode, first = parts
        latest = first
    elif len(parts) == 3:
        mode, first, latest = parts
    else:
        return None
    if mode in CLAUDE_MODE_TO_TIER and _valid_mode_stamp(first) and _valid_mode_stamp(latest):
        first_int, latest_int = int(first), int(latest)
        if first_int > 0 and (latest_int == 0 or first_int > latest_int):
            return None
        return mode, first, latest
    return None


def _mode_evidence(
    settings: Dict[str, Any],
) -> tuple[str, str, str, str, str] | None:
    """Return verified ``(mode, first_stamp, latest_stamp, first_sha256, latest_sha256)``.

    Requires installation-time SHA-256 digests (5-field format) and valid stamp
    chronology (``first == 0`` or ``0 < first <= latest``). Digest-less legacy
    2- or 3-field records are NOT accepted for automatic permission restoration
    and are preserved for manual reconciliation instead.
    """
    from .permissions import CLAUDE_MODE_TO_TIER

    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    if not isinstance(raw, str):
        return None
    parts = raw.split(":")
    if len(parts) != 5:
        return None
    mode, first, latest, first_hash, latest_hash = parts
    if not (mode in CLAUDE_MODE_TO_TIER and _valid_mode_stamp(first) and _valid_mode_stamp(latest)):
        return None
    if not _valid_backup_digest(first_hash) or not _valid_backup_digest(latest_hash):
        return None
    if (first == "0") != (first_hash == "0") or (latest == "0") != (latest_hash == "0"):
        return None
    first_int, latest_int = int(first), int(latest)
    if first_int > 0 and (latest_int == 0 or first_int > latest_int):
        return None
    if first == latest and first_hash != latest_hash:
        return None
    return mode, first, latest, first_hash, latest_hash


def _mode_record(settings: Dict[str, Any]) -> tuple[str, str, str] | None:
    """Return installed mode, first backup for uninstall and current backup for revert."""
    ev = _mode_evidence(settings)
    return (ev[0], ev[1], ev[2]) if ev is not None else None


def _parse_route_marker(raw: Any) -> tuple[str, dict[str, str]] | None:
    """Parse ``route:<stamp>`` or digest-preserving ``route:<latest>:<h>[:<first>:<h1>]``."""
    if not isinstance(raw, str) or not raw.startswith("route:"):
        return None
    parts = raw.split(":")
    if len(parts) == 2:
        stamp = parts[1]
        return (stamp, {}) if _valid_mode_stamp(stamp) else None
    if len(parts) == 3:
        latest, latest_hash = parts[1], parts[2]
        if (
            _valid_mode_stamp(latest)
            and _valid_backup_digest(latest_hash)
            and (latest == "0") == (latest_hash == "0")
        ):
            return latest, ({} if latest == "0" else {latest: latest_hash})
        return None
    if len(parts) == 5:
        latest, latest_hash, first, first_hash = parts[1], parts[2], parts[3], parts[4]
        if (
            _valid_mode_stamp(latest)
            and _valid_mode_stamp(first)
            and _valid_backup_digest(latest_hash)
            and _valid_backup_digest(first_hash)
            and (latest == "0") == (latest_hash == "0")
            and (first == "0") == (first_hash == "0")
        ):
            first_int, latest_int = int(first), int(latest)
            if first_int > 0 and (latest_int == 0 or first_int > latest_int):
                return None
            digests: dict[str, str] = {}
            if latest != "0":
                digests[latest] = latest_hash
            if first != "0":
                if first in digests and digests[first] != first_hash:
                    return None
                digests[first] = first_hash
            return latest, digests
        return None
    return None


def _parse_route_marker_stamps(raw: Any) -> frozenset[str]:
    """Return all backup stamp(s) referenced by a valid ``route:...`` marker, including ``'0'``."""
    if _parse_route_marker(raw) is None:
        return frozenset()
    parts = raw.split(":")
    if len(parts) == 5:
        return frozenset({parts[1], parts[3]})
    return frozenset({parts[1]})


def _route_evidence(settings: Dict[str, Any]) -> tuple[str, dict[str, str]] | None:
    """Parse Claude ``route:...`` provenance receipt."""
    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    return _parse_route_marker(raw)


def _route_stamps(settings: Dict[str, Any]) -> frozenset[str]:
    """Return all backup stamps (including explicit ``'0'`` origin) from Claude ``route:...``."""
    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    return _parse_route_marker_stamps(raw)


def _route_stamp(settings: Dict[str, Any]) -> str | None:
    """A route-only receipt never grants ownership of a permission."""
    ev = _route_evidence(settings)
    return ev[0] if ev is not None else None


def _openai_route_evidence(settings: Dict[str, Any]) -> tuple[str, dict[str, str]] | None:
    """Parse ``TOKENPAK_INSTALLED_OPENAI_ROUTE`` stamp and any inline backup digests."""
    env = settings.get("env")
    raw = env.get(_INSTALLED_OPENAI_ROUTE_KEY) if isinstance(env, dict) else None
    return _parse_route_marker(raw)


def _openai_route_stamps(settings: Dict[str, Any]) -> frozenset[str]:
    """Return all backup stamps (including explicit ``'0'`` origin) from OpenAI ``route:...``."""
    env = settings.get("env")
    raw = env.get(_INSTALLED_OPENAI_ROUTE_KEY) if isinstance(env, dict) else None
    return _parse_route_marker_stamps(raw)


def _openai_route_stamp(settings: Dict[str, Any]) -> str | None:
    """Return pinned backup stamp from ``TOKENPAK_INSTALLED_OPENAI_ROUTE``."""
    ev = _openai_route_evidence(settings)
    return ev[0] if ev is not None else None


def _format_route_marker_with_digest(
    backup: Optional[Path], *, backup_digest: Optional[str] = None
) -> str:
    """Build a digest-bearing ``route:<stamp>:<sha256>`` (or ``route:0``) receipt."""
    if backup is None:
        return "route:0"
    stamp = backup.suffix[1:]
    if not _valid_mode_stamp(stamp) or stamp == "0":
        raise _ModeRecoveryError("Cannot record a route change without a valid settings backup.")
    digest = backup_digest if backup_digest is not None else _backup_digest(backup)
    return f"route:{stamp}:{digest}"


def _openai_recorded_digests(settings: Dict[str, Any]) -> dict[str, str]:
    """Return all nonzero backup SHA-256 digests recorded on OpenAI provenance."""
    ev = _openai_route_evidence(settings)
    return dict(ev[1]) if ev is not None else {}


def _verified_backup_digest(backup: Optional[Path], expected_bytes: Optional[bytes]) -> str:
    """Compute backup digest from *expected_bytes* and verify *backup* matches on disk."""
    if backup is None:
        if expected_bytes is not None:
            raise _SettingsChangedError(
                "Expected a settings backup before commit, but none was created; "
                "no changes were written."
            )
        return "0"
    canonical_bytes = b"{}" if expected_bytes is None else expected_bytes
    try:
        if backup.is_symlink() or not backup.is_file():
            raise _SettingsChangedError(
                f"Settings backup {backup.name} disappeared or changed before commit; "
                "no changes were written."
            )
        actual_bytes = backup.read_bytes()
    except _SettingsChangedError:
        raise
    except OSError as exc:
        raise _SettingsChangedError(
            f"Could not verify settings backup {backup.name} before commit: {exc}"
        ) from exc
    if actual_bytes != canonical_bytes:
        raise _SettingsChangedError(
            f"Settings backup {backup.name} changed after creation; no changes were written."
        )
    return hashlib.sha256(canonical_bytes).hexdigest()


def _malformed_provenance_marker(settings: Dict[str, Any]) -> str | None:
    """Return key name if a present provenance receipt is malformed or contradictory."""
    env = settings.get("env")
    if not isinstance(env, dict):
        return None
    if _INSTALLED_MODE_KEY in env:
        if (
            _mode_evidence(settings) is None
            and _route_evidence(settings) is None
            and _legacy_unverified_mode_record(settings) is None
        ):
            return _INSTALLED_MODE_KEY
    if _INSTALLED_OPENAI_ROUTE_KEY in env:
        if _openai_route_evidence(settings) is None:
            return _INSTALLED_OPENAI_ROUTE_KEY
    # Reject cross-receipt digest contradictions where Claude and OpenAI
    # provenance markers reference the same backup stamp with different digests.
    if _INSTALLED_MODE_KEY in env and _INSTALLED_OPENAI_ROUTE_KEY in env:
        claude_digests = _all_recorded_digests(settings)
        openai_digests = _openai_recorded_digests(settings)
        for stamp, c_hash in claude_digests.items():
            o_hash = openai_digests.get(stamp)
            if o_hash is not None and o_hash != c_hash:
                return _INSTALLED_OPENAI_ROUTE_KEY
    return None


def _format_retired_route_marker(ev: tuple[str, str, str, str, str]) -> str:
    """Retire a verified 5-field mode record to a route marker without losing digests."""
    _mode, first, latest, first_hash, latest_hash = ev
    if first == latest:
        if first_hash != latest_hash:
            raise _ModeRecoveryError(
                f"Conflicting backup digests recorded for stamp {latest}; refusing automatic recovery."
            )
        return "route:0" if latest == "0" else f"route:{latest}:{latest_hash}"
    return f"route:{latest}:{latest_hash}:{first}:{first_hash}"


def _all_recorded_digests(settings: Dict[str, Any]) -> dict[str, str]:
    """Return all nonzero backup SHA-256 digests recorded directly on *settings*."""
    ev = _mode_evidence(settings)
    if ev is not None:
        _mode, first, latest, first_hash, latest_hash = ev
        if first == latest and first_hash != latest_hash:
            raise _ModeRecoveryError(
                f"Conflicting backup digests recorded for stamp {latest}; refusing automatic recovery."
            )
        digests: dict[str, str] = {}
        if latest != "0":
            digests[latest] = latest_hash
        if first != "0":
            digests[first] = first_hash
        return digests
    route_ev = _route_evidence(settings)
    if route_ev is not None:
        return dict(route_ev[1])
    return {}


def _routing_backup_stamp(settings: Dict[str, Any]) -> str | None:
    """Return pinned routing backup provenance from verified, route-only, or legacy records.

    Separates routing backup selection from verified 5-field permission ownership:
    a legacy digest-less record pins its original routing backup without granting
    permission restoration authority.
    """
    record = _mode_record(settings)
    if record is not None:
        return record[2]
    route = _route_stamp(settings)
    if route is not None:
        return route
    legacy = _legacy_unverified_mode_record(settings)
    if legacy is not None:
        return legacy[2]
    return None


def _record_integrated_mode(
    settings: Dict[str, Any],
    mode: str,
    stamp: str,
    *,
    backup_digest: Optional[str] = None,
    settings_path: Optional[Path] = None,
) -> None:
    """Save the ownership marker and backup content digests in the same atomic write."""
    ev = _mode_evidence(settings)
    target = settings_path if settings_path is not None else _settings_path()
    latest_hash = "0" if stamp == "0" else backup_digest
    if latest_hash is None:
        latest_hash = _backup_digest(target.with_name(f"{target.name}.bak.{stamp}"))
    first = stamp
    first_hash = latest_hash
    if ev and settings["permissions"].get("defaultMode") == ev[0]:
        first = ev[1]
        first_hash = ev[3]
    settings["env"][_INSTALLED_MODE_KEY] = f"{mode}:{first}:{stamp}:{first_hash}:{latest_hash}"


def _retire_stale_mode(settings: Dict[str, Any]) -> None:
    """An observed user edit permanently ends ownership for this apply."""
    ev = _mode_evidence(settings)
    perms = settings.get("permissions")
    if ev and (not isinstance(perms, dict) or perms.get("defaultMode") != ev[0]):
        settings["env"][_INSTALLED_MODE_KEY] = _format_retired_route_marker(ev)


def _advance_route_record(
    settings: Dict[str, Any],
    backup: Optional[Path],
    *,
    integrating: bool = False,
    settings_path: Optional[Path] = None,
    backup_digest: Optional[str] = None,
) -> None:
    """Preserve the route undo chain independently of permission ownership."""
    _retire_stale_mode(settings)
    record = _mode_record(settings)
    if not (
        integrating
        or record
        or _route_stamp(settings) is not None
        or _legacy_unverified_mode_record(settings) is not None
    ):
        return
    stamp = backup.suffix[1:] if backup else "0"
    if not _valid_mode_stamp(stamp) or (stamp == "0" and (backup or not integrating)):
        raise _ModeRecoveryError("Cannot record a route change without a valid settings backup.")
    if record:
        _record_integrated_mode(
            settings,
            record[0],
            stamp,
            backup_digest=backup_digest if backup_digest is not None else _backup_digest(backup),
            settings_path=settings_path,
        )
    else:
        settings["env"][_INSTALLED_MODE_KEY] = _format_route_marker_with_digest(
            backup, backup_digest=backup_digest
        )


def _previous_route(env: Dict[str, Any], original: Optional[Dict[str, Any]]) -> None:
    """Pop the current step without reviving previously relinquished permissions."""
    env.pop(_INSTALLED_MODE_KEY, None)
    if original is not None:
        if _legacy_unverified_mode_record(original) is not None:
            # Preserve legacy permission uncertainty and its pinned backup stamp.
            env[_INSTALLED_MODE_KEY] = original["env"][_INSTALLED_MODE_KEY]
            return
        previous_ev = _mode_evidence(original)
        if previous_ev is not None:
            env[_INSTALLED_MODE_KEY] = _format_retired_route_marker(previous_ev)
            return
        if _route_evidence(original) is not None:
            env[_INSTALLED_MODE_KEY] = original["env"][_INSTALLED_MODE_KEY]


_UNKNOWN_MODE_NOTE = (
    "Warning: kept permissions.defaultMode because ownership is unknown. "
    "Compare it with your pre-install settings backup before changing it."
)


def _read_cached_backup(
    backup: Path,
    snapshot_cache: Optional[dict[str, tuple[Dict[str, Any], bytes, str]]] = None,
) -> tuple[Dict[str, Any], bytes, str]:
    """Read a regular settings backup once per phase using *snapshot_cache*."""
    from .uninstall import _evidence_key

    key = _evidence_key(backup.name)
    if snapshot_cache is not None and key in snapshot_cache:
        return snapshot_cache[key]
    if backup.is_symlink() or not backup.is_file():
        raise _ModeRecoveryError(
            f"permissions.defaultMode unchanged. Restore unavailable {backup.name} and retry."
        )
    doc, raw_bytes = _load_settings_snapshot(backup)
    if raw_bytes is None:
        raise _ModeRecoveryError(
            f"permissions.defaultMode unchanged. Restore unavailable {backup.name} and retry."
        )
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if snapshot_cache is not None:
        snapshot_cache[key] = (doc, raw_bytes, digest)
    return doc, raw_bytes, digest


def _validate_mode_origin_chain(
    settings: Dict[str, Any],
    *,
    settings_path: Optional[Path] = None,
    snapshot_cache: Optional[dict[str, tuple[Dict[str, Any], bytes, str]]] = None,
) -> tuple[Dict[str, Any], Optional[bytes]]:
    """Verify a 5-field mode record's claimed origin against the linked backup chain.

    Returns ``(origin_doc, origin_bytes)`` for ``first_stamp`` (or ``({}, None)``
    when ``first_stamp == "0"``). Raises ``_ModeRecoveryError`` if the linked
    backup chain contradicts ``first_stamp`` / ``first_hash`` (e.g. forged
    ``first == latest`` hiding an earlier active mode record, or forged
    ``first == 0`` hiding pre-existing settings).
    """
    ev = _mode_evidence(settings)
    if ev is None:
        return {}, None
    _mode, first, latest, first_hash, latest_hash = ev
    if latest == "0":
        return {}, None
    path = settings_path if settings_path is not None else _settings_path()
    hop = latest
    expected_hop_hash: Optional[str] = latest_hash
    seen: set[str] = set()
    while True:
        if hop in seen:
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Backup cycle at {path.name}.bak.{hop}; "
                "refusing automatic recovery."
            )
        seen.add(hop)
        backup = path.with_name(f"{path.name}.bak.{hop}")
        try:
            doc, raw_bytes, actual_digest = _read_cached_backup(backup, snapshot_cache)
        except _ModeRecoveryError:
            raise
        except (ClaudeSettingsError, OSError, RecursionError, TypeError, ValueError) as exc:
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Repair unreadable {backup.name} and retry."
            ) from exc
        bad_marker = _malformed_provenance_marker(doc)
        if bad_marker is not None:
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Malformed {bad_marker} in {backup.name}; "
                "refusing automatic recovery."
            )
        if expected_hop_hash is not None and actual_digest != expected_hop_hash:
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Backup {backup.name} was modified "
                "after installation; restore the original backup and retry."
            )
        if hop == first:
            if actual_digest != first_hash:
                raise _ModeRecoveryError(
                    f"permissions.defaultMode unchanged. Backup {backup.name} was modified "
                    "after installation; restore the original backup and retry."
                )
            orig_ev = _mode_evidence(doc)
            orig_perms = doc.get("permissions")
            if (
                orig_ev is not None
                and isinstance(orig_perms, dict)
                and orig_perms.get("defaultMode") == orig_ev[0]
            ):
                raise _ModeRecoveryError(
                    f"permissions.defaultMode unchanged. Backup {backup.name} still carries "
                    f"an active permission ownership record, contradicting claimed origin "
                    f"{first}; refusing automatic recovery."
                )
            return doc, raw_bytes

        doc_ev = _mode_evidence(doc)
        doc_perms = doc.get("permissions")
        if (
            doc_ev is None
            or not isinstance(doc_perms, dict)
            or doc_perms.get("defaultMode") != doc_ev[0]
            or doc_ev[1] != first
            or doc_ev[3] != first_hash
        ):
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Claimed permission origin {first} "
                f"contradicts backup history at {backup.name}; refusing automatic recovery."
            )
        next_hop = doc_ev[2]
        next_hash = doc_ev[4]
        if next_hop == "0":
            if first != "0":
                raise _ModeRecoveryError(
                    f"permissions.defaultMode unchanged. Claimed permission origin {first} "
                    f"contradicts zero-origin history at {backup.name}; refusing automatic recovery."
                )
            return {}, None
        if int(next_hop) >= int(hop):
            raise _ModeRecoveryError(
                f"permissions.defaultMode unchanged. Non-monotonic backup chain at {backup.name}; "
                "refusing automatic recovery."
            )
        hop = next_hop
        expected_hop_hash = next_hash


def _has_legacy_mode_in_chain(
    settings: Dict[str, Any],
    *,
    settings_path: Optional[Path] = None,
    snapshot_cache: Optional[dict[str, tuple[Dict[str, Any], bytes, str]]] = None,
) -> bool:
    """Return True if *settings* or any backup along its ``route:`` chain has a legacy mode record."""
    if _legacy_unverified_mode_record(settings) is not None:
        return True
    path = settings_path if settings_path is not None else _settings_path()
    seen: set[str] = set()
    cur = settings
    while (stamp := _route_stamp(cur)) is not None:
        if stamp == "0" or stamp in seen:
            return False
        seen.add(stamp)
        backup = path.with_name(f"{path.name}.bak.{stamp}")
        try:
            cur, _raw, _digest = _read_cached_backup(backup, snapshot_cache)
        except (_ModeRecoveryError, OSError, ClaudeSettingsError, RecursionError):
            return False
        if _legacy_unverified_mode_record(cur) is not None:
            return True
    return False


def _route_mode_note(
    settings: Dict[str, Any],
    *,
    settings_path: Optional[Path] = None,
    snapshot_cache: Optional[dict[str, tuple[Dict[str, Any], bytes, str]]] = None,
) -> str:
    """Follow only this route's backups for a warning, never for permission ownership."""
    if _legacy_unverified_mode_record(settings) is not None:
        return _UNKNOWN_MODE_NOTE
    perms = settings.get("permissions")
    if not isinstance(perms, dict) or "defaultMode" not in perms:
        return ""
    path = settings_path if settings_path is not None else _settings_path()
    seen: set[str] = set()
    while (stamp := _route_stamp(settings)) is not None:
        if stamp == "0":
            return ""
        backup = path.with_name(f"{path.name}.bak.{stamp}")
        try:
            if stamp in seen:
                return _UNKNOWN_MODE_NOTE
            seen.add(stamp)
            settings, _raw, _digest = _read_cached_backup(backup, snapshot_cache)
        except (_ModeRecoveryError, OSError, ClaudeSettingsError, RecursionError):
            return _UNKNOWN_MODE_NOTE
        if _legacy_unverified_mode_record(settings) is not None:
            return _UNKNOWN_MODE_NOTE
        prior = settings.get("permissions")
        if (
            not isinstance(prior, dict)
            or "defaultMode" not in prior
            or prior["defaultMode"] != perms["defaultMode"]
            or _mode_record(settings)
        ):
            # A later user edit or an explicit tier ends the legacy question.
            return ""
    env = settings.get("env")
    if seen and isinstance(env, dict) and _INSTALLED_BASE_URL_KEY in env:
        return _UNKNOWN_MODE_NOTE
    return ""


def _undo_integrated_mode(
    settings: Dict[str, Any],
    original: Optional[Dict[str, Any]] = None,
    *,
    backup_bytes: Optional[bytes] = None,
    settings_path: Optional[Path] = None,
    snapshot_cache: Optional[dict[str, tuple[Dict[str, Any], bytes, str]]] = None,
) -> str:
    """Undo the latest apply for --revert, or the whole integration for uninstall."""
    ev = _mode_evidence(settings)
    env = settings.get("env")
    perms = settings.get("permissions")
    if not ev:
        if _route_stamp(settings) is not None:
            assert isinstance(env, dict)
            note = _route_mode_note(
                settings, settings_path=settings_path, snapshot_cache=snapshot_cache
            )
            _previous_route(env, original)
            return note
        if _legacy_unverified_mode_record(settings) is not None:
            # Digest-less legacy 2- or 3-field record cannot prove original backup
            # integrity; keep permissions.defaultMode and record for manual review.
            return _UNKNOWN_MODE_NOTE
        if (
            isinstance(env, dict)
            and _INSTALLED_BASE_URL_KEY in env
            and isinstance(perms, dict)
            and "defaultMode" in perms
        ):
            if original is not None:
                prior = original.get("permissions")
                if isinstance(prior, dict) and prior.get("defaultMode") == perms["defaultMode"]:
                    return ""
            # A backup and a tier name alone cannot distinguish an older
            # integration from a later independent user choice.
            return _UNKNOWN_MODE_NOTE
        return ""
    mode, stamp, latest_stamp, first_hash, latest_hash = ev
    assert isinstance(env, dict)
    reverting = original is not None
    if reverting and latest_stamp != "0":
        if backup_bytes is None or hashlib.sha256(backup_bytes).hexdigest() != latest_hash:
            raise _ModeRecoveryError(
                "permissions.defaultMode unchanged. Settings backup was modified after "
                "installation; restore the original backup and retry revert."
            )
    if not isinstance(perms, dict) or perms.get("defaultMode") != mode:
        _previous_route(env, original)
        return "kept the user's later permission setting"

    path = settings_path if settings_path is not None else _settings_path()
    # Validate the claimed permission origin (first_stamp/first_hash)
    # against the linked backup chain before restoring permissions.
    local_cache: dict[str, tuple[Dict[str, Any], bytes, str]] = (
        snapshot_cache if snapshot_cache is not None else {}
    )
    if reverting and latest_stamp != "0" and backup_bytes is not None:
        from .uninstall import _evidence_key

        latest_bak_key = _evidence_key(f"{path.name}.bak.{latest_stamp}")
        local_cache.setdefault(
            latest_bak_key,
            (original, backup_bytes, hashlib.sha256(backup_bytes).hexdigest()),
        )
    origin_doc, _origin_raw = _validate_mode_origin_chain(
        settings, settings_path=path, snapshot_cache=local_cache
    )
    if not reverting:
        original = origin_doc
    prior_permissions = original.get("permissions", {})
    if not isinstance(prior_permissions, dict) or (
        "defaultMode" in prior_permissions and not isinstance(prior_permissions["defaultMode"], str)
    ):
        raise _ModeRecoveryError("Invalid permissions in the backup. Repair it and retry.")
    _previous_route(env, original if reverting else None)
    previous_record = _mode_record(original) if reverting else None
    if previous_record and prior_permissions.get("defaultMode") == previous_record[0]:
        # Reverting one apply leaves an earlier integration in place.
        env[_INSTALLED_MODE_KEY] = original["env"][_INSTALLED_MODE_KEY]

    previous = original.get("permissions")
    legacy_tail = (
        f"; {_UNKNOWN_MODE_NOTE}"
        if _has_legacy_mode_in_chain(
            original, settings_path=settings_path, snapshot_cache=local_cache
        )
        else ""
    )
    if isinstance(previous, dict) and "defaultMode" in previous:
        perms["defaultMode"] = previous["defaultMode"]
        return f"restored permissions.defaultMode{legacy_tail}"
    del perms["defaultMode"]
    if not perms and "permissions" not in original:
        del settings["permissions"]
    return f"removed permissions.defaultMode{legacy_tail}"


def _restore_backup_atomic(
    bak: Optional[Path],
    *,
    expected_bytes: Any = _UNSET,
    _already_locked: bool = False,
) -> bool:
    """Atomically restore *bak* over Claude Code settings.json with CAS.

    Callers that have already inspected the target file should pass
    ``expected_bytes`` captured before deciding to restore; otherwise the
    baseline is snapshotted upon lock acquisition to protect the copy step.
    """
    if bak and bak.exists():
        target = _settings_path()
        lock_ctx = nullcontext() if _already_locked else _claude_settings_lock(target)
        with lock_ctx:
            baseline = (
                (target.read_bytes() if target.exists() else None)
                if expected_bytes is _UNSET
                else expected_bytes
            )

            def _revalidate() -> None:
                live = target.read_bytes() if target.exists() else None
                if live != baseline:
                    raise _SettingsChangedError(
                        "Claude Code settings.json changed during restore; no changes were written."
                    )

            with _atomic_replacement(target, before_replace=_revalidate) as tmp:
                shutil.copyfile(bak, tmp)
                with tmp.open("r+b") as staged:
                    os.fsync(staged.fileno())
        return True
    return False


def restore_backup(bak: Optional[Path]) -> bool:
    """Restore *bak* atomically over Claude Code settings.json."""
    return _restore_backup_atomic(bak)


def detect_claude_binary() -> Optional[str]:
    return shutil.which("claude")


def detect_claude_dir() -> Optional[Path]:
    p = Path.home() / ".claude"
    return p if p.is_dir() else None


def auto_detect_mode() -> str:
    """Detect the Claude Code consumption mode."""
    term = os.environ.get("TERM_PROGRAM", "")
    if os.environ.get("TMUX"):
        return "tmux"
    if term in ("vscode", "cursor", "windsurf"):
        return "ide"
    if not os.isatty(0) if hasattr(os, "isatty") else True:
        return "cron"
    return "cli"


def select_mode(mode: Optional[str] = None) -> str:
    selected = auto_detect_mode() if mode is None else mode
    if selected not in MODE_PROFILE_MAP:
        raise ValueError(
            f"Invalid Claude Code mode {selected!r}. Choose one of: {', '.join(MODE_PROFILE_MAP)}"
        )
    return selected


def _verify_retained_backup_digest(
    current: Dict[str, Any],
    settings_path: Path,
    stamp: str,
    backup_bytes: Optional[bytes],
) -> None:
    """Enforce applicable active/retired digests and interval provenance before revert.

    Runs even when ``stamp == "0"`` (original settings file absent) so malformed
    or unreadable interval receipts still fail closed instead of clearing ``route:0``.
    """
    actual_digest = (
        hashlib.sha256(backup_bytes).hexdigest()
        if (stamp != "0" and backup_bytes is not None)
        else None
    )
    bak_name = f"{settings_path.name}.bak.{stamp}" if stamp != "0" else settings_path.name

    def _check_doc(doc: Dict[str, Any], source_name: str) -> None:
        bad = _malformed_provenance_marker(doc)
        if bad is not None:
            raise _ModeRecoveryError(
                f"Malformed or contradictory {bad} provenance marker in {source_name}; "
                "refusing automatic revert."
            )
        if stamp != "0" and actual_digest is not None:
            for digest_map in (_all_recorded_digests(doc), _openai_recorded_digests(doc)):
                recorded = digest_map.get(stamp)
                if recorded is not None and recorded != actual_digest:
                    raise _ModeRecoveryError(
                        f"Settings backup {bak_name} was modified after installation; "
                        "restore the original backup and retry revert."
                    )

    _check_doc(current, settings_path.name)

    from .uninstall import _list_all_backups

    try:
        stamped_files, _legacy = _list_all_backups(settings_path)
    except OSError as exc:
        raise _ModeRecoveryError(
            f"Could not inspect backup directory {settings_path.parent} to verify {bak_name}."
        ) from exc

    target_ts = int(stamp)
    for ts, cand in stamped_files:
        if ts <= target_ts:
            continue
        try:
            if cand.is_symlink() or not cand.is_file():
                raise _ModeRecoveryError(
                    f"Backup {cand.name} is unavailable; cannot verify {bak_name}."
                )
            cand_doc, cand_raw = _load_settings_snapshot(cand)
        except _ModeRecoveryError:
            raise
        except (ClaudeSettingsError, OSError, RecursionError) as exc:
            raise _ModeRecoveryError(
                f"Backup {cand.name} is unreadable; cannot verify {bak_name}."
            ) from exc
        if cand_raw is None:
            raise _ModeRecoveryError(
                f"Backup {cand.name} is unavailable; cannot verify {bak_name}."
            )
        if "env" in cand_doc and not isinstance(cand_doc["env"], dict):
            raise _ModeRecoveryError(
                f"Backup {cand.name} has an invalid 'env' field; cannot verify {bak_name}."
            )
        _check_doc(cand_doc, cand.name)


def configure_settings(mode: str = "cli", proxy_url: str = PROXY_URL) -> Dict[str, Any]:
    """Route Claude Code through the proxy by updating ``settings.json``.

    Raise ``ValueError`` before backup or write for an existing user gateway
    or a proxy URL containing credentials, a query or a fragment.
    Raises ``ClaudeSettingsError`` before writing anything when an existing
    ``settings.json`` cannot be parsed; the file is left byte-for-byte intact.
    """
    mode = select_mode(mode)
    settings_p = _settings_path()
    with _claude_settings_lock(settings_p):
        settings, expected_bytes = _load_settings_snapshot(settings_p)
        _check_claude_gateway(settings, proxy_url)
        env = settings.setdefault("env", {})
        prev_base = env.get("ANTHROPIC_BASE_URL")
        prev_profile = env.get("TOKENPAK_PROFILE")
        previous_marker = env.get(_INSTALLED_BASE_URL_KEY)
        prev_mode_key = env.get(_INSTALLED_MODE_KEY)
        profile = MODE_PROFILE_MAP[mode]

        _retire_stale_mode(settings)
        env = settings.setdefault("env", {})
        mode_retired = env.get(_INSTALLED_MODE_KEY) != prev_mode_key
        route_changed = (
            prev_base != proxy_url or prev_profile != profile or previous_marker != proxy_url
        )
        had_record = _routing_backup_stamp(settings) is not None
        needs_advance = not had_record or route_changed
        if not needs_advance and not mode_retired:
            return settings

        env["ANTHROPIC_BASE_URL"] = proxy_url
        env[_INSTALLED_BASE_URL_KEY] = proxy_url
        env["TOKENPAK_PROFILE"] = profile
        # An empty snapshot stops uninstall from walking into an older cycle
        # when there was no settings file to back up for this install.
        record_missing = expected_bytes is None
        backup: Optional[Path] = None
        if needs_advance:
            backup = _backup_settings(
                settings_p, record_missing=record_missing, expected_bytes=expected_bytes
            )
            try:
                bak_digest = _verified_backup_digest(backup, expected_bytes)
                _advance_route_record(
                    settings,
                    backup,
                    integrating=True,
                    settings_path=settings_p,
                    backup_digest=bak_digest,
                )
            except BaseException:
                if record_missing and backup is not None:
                    backup.unlink(missing_ok=True)
                raise
        elif mode_retired:
            # Preserve the pre-retirement 5-field mode record (and its backup
            # digests) in the active interval without advancing the route pointer.
            backup = _backup_settings(settings_p, expected_bytes=expected_bytes)
            _verified_backup_digest(backup, expected_bytes)
        try:
            _atomic_write_settings(settings, settings_p, expected_bytes=expected_bytes)
        except BaseException:
            if record_missing and backup is not None:
                backup.unlink(missing_ok=True)
            raise
    return settings


def install_systemd_unit(proxy_url: str = PROXY_URL) -> Path:
    unit = _systemd_unit_path()
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(f"""[Unit]
Description=TokenPak Proxy
After=network.target

[Service]
ExecStart=tokenpak serve --port 8766
Environment=TOKENPAK_PROXY_URL={proxy_url}
Restart=on-failure

[Install]
WantedBy=default.target
""")
    return unit


def run_smoke_test(proxy_url: str = PROXY_URL) -> bool:
    try:
        import urllib.request

        with urllib.request.urlopen(f"{proxy_url}/health", timeout=5) as r:
            return bool(r.status == 200)
    except Exception:
        return False


def run_install_cmd(args: Any) -> None:
    """Configure Claude Code (and the optional extras) for the proxy.

    An unparseable ``settings.json`` raises ``ClaudeSettingsError`` from the
    first step, so nothing else is installed around a file we refused to
    touch and no caller can mistake the run for a completed install.
    """
    mode = select_mode(getattr(args, "mode", None))
    if not detect_claude_binary() and not detect_claude_dir():
        print(
            "Claude Code was not found: no 'claude' binary on PATH or ~/.claude directory. "
            "Install Claude Code before configuring TokenPak.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    proxy_url = getattr(args, "proxy_url", PROXY_URL) or PROXY_URL
    configure_settings(mode=mode, proxy_url=proxy_url)
    if getattr(args, "systemd", False):
        install_systemd_unit(proxy_url=proxy_url)

    # Never silently mutate unrelated OpenClaw configs during Claude Code setup.
    # Require explicit opt-in via ``include_openclaw``.
    if getattr(args, "include_openclaw", False):
        _setup_openclaw_if_present(proxy_url)


def _setup_openclaw_if_present(proxy_url: str) -> None:
    """Auto-detect OpenClaw and configure tokenpak integration."""
    try:
        from tokenpak.sdk.openclaw import detect_openclaw, setup_openclaw
    except ImportError:
        return

    if not detect_openclaw():
        return

    print("  OpenClaw detected — configuring tokenpak providers...")
    result = setup_openclaw(proxy_url=proxy_url)

    if "error" in result:
        print(f"  OpenClaw setup error: {result['error']}")
        return

    configs = result.get("configs", [])
    if not isinstance(configs, list):
        return
    for cfg in configs:
        if not isinstance(cfg, dict):
            continue
        path = cfg.get("path", "?")
        if cfg.get("error"):
            print(f"  {path}: {cfg['error']}")
            continue
        added = cfg.get("providers_added", [])
        updated = cfg.get("providers_updated", [])
        removed = cfg.get("providers_removed", [])
        bits = []
        if added:
            bits.append(f"+{len(added)} ({', '.join(added)})")
        if updated:
            bits.append(f"~{len(updated)} ({', '.join(updated)})")
        if removed:
            bits.append(f"-{len(removed)} ({', '.join(removed)}: choose another model)")
        summary = "; ".join(bits) or "up to date"
        print(f"  {path}: {summary}")


# ``ClaudeSettingsError`` is importable but deliberately not listed: ``__all__``
# is the snapshotted public API, and callers can catch it as ``ValueError``.
__all__ = [
    "PROXY_URL",
    "MODE_PROFILE_MAP",
    "_atomic_write_settings",
    "_backup_settings",
    "_load_settings_for_update",
    "_read_settings",
    "_settings_path",
    "_systemd_unit_path",
    "auto_detect_mode",
    "configure_settings",
    "detect_claude_binary",
    "detect_claude_dir",
    "install_systemd_unit",
    "restore_backup",
    "run_install_cmd",
    "run_smoke_test",
    "select_mode",
]
