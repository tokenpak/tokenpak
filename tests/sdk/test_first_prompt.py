# SPDX-License-Identifier: Apache-2.0
"""The no-argument example and a real project share a compiler and a receipt."""

import json
import sys

import pytest

from tokenpak.core import tokens
from tokenpak.sdk import __main__ as cli
from tokenpak.sdk._coding_demo import TASK, sample


def invoke(monkeypatch, capsysbinary, *argv):
    monkeypatch.setattr(sys, "argv", ["tokenpak.sdk", *argv])
    cli._main()
    out, err = capsysbinary.readouterr()
    assert not err
    return out.decode("utf-8")


@pytest.mark.parametrize(
    ("options", "before", "after"), [((), 727, 134), (("--short-log",), 117, 117)]
)
def test_first_prompt(monkeypatch, capsysbinary, tmp_path, options, before, after):
    monkeypatch.chdir(tmp_path)

    def forbidden(*args):
        pytest.fail("Sample touched a project file or loaded vocabulary data")

    with monkeypatch.context() as context:
        context.setattr(tokens, "_get_encoder", forbidden)
        context.setattr(cli, "_read", forbidden)
        plain = invoke(context, capsysbinary, *options)
        full = json.loads(invoke(context, capsysbinary, "--demo", *options, "--json"))
        report = json.loads(invoke(context, capsysbinary, "--demo", *options, "--report-only"))
    assert list(tmp_path.iterdir()) == []
    # Runtime depends on the machine and changes across invocations.
    for receipt in (report, full["report"]):
        assert receipt["summary"].pop("compile_time_ms") >= 0
    assert report == full["report"]
    assert TASK not in json.dumps(report)
    assert report["tokenizer"] == "character estimate"
    assert report["workflow"]["input_tokens"] == before
    assert report["workflow"]["output_tokens"] == after
    assert report["workflow"]["selection_tokens_saved"] == 0
    assert f"{before} -> {after} tokens" in plain
    assert f"Log folding saved {before - after} tokens" in plain
    assert full["text"].strip() in plain
    assert "AssertionError: expected 0, got None" in full["text"]
    assert ("×40" in plain) == (not options)

    files = sample(bool(options))
    for name, data in files.items():
        (tmp_path / name).write_bytes(data.encode())
    real = invoke(
        monkeypatch,
        capsysbinary,
        "--task",
        TASK,
        "--keep",
        "cart.py",
        "--keep",
        "test_cart.py",
        "--log",
        next(key for key in files if key.endswith(".log")),
        "--include",
        "notes.md",
        "--budget",
        "512",
        "--reserve",
        "192",
        "--tokenizer",
        "estimate",
        "--json",
    )
    project = json.loads(real)
    assert project["report"]["summary"].pop("compile_time_ms") >= 0
    assert project == full


@pytest.mark.parametrize(
    "args",
    [
        ["--keep", "cart.py"],
        ["--demo", "--log", "-"],
        ["--short-log", "--task", "apply"],
        ["--demo", "--budget", "512"],
        ["--demo", "--report-only", "--json"],
        ["--report-only"],
        ["--demo", "--tokenizer", "auto"],
    ],
)
def test_no_implicit_demo_with_project_options(monkeypatch, capsysbinary, args):
    monkeypatch.setattr(sys, "argv", ["tokenpak.sdk", *args])
    with pytest.raises(SystemExit) as error:
        cli._main()
    assert error.value.code == 2
    out, err = capsysbinary.readouterr()
    assert not out and b"error:" in err
