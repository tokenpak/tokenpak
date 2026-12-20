"""
token_manager.py — Dashboard token generation and management for TokenPak.

Token file: ``dashboard_token`` in the TokenPak home
Permissions: 0o600 (owner read-write only)
Format: 32-char random hex string
"""

import os
import secrets
import time
from pathlib import Path

from tokenpak import _paths
from tokenpak.vault._atomic import _publish, _read_published_text


def _token_file() -> Path:
    """In the home that is active at the call."""
    return _paths.write_home() / "dashboard_token"


def generate_token() -> str:
    """Generate a 32-char random hex token."""
    return secrets.token_hex(16)


def load_or_create_token() -> str:
    """Load token from file, or create a new one if it is missing or empty."""
    path = _token_file()
    for _ in range(20):
        try:
            if token := _read_published_text(path).strip():
                return token
        except FileNotFoundError:
            token = generate_token()
            _make_folder(path)
            try:
                # Private from its first byte, and only one of two processes makes it.
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with open(fd, "w", encoding="utf-8") as stream:
                stream.write(token)
            return token
        time.sleep(0.05)  # Another process has just made the file and writes it now.
    # The process that made it has ended. If others replace it now too, the last token counts.
    regenerate_token()
    time.sleep(0.1)
    return get_token()


def regenerate_token() -> str:
    """Create a new token, overwrite the existing file."""
    token, path = generate_token(), _token_file()
    _make_folder(path)
    new = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    # On Windows, ``tempfile.mkstemp`` does not end in a folder that nobody may write to.
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as stream:
            stream.write(token)
        _publish(new, path)
    except BaseException:
        new.unlink(missing_ok=True)
        raise
    return token


def get_token() -> str:
    """
    Return the current token.

    Raises FileNotFoundError if token file is missing.
    Use load_or_create_token() if auto-creation is acceptable.
    """
    try:
        return _read_published_text(_token_file()).strip()
    except FileNotFoundError:
        raise FileNotFoundError(
            "Dashboard token not found. Run: tokenpak dashboard --show-token  (auto-creates one)"
        ) from None


def _make_folder(path: Path) -> None:
    if path.parent == _paths.write_home():
        _paths.ensure_home()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
