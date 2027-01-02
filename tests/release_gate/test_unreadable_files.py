# SPDX-License-Identifier: Apache-2.0
"""A scan names each file that it cannot read, so that nobody takes it for a clean file."""

import pytest

from scripts.release_gate import check_release_leaks as leaks
from scripts.release_gate import public_safety_scan as safety

UNREADABLE = {
    "bad byte at the start": b"\xff text\n",
    "bad byte after the first block": b"x" * 5000 + b"\xff\n",
    "zero byte after the first block": b"x" * 5000 + b"\0\n",
    "short last character": b"text \xe2",
}
READABLE = {
    "empty file": b"",
    "long character at the end of the first block": b"#" * 4095 + "\u2500\n".encode(),
}
COLLECTORS = {
    "leaks, tree": lambda root: leaks.collect_tree(str(root)),
    "safety, tree": lambda root: safety.collect_tree(str(root)),
    "safety, tracked": lambda root: safety.collect_git_tracked(str(root)),
    "safety, paths": lambda root: safety.collect_paths(str(root), ["tokenpak/notes.md"]),
}


def _collect(collector, tmp_path, monkeypatch, capsys, name: str, content: bytes):
    (tmp_path / "tokenpak").mkdir()
    (tmp_path / "tokenpak" / name).write_bytes(content)
    listed = f"tokenpak/{name}\0".encode()
    monkeypatch.setattr(safety.subprocess, "check_output", lambda *a, text=False, **k: (
        str(tmp_path) if text else listed
    ))  # fmt: skip
    return COLLECTORS[collector](tmp_path), capsys.readouterr().out


@pytest.mark.parametrize("collector", COLLECTORS)
@pytest.mark.parametrize("case", UNREADABLE)
def test_an_unreadable_file_is_named(tmp_path, monkeypatch, capsys, collector, case) -> None:
    files, output = _collect(collector, tmp_path, monkeypatch, capsys, "notes.md", UNREADABLE[case])
    assert files == []
    assert output.count("::warning file=tokenpak/notes.md::Not scanned") == 1


@pytest.mark.parametrize("collector", COLLECTORS)
@pytest.mark.parametrize("case", READABLE)
def test_a_readable_file_is_scanned(tmp_path, monkeypatch, capsys, collector, case) -> None:
    files, output = _collect(collector, tmp_path, monkeypatch, capsys, "notes.md", READABLE[case])
    assert [file.relpath for file in files] == ["tokenpak/notes.md"]
    assert output == ""


@pytest.mark.parametrize("scanner", [leaks, safety])
def test_a_file_that_changes_before_the_scan_is_named(tmp_path, capsys, scanner) -> None:
    (tmp_path / "notes.md").write_text("text\n")
    files = scanner.collect_tree(str(tmp_path))
    (tmp_path / "notes.md").write_bytes(b"text \xff\n")
    assert scanner.scan_files(files) == []
    assert "::warning file=notes.md::Not scanned" in capsys.readouterr().out


@pytest.mark.parametrize("collector", COLLECTORS)
def test_the_name_of_an_unreadable_file_hides_a_private_term(
    tmp_path, monkeypatch, capsys, collector
) -> None:
    monkeypatch.setenv("PRIVATE_TERMS", "host: notes\n")
    _, output = _collect(collector, tmp_path, monkeypatch, capsys, "notes.md", b"\xff")
    assert "::warning file=tokenpak/*****.md::Not scanned" in output
    assert "notes" not in output


@pytest.mark.parametrize("scanner", [leaks, safety])
def test_the_name_of_a_changed_file_hides_a_private_term(
    tmp_path, monkeypatch, capsys, scanner
) -> None:
    monkeypatch.setenv("PRIVATE_TERMS", "host: notes\n")
    (tmp_path / "notes.md").write_text("text\n")
    files = scanner.collect_tree(str(tmp_path))
    (tmp_path / "notes.md").write_bytes(b"\xff")
    scanner.scan_files(files)
    output = capsys.readouterr().out
    assert "::warning file=*****.md::Not scanned" in output
    assert "notes" not in output


def test_a_file_that_goes_away_before_the_scan_is_not_silent(tmp_path, capsys) -> None:
    (tmp_path / "notes.md").write_text("text\n")
    files = safety.collect_tree(str(tmp_path))
    (tmp_path / "notes.md").unlink()
    assert safety.scan_files(files) == []
    assert "::warning file=notes.md::Not scanned" in capsys.readouterr().out
    with pytest.raises(FileNotFoundError):
        leaks.scan_files([leaks.ScanFile("notes.md", str(tmp_path / "notes.md"))])


@pytest.mark.parametrize("collector", ["leaks, tree", "safety, tree", "safety, tracked"])
def test_an_image_gives_no_warning(tmp_path, monkeypatch, capsys, collector) -> None:
    assert _collect(collector, tmp_path, monkeypatch, capsys, "logo.png", b"\xff\0") == ([], "")
