# SPDX-License-Identifier: Apache-2.0
"""Locate a Bash that can run workflow snippets in the native checkout."""

import os
import shutil
from pathlib import Path


def workflow_bash() -> str | None:
    if os.name == "nt":
        # System32/bash.exe launches WSL and does not accept native paths.
        # Git for Windows provides a Bash for the same host as the test.
        git = shutil.which("git")
        if git:
            candidate = Path(git).resolve().parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash")
