from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tokenpak.compression.teacher import TeacherPackResult, build_teacher_pack


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate_teacher_recipes.py"


def _stale_targets(result: TeacherPackResult) -> list[str]:
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))
    return sorted(r["ref"].split(" -> ", 1)[1] for r in report["stale_refs"])


def _run_script(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(env, PYTHONIOENCODING="utf-8", PYTHONPATH=str(SCRIPT.parents[1]))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
    )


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


def test_script_reads_legacy_teacher_directories_beside_an_empty_home(tmp_path: Path) -> None:
    user = tmp_path / "user"
    (user / ".tpk").mkdir(parents=True)
    legacy = user / ".tokenpak"
    _write(legacy / "vault" / "readme.md", "deploy")
    _write(legacy / "commands" / "deploy.py", "raise RuntimeError('never execute the command')")
    (legacy / "teacher-output").mkdir()
    env = {k: v for k, v in os.environ.items() if k != "TOKENPAK_HOME"}
    env.update(HOME=str(user), USERPROFILE=str(user))

    found = _run_script(env, tmp_path, "--strict")
    assert found.returncode == 0, found.stdout + found.stderr
    assert "Generated 1 recipes" in found.stdout
    assert (legacy / "teacher-output" / "v1" / "intent_recipes.json").exists()
    assert not (user / ".tpk" / "teacher-output").exists()

    # A directory in the active home wins over the legacy one.
    _write(user / ".tpk" / "vault" / "other.md", "nothing relevant")
    active = _run_script(env, tmp_path, "--strict")
    assert active.returncode == 1
    assert "Missing sources 1" in active.stdout

    # A scoped home never reads the default homes.
    scoped = tmp_path / "scoped home"
    closed = _run_script(dict(env, TOKENPAK_HOME=str(scoped)), tmp_path, "--strict")
    assert closed.returncode == 1
    assert "Generated 0 recipes" in closed.stdout
    assert (scoped / "teacher-output" / "v1" / "validation_report.json").exists()


def test_strict_exit_uses_the_summary_of_its_own_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = importlib.util.spec_from_file_location("generate_teacher_recipes", SCRIPT)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    notes, commands, output = tmp_path / "notes", tmp_path / "commands", tmp_path / "out"
    _write(notes / "guide.md", "nothing relevant")
    _write(commands / "deploy.py", "")
    _write(tmp_path / "other" / "guide.md", "deploy")

    def build_then_other_build(**kwargs: Any) -> TeacherPackResult:
        own = build_teacher_pack(**kwargs)
        # A second build into the same output directory finishes first.
        build_teacher_pack([str(tmp_path / "other")], [str(commands)], str(output))
        return own

    monkeypatch.setattr(script, "build_teacher_pack", build_then_other_build)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    argv = ["x", "--source-root", str(notes), "--command-root", str(commands)]
    monkeypatch.setattr(sys, "argv", [*argv, "--output-root", str(output), "--strict"])
    assert script.main() == 1
    assert "Missing sources 1" in capsys.readouterr().out

    result = build_teacher_pack([str(notes)], [str(commands)], str(output))
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))
    assert result.validation_summary == report["summary"]
    assert result.validation_summary["missing_source_count"] == 1


