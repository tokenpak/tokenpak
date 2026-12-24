"""tokenpak.cli.commands.install — install/configure tokenpak for Claude Code."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, cast

_DEFAULT_CLAUDE_PROXY_URL = "http://127.0.0.1:8766"
PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", _DEFAULT_CLAUDE_PROXY_URL)

# Records the ANTHROPIC_BASE_URL value TokenPak wrote, so uninstall can tell it
# apart from a gateway the user points Claude Code at afterwards.
_INSTALLED_BASE_URL_KEY = "TOKENPAK_INSTALLED_BASE_URL"
_INSTALLED_MODE_KEY = "TOKENPAK_INSTALLED_CLAUDE_MODE"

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


def _check_openai_gateway(settings: Dict[str, Any], openai_proxy_url: str) -> None:
    """Require a deliberate routing choice before replacing an OpenAI gateway."""
    from ._loopback_url import matches_any, same_endpoint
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
    known_tokenpak = (
        openai_proxy_url,
        "http://127.0.0.1:8767",
        _DEFAULT_CLAUDE_PROXY_URL,
        f"{_DEFAULT_CLAUDE_PROXY_URL}/v1",
    )
    if current not in (None, "") and (
        not usable(current) or not matches_any(current, known_tokenpak)
    ):
        source = "Claude Code settings"
    elif inherited and (not usable(inherited) or not same_endpoint(inherited, openai_proxy_url)):
        source = "the current environment"
    else:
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


def _load_settings_for_update(path: Optional[Path] = None) -> Dict[str, Any]:
    """Read ``settings.json`` as the starting point of a read-modify-write.

    A missing file is ``{}`` (the caller creates it). A file that exists but
    cannot be parsed raises ``ClaudeSettingsError`` instead: treating it as
    ``{}`` made every writer replace the user's file — hand-edited settings
    with one stray comma included — with a fresh one holding only our keys.
    """
    p = path if path is not None else _settings_path()
    if not p.exists():
        return {}
    try:
        # Bytes, not locale-decoded text: json detects UTF-8/16/32 and a BOM
        # itself, so a valid file is never reported as unparseable just because
        # the platform's default encoding is not the one it was saved in.
        data = json.loads(p.read_bytes())
    except (OSError, ValueError) as exc:
        raise ClaudeSettingsError(p, str(exc)) from exc
    if not isinstance(data, dict):
        raise ClaudeSettingsError(
            p, f"expected a JSON object at the top level, found {type(data).__name__}"
        )
    return cast(Dict[str, Any], data)


@contextmanager
def _atomic_replacement(path: Path) -> Iterator[Path]:
    """Stage a replacement beside its destination and clean up on failure."""
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    tmp = Path(name)
    try:
        os.close(fd)
        yield tmp
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_settings(data: Dict[str, Any], path: Optional[Path] = None) -> None:
    p = path if path is not None else _settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with _atomic_replacement(p) as tmp, tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _backup_settings(
    path: Optional[Path] = None, *, record_missing: bool = False
) -> Optional[Path]:
    p = path if path is not None else _settings_path()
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
                with p.open("rb") as source:
                    shutil.copyfileobj(source, backup)
            else:
                backup.write(b"{}")
    except BaseException:
        bak.unlink()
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
    return stamp.isascii() and stamp.isdigit() and len(stamp) <= 20


def _mode_record(settings: Dict[str, Any]) -> tuple[str, str, str] | None:
    """Return installed mode, first backup for uninstall and current backup for revert."""
    from .permissions import CLAUDE_MODE_TO_TIER

    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    if not isinstance(raw, str):
        return None
    mode, _, stamps = raw.partition(":")
    first, sep, latest = stamps.partition(":")
    if not sep:
        latest = first
    if mode in CLAUDE_MODE_TO_TIER and _valid_mode_stamp(first) and _valid_mode_stamp(latest):
        return mode, first, latest
    return None


def _route_stamp(settings: Dict[str, Any]) -> str | None:
    """A route-only receipt never grants ownership of a permission."""
    env = settings.get("env")
    raw = env.get(_INSTALLED_MODE_KEY) if isinstance(env, dict) else None
    if isinstance(raw, str) and raw.startswith("route:") and _valid_mode_stamp(raw[6:]):
        return raw[6:]
    return None


def _record_integrated_mode(settings: Dict[str, Any], mode: str, stamp: str) -> None:
    """Save the ownership marker in the same atomic write as the new mode."""
    record = _mode_record(settings)
    first = stamp
    if record and settings["permissions"].get("defaultMode") == record[0]:
        first = record[1]
    settings["env"][_INSTALLED_MODE_KEY] = f"{mode}:{first}:{stamp}"


def _retire_stale_mode(settings: Dict[str, Any]) -> None:
    """An observed user edit permanently ends ownership for this apply."""
    record = _mode_record(settings)
    perms = settings.get("permissions")
    if record and (not isinstance(perms, dict) or perms.get("defaultMode") != record[0]):
        settings["env"][_INSTALLED_MODE_KEY] = f"route:{record[2]}"


def _advance_route_record(
    settings: Dict[str, Any], backup: Optional[Path], *, integrating: bool = False
) -> None:
    """Preserve the route undo chain independently of permission ownership."""
    _retire_stale_mode(settings)
    record = _mode_record(settings)
    if not (integrating or record or _route_stamp(settings) is not None):
        return
    stamp = backup.suffix[1:] if backup else "0"
    if not _valid_mode_stamp(stamp) or (stamp == "0" and (backup or not integrating)):
        raise _ModeRecoveryError("Cannot record a route change without a valid settings backup.")
    if record:
        _record_integrated_mode(settings, record[0], stamp)
    else:
        settings["env"][_INSTALLED_MODE_KEY] = f"route:{stamp}"


def _previous_route(env: Dict[str, Any], original: Optional[Dict[str, Any]]) -> None:
    """Pop the current step without reviving previously relinquished permissions."""
    env.pop(_INSTALLED_MODE_KEY, None)
    if original is not None:
        previous = _mode_record(original)
        stamp = previous[2] if previous else _route_stamp(original)
        if stamp is not None:
            env[_INSTALLED_MODE_KEY] = f"route:{stamp}"


_UNKNOWN_MODE_NOTE = (
    "Warning: kept permissions.defaultMode because ownership is unknown. "
    "Compare it with your pre-install settings backup before changing it."
)


def _route_mode_note(settings: Dict[str, Any]) -> str:
    """Follow only this route's backups for a warning, never for permission ownership."""
    perms = settings.get("permissions")
    if not isinstance(perms, dict) or "defaultMode" not in perms:
        return ""
    path = _settings_path()
    seen: set[str] = set()
    while (stamp := _route_stamp(settings)) is not None:
        if stamp == "0":
            return ""
        backup = path.with_name(f"{path.name}.bak.{stamp}")
        try:
            if stamp in seen or backup.is_symlink() or not backup.is_file():
                return _UNKNOWN_MODE_NOTE
            seen.add(stamp)
            settings = _load_settings_for_update(backup)
        except (OSError, ClaudeSettingsError, RecursionError):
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
    settings: Dict[str, Any], original: Optional[Dict[str, Any]] = None
) -> str:
    """Undo the latest apply for --revert, or the whole integration for uninstall."""
    record = _mode_record(settings)
    env = settings.get("env")
    perms = settings.get("permissions")
    if not record:
        if _route_stamp(settings) is not None:
            assert isinstance(env, dict)
            note = _route_mode_note(settings)
            _previous_route(env, original)
            return note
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
    mode, stamp, _ = record
    assert isinstance(env, dict)
    if not isinstance(perms, dict) or perms.get("defaultMode") != mode:
        _previous_route(env, original)
        return "kept the user's later permission setting"

    reverting = original is not None
    if original is None:
        original = {}
        if stamp != "0":
            path = _settings_path()
            backup = path.with_name(f"{path.name}.bak.{stamp}")
            try:
                if not backup.is_file() or backup.is_symlink():
                    raise _ModeRecoveryError(
                        f"permissions.defaultMode unchanged. Restore unavailable {backup.name} and retry uninstall."
                    )
                # Missing files must never be interpreted as empty backups.
                original = json.loads(backup.read_bytes())
                if not isinstance(original, dict):
                    raise TypeError("invalid settings backup")
            except (OSError, TypeError, json.JSONDecodeError, UnicodeError) as exc:
                raise _ModeRecoveryError(
                    f"permissions.defaultMode unchanged. Repair unreadable {backup.name} and retry uninstall."
                ) from exc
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
    if isinstance(previous, dict) and "defaultMode" in previous:
        perms["defaultMode"] = previous["defaultMode"]
        return "restored permissions.defaultMode"
    del perms["defaultMode"]
    if not perms and "permissions" not in original:
        del settings["permissions"]
    return "removed permissions.defaultMode"


