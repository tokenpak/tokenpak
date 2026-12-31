"""Changed Python statements are covered and strict typing can only improve."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from scripts.ci import patch_checks as gates

NAME = "tokenpak/module.py"
RANGE = ("a" * 40, "b" * 40)
EXISTING = (NAME, 2, "return-value", "Incorrect result")


def test_only_distributed_python_is_measured(monkeypatch):
    def diff(*args):
        assert args[0] == "diff" and "--no-renames" in args
        assert args[-3:-1] == ("HEAD", "--")
        if "--name-only" in args:
            return (
                NAME + "\0tokenpak/x/tests/a.py\0tokenpak/tests/b.py\0tokenpak/x.csv\0"
            ).encode()
        assert args[-1] == NAME and "--unified=0" in args
        return (
            b"@@ -1 +1 @@\n-previous\n+replacement\n@@ -3 +4,2 @@ fn\n+a\n+b\n@@ -8 +8,0 @@\n-old\n"
        )

    monkeypatch.setattr(gates, "git", diff)
    assert gates.changed_lines(RANGE[0]) == {NAME: {1, 4, 5}}


def test_coverage_requires_every_measured_change(tmp_path):
    report = tmp_path / "report.json"
    data = {
        "executed_lines": [2, 4],
        "missing_lines": [7],
        "excluded_lines": [8],
        "summary": {"num_statements": 3},
    }

    def write():
        report.write_text(json.dumps({"files": {NAME: data}}))

    write()
    assert gates.check_coverage({NAME: {1, 2, 3, 4}}, report)
    assert not gates.check_coverage({NAME: {2, 7}}, report)
    assert not gates.check_coverage({NAME: {8}}, report)
    windows = NAME.replace("/", "\\")
    report.write_text(json.dumps({"files": {windows: data}}))
    assert gates.check_coverage({NAME: {2}}, report)
    assert not gates.check_coverage({NAME: {7}}, report)
    report.write_text(json.dumps({"files": {windows: data, NAME: data}}))
    with pytest.raises(ValueError, match="Ambiguous"):
        gates.check_coverage({NAME: {2}}, report)
    write()
    with pytest.raises(KeyError):
        gates.check_coverage({"tokenpak/unknown.py": {2}}, report)
    data["missing_lines"] = [2]
    write()
    with pytest.raises(ValueError):
        gates.check_coverage({NAME: {2}}, report)


def test_line_shifts_are_fine_but_an_error_on_a_changed_line_is_blocking():
    moved = (NAME, 3, *EXISTING[2:])
    assert gates.check_types({NAME: {1}}, [EXISTING], [moved])
    assert not gates.check_types({NAME: {3}}, [EXISTING], [moved])
    assert not gates.check_types({}, [EXISTING], [moved, moved])
    assert not gates.check_types({}, [EXISTING], [("tokenpak/other.py", *EXISTING[1:])])
    assert not gates.check_types({}, [EXISTING], [(NAME, 2, "arg-type", "Different")])
    assert gates.check_types({}, [EXISTING], [])


@pytest.mark.parametrize("status,has_error", [(0, True), (1, False), (2, True), (2, False)])
def test_an_incomplete_checker_is_not_a_clean_baseline(monkeypatch, tmp_path, status, has_error):
    def command(args, **opts):
        assert "--strict" in args and "--config-file=" in args and "--output=json" in args
        assert opts["timeout"] and opts["capture_output"] and opts["cwd"] == tmp_path
        diagnostic = json.dumps(
            dict(zip(("file", "line", "code", "message"), EXISTING), severity="error")
        ).encode()
        return subprocess.CompletedProcess(args, status, diagnostic if has_error else b"")

    monkeypatch.setattr(gates.subprocess, "run", command)
    with pytest.raises(ValueError):
        gates.diagnostics(tmp_path)


def test_grade_only_the_declared_merge(monkeypatch, tmp_path):
    event = tmp_path / "event"
    event.write_text(
        json.dumps({"pull_request": dict(zip(("base", "head"), [{"sha": n} for n in RANGE]))})
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(gates, "git", lambda *_: " ".join(RANGE).encode())
    assert gates.parents() == RANGE
    monkeypatch.setattr(gates, "git", lambda *_: RANGE[1].encode())
    monkeypatch.setattr(sys, "argv", ["check", "coverage"])
    assert gates.main() == 1


def test_broken_report_holds_the_gate(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gates, "parents", lambda: RANGE)
    monkeypatch.setattr(gates, "changed_lines", lambda *_: {NAME: {1}})
    monkeypatch.setattr(sys, "argv", ["check", "coverage"])
    for value in (None, "{", "{}", '{"files": {}}'):
        if value:
            (tmp_path / "coverage-combined.json").write_text(value)
        assert gates.main() == 1