def test_wiki_links_try_the_exact_file_before_the_note_name(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    _write(root / "Release 1.2.md", "changes")
    _write(root / "LICENSE", "terms")
    (root / "Folder").mkdir()
    _write(
        root / "Home.md",
        "[[Release 1.2#Changes|Details]] [[LICENSE]] [[Missing 2.0]] [[Folder]] [[Gone.md]]",
    )
    result = build_teacher_pack([str(root)], [str(tmp_path / "none")], str(tmp_path / "out"))
    assert _stale_targets(result) == ["Folder.md", "Gone.md", "Missing 2.0.md"]


def test_windows_drive_paths_are_checked_as_local_files(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    _write(root / "Present.md", "here")
    links = [
        "[a](C:/teacher-pack-missing/a.md)",
        "[b](<c:\\teacher-pack-missing\\b.md>)",
        "[[D:/teacher-pack-missing/c]]",
        "[mail](mailto:someone@example.org) [web](https://example.org/C:/x.md)",
    ]
    if os.name == "nt":
        links.append(f"[present]({(root / 'Present.md').as_posix()})")
    _write(root / "Home.md", "\n".join(links))
    result = build_teacher_pack([str(root)], [str(tmp_path / "none")], str(tmp_path / "out"))
    assert _stale_targets(result) == [
        "C:/teacher-pack-missing/a.md",
        "D:/teacher-pack-missing/c.md",
        "c:\\teacher-pack-missing\\b.md",
    ]


def test_equivalent_roots_count_each_note_once(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    note = root / "guide.md"
    _write(note, "deploy the release")
    _write(tmp_path / "commands" / "deploy.py", "")
    commands, out = [str(tmp_path / "commands")], str(tmp_path / "out")
    alias = str(root / ".." / "vault")
    single = build_teacher_pack([str(root)], commands, out)
    single_doc = json.loads(single.recipes_path.read_text(encoding="utf-8"))
    both = build_teacher_pack([str(root), alias], commands, out)
    doc = json.loads(both.recipes_path.read_text(encoding="utf-8"))
    assert doc["recipes"][0]["required_blocks"] == [str(note)]
    assert doc["recipes"][0]["token_budget"] == single_doc["recipes"][0]["token_budget"]
    assert both.source_fingerprint == single.source_fingerprint
    reverse = build_teacher_pack([alias, str(root)], commands, out)
    reverse_doc = json.loads(reverse.recipes_path.read_text(encoding="utf-8"))
    assert reverse_doc["recipes"][0]["required_blocks"] == [str(Path(alias) / "guide.md")]


def test_quoted_titles_may_contain_the_other_quote_mark(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    _write(root / "Reference.md", "text")
    _write(
        root / "Home.md",
        '[c](Reference.md "Bob\'s notes") [d](Reference.md \'Say "hi"\') [f](Gone.md "Bob\'s")',
    )
    result = build_teacher_pack([str(root)], [str(tmp_path / "none")], str(tmp_path / "out"))
    assert _stale_targets(result) == ["Gone.md"]


# ---------------------------------------------------------------------------
# Second review: the same result as origin/main where main was right
# ---------------------------------------------------------------------------

# One link per note, with the verdict that origin/main gave and that is correct.
MAIN_LINK_VERDICTS = [
    ("[a](present.md)", False),
    ("[a](sub/../present.md)", False),
    ("[a](Folder)", False),
    ("[a](https://example.org/missing.md)", False),
    ("[a](#intro)", False),
    ("[[LICENSE]]", False),
    ("[[present.md]]", False),
    ("[a](missing.md)", True),
    ("[a](missing.md#part)", True),
    ("[plan](Design%3A%20API.md)", True),
    ('[guide](missing.md "Setup (v2 (draft))")', True),
    ("[guide](<Setup (v2 (draft)).md>)", True),
    ("[a](C:/teacher-pack-missing/a.md)", True),
    ("[[Index]]", True),
    ("[[missing.md]]", True),
    ("[[Missing Note]]", True),
    ("[[Design: API]]", True),
]


def test_links_that_main_checked_correctly_give_the_same_result(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    _write(root / "present.md", "text")
    _write(root / "LICENSE", "terms")
    (root / "Folder").mkdir()
    (root / "Index.md").mkdir()  # a directory, not a note
    (root / "sub").mkdir()
    for number, (link, _) in enumerate(MAIN_LINK_VERDICTS):
        _write(root / f"case{number:02}.md", link)
    result = build_teacher_pack([str(root)], [str(tmp_path / "none")], str(tmp_path / "out"))
    report = json.loads(result.validation_path.read_text(encoding="utf-8"))
    flagged = {Path(r["ref"].split(" -> ", 1)[0]).stem for r in report["stale_refs"]}
    assert {
        link: f"case{number:02}" in flagged for number, (link, _) in enumerate(MAIN_LINK_VERDICTS)
    } == dict(MAIN_LINK_VERDICTS)


@pytest.mark.parametrize("tpk", ["absent", "empty", "files"])
def test_default_folders_give_main_recipes_for_a_1x_layout(tmp_path: Path, tpk: str) -> None:
    """origin/main read ~/.tokenpak. Do the same while ~/.tpk has no such folders."""
    user = tmp_path / "user"
    legacy = user / ".tokenpak"
    _write(legacy / "vault" / "readme.md", "deploy and review")
    _write(legacy / "commands" / "deploy.py", "raise RuntimeError('never execute the command')")
    _write(legacy / "commands" / "review.py", "")
    (legacy / "teacher-output").mkdir()
    if tpk != "absent":
        (user / ".tpk").mkdir()
    if tpk == "files":
        _write(user / ".tpk" / "vault", "a file, not a folder")
        _write(user / ".tpk" / "commands", "a file, not a folder")
    env = {k: v for k, v in os.environ.items() if k != "TOKENPAK_HOME"}
    env.update(HOME=str(user), USERPROFILE=str(user))
    done = _run_script(env, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    got = json.loads(
        (legacy / "teacher-output" / "v1" / "intent_recipes.json").read_text(encoding="utf-8")
    )
    # The main script built from the three ~/.tokenpak folders.
    main = build_teacher_pack(
        [str(legacy / "vault")], [str(legacy / "commands")], str(tmp_path / "main")
    )
    want = json.loads(main.recipes_path.read_text(encoding="utf-8"))
    del got["generated_at"], want["generated_at"]
    assert got == want and len(got["recipes"]) == 2
