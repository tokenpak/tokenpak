"""Tests for structural checks in the always-on trust baseline."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci import trust_baseline
from scripts.ci.trust_baseline import (
    _TERMS,
    REQUIRED_TOP_LEVEL,
    check_branch_name,
    check_hygiene,
    check_layout,
)


def _valid_tree(root: Path) -> None:
    for name in REQUIRED_TOP_LEVEL:
        path = root / name
        if "." in name and not name.startswith("."):
            path.write_text("ok\n", encoding="utf-8")
        elif name in {".gitignore", "LICENSE"}:
            path.write_text("ok\n", encoding="utf-8")
        else:
            path.mkdir()


def test_valid_public_layout_passes(tmp_path: Path) -> None:
    _valid_tree(tmp_path)
    assert check_layout(tmp_path) == []


def test_forbidden_and_missing_layout_entries_fail(tmp_path: Path) -> None:
    _valid_tree(tmp_path)
    (tmp_path / "portal").mkdir()
    (tmp_path / "README.md").unlink()

    errors = check_layout(tmp_path)

    assert "forbidden top-level path is present: portal" in errors
    assert "required top-level path is missing: README.md" in errors


def test_hygiene_detects_forbidden_filename(tmp_path: Path) -> None:
    path = tmp_path / "notes.bak"
    path.write_text("backup\n", encoding="utf-8")

    assert check_hygiene(tmp_path, ["notes.bak"]) == ["forbidden tracked filename: notes.bak"]


def test_hygiene_detects_apex_schema_url(tmp_path: Path) -> None:
    path = tmp_path / "docs.md"
    path.write_text("https://" + "tokenpak.ai" + "/schemas/example.json\n", encoding="utf-8")

    assert check_hygiene(tmp_path, ["docs.md"]) == ["apex-host schema URL is present: docs.md"]


def test_release_branch_name_is_public_safe() -> None:
    assert check_branch_name("release/v1.18.2") == []


def test_internal_identity_in_branch_is_rejected() -> None:
    private = _TERMS["parse_private_list"]("agent: Zorbot\n")
    for branch in ("feature/foo-zorbot-2026", "Zorbot/bar"):
        assert check_branch_name(branch, private) == ["branch name contains an internal identity"]
    assert check_branch_name("feature/zorbotics", private) == []


@pytest.mark.parametrize(
    ("terms", "code", "warned"),
    [
        ("agent: Zorbot\n", 1, False),
        ("", 0, True),
        ("Zorbot", 1, False),
        ("ticket: ZRB\n", 0, True),  # Nothing for a branch name.
    ],
)
def test_report_says_when_the_private_list_is_not_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terms: str, code: int, warned: bool
) -> None:
    monkeypatch.setenv("PRIVATE_TERMS", terms)
    monkeypatch.setenv("PRIVATE_TERMS_FILE", str(tmp_path / "absent"))
    monkeypatch.setattr(trust_baseline, "changed_files", lambda *_: [])
    monkeypatch.setattr(trust_baseline, "tracked_files", lambda _: [])
    monkeypatch.setattr(trust_baseline, "check_layout", lambda *_: [])
    args = ["--root", str(tmp_path), "--base", "a", "--head", "b", "--branch", "fix/zorbot-1"]
    assert trust_baseline.main(args) == code
    report = json.loads((tmp_path / "trust-baseline.json").read_text(encoding="utf-8"))
    assert bool(report["warnings"]) is warned
    assert "Zorbot" not in str(report["errors"])


@pytest.mark.parametrize("term", ["zorbnode", "zorbnod\u00e9"])  # JSON escapes the last one.
def test_report_hides_a_private_term_in_a_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], term: str
) -> None:
    name = f"docs/AUDIT-{term}.md"
    monkeypatch.setenv("PRIVATE_TERMS", f"host: {term}\n")
    monkeypatch.setattr(trust_baseline, "changed_files", lambda *_: [name])
    monkeypatch.setattr(trust_baseline, "tracked_files", lambda _: [name])
    monkeypatch.setattr(trust_baseline, "check_layout", lambda *_: [])
    assert trust_baseline.main(["--root", str(tmp_path), "--base", "a", "--head", "b"]) == 1
    printed = capsys.readouterr()
    report = (tmp_path / "trust-baseline.json").read_text(encoding="utf-8")
    assert "docs/AUDIT-********.md" in report
    assert "zorbnod" not in printed.out + printed.err + report
    # The next steps scan the files of this list, so it keeps the real name.
    assert (tmp_path / "changed-files.txt").read_text(encoding="utf-8") == f"{name}\0"


def test_numeric_bug_branch_is_not_misclassified_as_internal() -> None:
    assert check_branch_name("fix/http-404") == []
