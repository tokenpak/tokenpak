# SPDX-License-Identifier: Apache-2.0
"""Locate a Bash that can run workflow snippets in the native checkout."""

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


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


def runner_env(folder: Path, **env: str) -> dict[str, str]:
    """The environment of a workflow step: the Python of this test run as
    ``python`` and ``python3``, and no variable of the runner that ``env`` does
    not give. A private term list of this computer is not used."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("python", "python3"):
        command = f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "$@"\n'
        (folder / name).write_text(command, encoding="utf-8", newline="\n")
        (folder / name).chmod(0o755)
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "PRIVATE_TERMS"))}
    return {
        **kept,
        "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
        "PYTHONUTF8": "1",
        "PRIVATE_TERMS_FILE": str(folder / "no-list"),
        "GITHUB_WORKSPACE": ROOT.as_posix(),
        **env,
    }
