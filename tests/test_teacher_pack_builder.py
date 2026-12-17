from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from tokenpak.compression.teacher import build_teacher_pack


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_teacher_builder_is_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    commands = tmp_path / "commands"
    output = tmp_path / "recipes"

    _write(
        source / "Task.md",
        """---
tags: [workflow, trigger]
---
Use trigger flow. See [doc](./missing.md)
""",
    )
    _write(source / "Guide.md", "#workflow\nSome context for workflow.")
    _write(commands / "trigger.py", "")
    _write(commands / "workflow.py", "")

    first = build_teacher_pack([str(source)], [str(commands)], str(output), version="v1")
    second = build_teacher_pack([str(source)], [str(commands)], str(output), version="v1")

    assert first.source_fingerprint == second.source_fingerprint

    recipes = json.loads(first.recipes_path.read_text(encoding="utf-8"))
    intents = [r["intent"] for r in recipes["recipes"]]
    assert intents == sorted(intents)
    assert all("required_blocks" in r and "optional_blocks" in r for r in recipes["recipes"])
    assert all("token_budget" in r for r in recipes["recipes"])


def test_teacher_builder_validation_reports_missing_and_stale(tmp_path: Path) -> None:
    source = tmp_path / "vault"
    commands = tmp_path / "commands"
    output = tmp_path / "recipes"

    _write(source / "Only.md", "No matching tags or intents.")
    _write(commands / "nonmatch.py", "")

    result = build_teacher_pack(
        [str(source)], [str(commands)], str(output), version="v2", default_budget=10
    )
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))

    assert report["summary"]["missing_source_count"] >= 1
    assert "nonmatch" in report["missing_sources"]


def test_same_size_edit_updates_fingerprint_and_coverage(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    commands = tmp_path / "commands"
    note = root / "nested" / "guide.md"
    _write(note, "Deploy changes.")
    _write(commands / "deploy.py", "raise RuntimeError('never execute the command')")
    args = [str(root), str(note.parent)], [str(commands)], str(tmp_path / "output")
    first = build_teacher_pack(*args)
    doc = json.loads(first.recipes_path.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(doc["generated_at"]).utcoffset() == timedelta(0)
    assert doc["recipes"][0]["required_blocks"] == [str(note)]
    _write(note, "Delete changes.")
    after = build_teacher_pack(*args)
    assert after.source_fingerprint != first.source_fingerprint
    report = json.loads(after.validation_path.read_text(encoding="utf-8"))
    assert report["missing_sources"] == ["deploy"]
    assert report["source_fingerprint"] == after.source_fingerprint


def test_source_links_and_duplicate_roots(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    commands = tmp_path / "commands"
    _write(commands / "build.py", "")
    _write(root / "Reference Note.md", "Supporting material")
    _write(
        root / "Home.md",
        "\ufeff---\ntags: [build]\n---\n"
        "[guide](Reference%20Note.md#intro) [[Reference Note#intro|here]]\n"
        '[title](<Reference Note.md> "Overview") [email](mailto:example@example.org)\n'
        "[remote](https://example.org) [self](#intro) [absent](unknown.md#part)\n"
        "[[Unknown Page|unfinished]]",
    )
    result = build_teacher_pack([str(root), str(root)], [str(commands)], str(tmp_path / "out"))
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))
    assert report["summary"] == {
        "missing_source_count": 0,
        "stale_ref_count": 2,
        "token_budget_warning_count": 0,
    }
    assert sorted(r["ref"].split(" -> ")[1] for r in report["stale_refs"]) == [
        "Unknown Page.md",
        "unknown.md",
    ]


def test_five_distinct_sources_keep_root_precedence(tmp_path: Path) -> None:
    commands = tmp_path / "commands"
    _write(commands / "plan.py", "")
    _write(commands / "__init__.py", "")
    (commands / "directory.py").mkdir()
    roots = [tmp_path / "z", tmp_path / "a"]
    files = [r / f"{n}.md" for r in roots for n in range(3)]
    for file in reversed(files):
        _write(file, "plan new changes.")
    result = build_teacher_pack(
        [str(r) for r in roots], [str(commands)], str(tmp_path / "out"), default_budget=1
    )
    doc = json.loads(result.recipes_path.read_text(encoding="utf-8"))
    assert len(doc["recipes"]) == 1
    assert doc["recipes"][0]["required_blocks"] == list(map(str, files[:2]))
    assert doc["recipes"][0]["optional_blocks"] == list(map(str, files[2:5]))
    assert doc["recipes"][0]["token_budget"]["status"] == "warning"
    assert (
        json.loads(result.validation_path.read_text(encoding="utf-8"))["summary"][
            "token_budget_warning_count"
        ]
        == 1
    )


def test_script_checks_active_profile_and_explicit_paths(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "generate_teacher_recipes.py"
    home = tmp_path / "profile one"
    env = dict(os.environ, TOKENPAK_HOME=str(home), PYTHONIOENCODING="utf-8")
    env["PYTHONPATH"] = str(script.parents[1])
    _write(home / "vault" / "readme.md", "deploy")
    _write(home / "commands" / "deploy.py", "raise RuntimeError('unexpected command execution')")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=45,
        )

    good = run("--strict")
    assert good.returncode == 0, good.stderr
    assert (home / "teacher-output" / "v1" / "intent_recipes.json").exists()
    outside = tmp_path / "different-reports"
    args = ["--source-root", str(tmp_path / "different-notes"), "--output-root", str(outside)]
    assert run(*args).returncode == 0
    missing = run(*args, "--strict")
    assert missing.returncode == 1, missing.stderr
    assert "Missing sources 1" in missing.stdout
    assert (outside / "v1" / "validation_report.json").exists()
    empty = run("--command-root", str(tmp_path / "none"), "--strict")
    assert empty.returncode == 1
    assert "Generated 0 recipes" in empty.stdout
