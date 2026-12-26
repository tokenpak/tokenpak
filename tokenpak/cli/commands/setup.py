"""tokenpak.cli.commands.setup — setup wizard for tokenpak installation."""

from __future__ import annotations

import os
import re
from copy import deepcopy
from ipaddress import IPv6Address
from pathlib import Path
from typing import Any, Dict, Optional

from tokenpak.cli.commands._loopback_url import same_endpoint
from tokenpak.cli.commands.install import (
    _DEFAULT_CLAUDE_PROXY_URL,
    _INSTALLED_BASE_URL_KEY,
    _INSTALLED_OPENAI_BASE_URL_KEY,
    _INSTALLED_OPENAI_ROUTE_KEY,
    _advance_route_record,
    _atomic_write_settings,
    _backup_settings,
    _check_claude_gateway,
    _check_openai_gateway,
    _claude_settings_lock,
    _format_route_marker_with_digest,
    _load_settings_snapshot,
    _mode_record,
    _openai_route_stamp,
    _owns_openai_base_url,
    _retire_stale_mode,
    _route_stamp,
    _verified_backup_digest,
)

PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", _DEFAULT_CLAUDE_PROXY_URL)
OPENAI_PROXY_URL = os.environ.get("TOKENPAK_OPENAI_PROXY_URL", "http://127.0.0.1:8766")

# RFC 3986 URI components. A percent escape is a single grammar token.
_REG_NAME_CHAR = r"(?:[a-z0-9._~!$&'()*+,;=-]|%[a-f0-9]{2})"
_USERINFO_CHAR = rf"(?:{_REG_NAME_CHAR}|:)"
_PCHAR = rf"(?:{_USERINFO_CHAR}|@)"
_QUERY_CHAR = rf"(?:{_PCHAR}|[/?])"
_HTTP_URI = re.compile(
    rf"https?://(?:{_USERINFO_CHAR}*@)?"
    rf"(?:{_REG_NAME_CHAR}+|\[(?:(?P<ipv6>[0-9a-f:.]+)|v[0-9a-f]+\.[a-z0-9._~!$&'()*+,;=:-]+)\])"
    rf"(?::(?P<port>[0-9]*))?(?:/{_PCHAR}*)*(?:\?{_QUERY_CHAR}*)?(?:\#{_QUERY_CHAR}*)?",
    re.ASCII | re.IGNORECASE,
)


def detect_claude_code() -> Optional[Path]:
    """Find the Claude Code settings directory."""
    p = Path.home() / ".claude"
    return p if p.exists() else None


def detect_openai() -> bool:
    """Detect if OpenAI API key is configured."""
    return bool(os.environ.get("OPENAI_API_KEY"))


def detect_google() -> bool:
    """Detect if Google API key is configured."""
    return bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))


def _is_http_url(value: Any) -> bool:
    """Recognize a complete HTTP(S) URI with a host and a usable port."""
    if not isinstance(value, str):
        return False
    match = _HTTP_URI.fullmatch(value.strip())
    if match is None:
        return False
    port = (match["port"] or "").lstrip("0")
    if len(port) > 5 or (len(port) == 5 and port > "65535"):
        return False
    if match["ipv6"]:
        try:
            IPv6Address(match["ipv6"])
        except ValueError:
            return False
    return True


def configure_claude_code(
    proxy_url: str = PROXY_URL,
    openai_proxy_url: str = OPENAI_PROXY_URL,
    claude_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write ANTHROPIC_BASE_URL into Claude Code settings.json.

    Raises ``ClaudeSettingsError`` before creating or writing anything when an
    existing ``settings.json`` cannot be parsed; the file is left byte-for-byte
    intact. Changed settings are backed up before atomic replacement; unchanged
    settings are returned without writing or backing up. A missing file is created.
    A changed custom HTTP(S) route gets an ownership record alongside the URL.
    A conflicting user gateway raises ``ValueError`` before backup or write.
    """
    base = claude_dir or detect_claude_code() or Path.home() / ".claude"
    settings_path = base / "settings.json"
    with _claude_settings_lock(settings_path):
        settings, expected_bytes = _load_settings_snapshot(settings_path)
        original = deepcopy(settings)

        orig_env = original.get("env", {}) if isinstance(original.get("env"), dict) else {}
        openai_detected = detect_openai()
        if openai_detected:
            _check_openai_gateway(original, openai_proxy_url)

        env = settings.setdefault("env", {})
        if env.get("ANTHROPIC_BASE_URL") != proxy_url:
            # The backup keeps the prior ownership record with the URL it describes.
            if _is_http_url(proxy_url) and (
                not same_endpoint(proxy_url, _DEFAULT_CLAUDE_PROXY_URL)
                or _mode_record(settings)
                or _route_stamp(settings) is not None
            ):
                env[_INSTALLED_BASE_URL_KEY] = proxy_url
            else:
                env.pop(_INSTALLED_BASE_URL_KEY, None)
            env["ANTHROPIC_BASE_URL"] = proxy_url
        openai_written = False
        if openai_detected:
            current_openai = orig_env.get("OPENAI_BASE_URL")
            # Write OPENAI_BASE_URL and acquire ownership only when unset or
            # affirmatively owned. An identical unreceipted endpoint is a no-op.
            if current_openai in (None, "") or _owns_openai_base_url(orig_env):
                env["OPENAI_BASE_URL"] = openai_proxy_url
                env[_INSTALLED_OPENAI_BASE_URL_KEY] = openai_proxy_url
                openai_written = (
                    orig_env.get("OPENAI_BASE_URL") != openai_proxy_url
                    or orig_env.get(_INSTALLED_OPENAI_BASE_URL_KEY) != openai_proxy_url
                    or _openai_route_stamp(original) is None
                )

        route_changed = settings != original or openai_written
        _retire_stale_mode(settings)
        if settings != original or openai_written:
            _check_claude_gateway(original, proxy_url)
            # An empty snapshot keeps uninstall within this routing cycle.
            record_missing = expected_bytes is None
            backup = _backup_settings(
                settings_path,
                record_missing=record_missing,
                expected_bytes=expected_bytes,
            )
            try:
                expected_digest = _verified_backup_digest(backup, expected_bytes)
                if route_changed:
                    _advance_route_record(
                        settings,
                        backup,
                        integrating=True,
                        settings_path=settings_path,
                        backup_digest=expected_digest,
                    )
                if openai_written:
                    settings["env"][_INSTALLED_OPENAI_ROUTE_KEY] = _format_route_marker_with_digest(
                        backup, backup_digest=expected_digest
                    )
                _atomic_write_settings(settings, settings_path, expected_bytes=expected_bytes)
            except BaseException:
                if record_missing and backup is not None:
                    backup.unlink(missing_ok=True)
                raise
    return settings


def run_setup_cmd(args: Any) -> None:
    claude_dir = getattr(args, "claude_dir", None)
    if claude_dir:
        claude_dir = Path(claude_dir)
    configure_claude_code(claude_dir=claude_dir)


__all__ = [
    "PROXY_URL",
    "OPENAI_PROXY_URL",
    "configure_claude_code",
    "detect_claude_code",
    "detect_openai",
    "detect_google",
    "run_setup_cmd",
]