def restore_backup(bak: Optional[Path]) -> bool:
    if bak and bak.exists():
        with _atomic_replacement(_settings_path()) as tmp:
            shutil.copyfile(bak, tmp)
        return True
    return False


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


def configure_settings(mode: str = "cli", proxy_url: str = PROXY_URL) -> Dict[str, Any]:
    """Route Claude Code through the proxy by updating ``settings.json``.

    Raise ``ValueError`` before backup or write for an existing user gateway
    or a proxy URL containing credentials, a query or a fragment.
    Raises ``ClaudeSettingsError`` before writing anything when an existing
    ``settings.json`` cannot be parsed; the file is left byte-for-byte intact.
    """
    mode = select_mode(mode)
    settings = _load_settings_for_update()
    _check_claude_gateway(settings, proxy_url)
    env = settings.setdefault("env", {})
    env["ANTHROPIC_BASE_URL"] = proxy_url
    env[_INSTALLED_BASE_URL_KEY] = proxy_url
    env["TOKENPAK_PROFILE"] = MODE_PROFILE_MAP[mode]
    # An empty snapshot stops uninstall from walking into an older cycle
    # when there was no settings file to back up for this install.
    record_missing = not _settings_path().exists()
    backup = _backup_settings(record_missing=record_missing)
    try:
        _advance_route_record(settings, backup)
        _atomic_write_settings(settings)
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
