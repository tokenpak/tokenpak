# SPDX-License-Identifier: Apache-2.0
"""Minimal child environment for isolated profile tests."""

import os
from pathlib import Path


def isolated_profile(home: Path) -> dict[str, str]:
    """Give the interpreter a usable runtime with both home variables isolated."""
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONUTF8": "1",
    }
    if os.name == "nt":
        # Windows needs SystemRoot before Python can initialize. Do not
        # inherit TokenPak settings, credentials or the operator's profile.
        for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
        env["APPDATA"] = str(home / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    return env
