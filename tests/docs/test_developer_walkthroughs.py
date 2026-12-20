# SPDX-License-Identifier: Apache-2.0
"""Exercise the examples developers copy from the main guides."""

from __future__ import annotations

import os
import re
import runpy
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tokenpak._cli_core import build_parser

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PAGES = [
    "index.md",
    "install-guide.md",
    "getting-started.md",
    "quickstart.md",
    "onboarding.md",
    "cache.md",
    "faq.md",
    "telemetry.md",
    "guides/telemetry.md",
    "guides/value-proof.md",
    "MIGRATION_GUIDE.md",
]


def fences(page):
    source = (DOCS / page).read_text(encoding="utf-8")
    for match in re.finditer(r"^ *```([\w-]*) *\n(.*?)^ *``` *$", source, re.M | re.S):
        yield match[1], textwrap.dedent(match[2])


def commands(page):
    for lang, body in fences(page):
        if lang not in {"console", "sh", "bash", "powershell"}:
            continue
        for line in body.replace("\\\n", " ").splitlines():
            line = re.sub(r"^([A-Z_]+=[^ ]+ )+", "", line.strip())
            if not line.startswith("tokenpak "):
                continue
            argv = shlex.split(line, comments=True)[1:]
            if argv and argv[-1] == "&":
                argv.pop()
            yield argv


def test_cli_examples_use_supported_commands_and_flags():
    parser = build_parser()
    checked = set()
    for page in PAGES:
        for argv in commands(page):
            # main() handles these before argparse. Never launch a client in this test.
            if argv in (["--version"], ["claude"], ["codex"]):
                continue
            try:
                parser.parse_args(argv)
            except SystemExit as exc:
                if exc.code:
                    pytest.fail(f"{page} rejects tokenpak {shlex.join(argv)}")
            checked.add(tuple(argv))
    assert ("budget", "set", "--monthly", "50", "--alert-at", "80") in checked
    assert ("index", "--status") in checked
    assert ("search", "checkerboard", "--top-k", "1", "--budget", "128") in checked


@pytest.mark.parametrize("page", ["index.md", "install-guide.md", "quickstart.md", "cache.md"])
def test_python_walkthroughs_run_offline(tmp_path, monkeypatch, page):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "profile"))
    backup = tmp_path / "example-settings.json"
    backup.write_text('{"example": true}', encoding="utf-8")
    script = tmp_path / "walkthrough.py"
    monkeypatch.setattr(sys, "argv", [str(script), str(backup)])
    snippets = [body for lang, body in fences(page) if lang == "python"]
    assert snippets
    for body in snippets:
        script.write_text(body, encoding="utf-8")
        result = runpy.run_path(str(script))
        if "compiled" in result:
            assert "migration" in result["compiled"].to_prompt().lower()
        if "prompt" in result:
            assert result["prompt"].strip()


def test_copy_paste_trial_index(tmp_path):
    """Run the commands exactly as written, including the location of --db."""
    source = (DOCS / "getting-started.md").read_text(encoding="utf-8")
    sentence = next(line[2:] for line in source.splitlines() if line.startswith("> The thumbnail"))
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "intro.md").write_text(sentence, encoding="utf-8")
    env = dict(os.environ)
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TOKENPAK_HOME=str(tmp_path / "profile"),
        TOKENPAK_NONINTERACTIVE="1",
        TOKENPAK_NO_UPDATE_CHECK="1",
        TOKENPAK_MODEL_DISCOVERY="0",
        PYTHONPATH=str(ROOT),
        PYTHONUTF8="1",
    )
    output = []
    for argv in commands("getting-started.md"):
        if argv[:2] != ["--db", "trial.db"]:
            continue
        proc = subprocess.run(
            [sys.executable, "-m", "tokenpak", *argv],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        output.append(proc.stdout)

    indexed, status, found = output
    assert "Indexed: 1" in indexed
    assert "Total indexed files: 1" in status
    assert "intro.md" in found and sentence in found
    assert not (tmp_path / "profile" / "registry.db").exists()
