# SPDX-License-Identifier: Apache-2.0
"""``pre_send.sh`` starts ``pre_send.py`` for sessions that an older version started."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "tokenpak" / "companion" / "hooks"


def _bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")  # bash on PATH can be the WSL starter.
    for parent in Path(git).parents if git else ():
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    return None


pytestmark = pytest.mark.skipif(_bash() is None, reason="needs bash")


def _run(script: Path, payload: dict, **env: str) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    return subprocess.run(
        [_bash(), script.as_posix()],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        env={**clean, "TOKENPAK_COMPANION_PYTHON": Path(sys.executable).as_posix(), **env},
    )


@pytest.mark.parametrize("budget, status", [("0", 0), ("0.01", 2)])
def test_the_starter_gives_the_answer_of_the_hook(tmp_path, budget, status):
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(b"x" * 40_000)
    result = _run(
        HOOKS / "pre_send.sh",
        {"session_id": "starter", "transcript_path": str(transcript), "prompt": "x"},
        PYTHONPATH=str(ROOT),
        TOKENPAK_COMPANION_JOURNAL_DIR=str(tmp_path / "journal"),
        TOKENPAK_COMPANION_ASYNC_FLUSH="0",
        TOKENPAK_COMPANION_BUDGET=budget,
    )
    assert result.returncode == status, result.stderr
    if status:
        assert json.loads(result.stdout)["hookSpecificOutput"]["decision"] == "block"
        assert "budget exceeded" in result.stderr
    else:
        assert result.stdout == ""
        assert "tokenpak: ~10,000 tokens" in result.stderr


@pytest.mark.parametrize("status, expected", [(0, 0), (1, 0), (2, 2), (None, 0)])
def test_only_a_refusal_stops_the_prompt(tmp_path, status, expected):
    script = tmp_path / "with space" / "pre_send.sh"
    script.parent.mkdir()
    script.write_bytes((HOOKS / "pre_send.sh").read_bytes())
    if status is not None:
        script.with_suffix(".py").write_text(f"raise SystemExit({status})")
    assert _run(script, {}).returncode == expected
    # A session goes on when its Python is gone.
    assert _run(script, {}, TOKENPAK_COMPANION_PYTHON="/no/python").returncode == 0
