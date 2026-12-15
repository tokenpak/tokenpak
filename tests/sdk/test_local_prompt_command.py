# SPDX-License-Identifier: Apache-2.0
"""Consumer-facing local SDK command. No proxy or model required."""

import io
import json
import sys

import pytest

from tokenpak.core.tokens import count_tokens_uncached
from tokenpak.sdk.__main__ import _main


def _run(monkeypatch, capsysbinary, *arguments, data=b""):
    monkeypatch.setattr(sys, "argv", ["tokenpak.sdk", *arguments])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    _main()
    out, err = capsysbinary.readouterr()
    assert not err
    return out


def test_project_files_report_and_plain_output_match(monkeypatch, capsysbinary, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = "def subtotal(xs):\r\n    return sum(xs) or None\r\n"
    (tmp_path / "cart.py").write_bytes(source.encode())
    test = "assert subtotal([]) == 0\n"
    (tmp_path / "test cart.py").write_text(test, encoding="utf-8-sig", newline="")
    (tmp_path / "notes").write_text("old checks\n" * 500, encoding="utf-8")
    (tmp_path / "hint").write_text("Also test refunds", encoding="utf-8")
    logs = b"INFO loaded fixture\n" * 80 + b"ERROR assertion failed"
    arguments = [
        "--task",
        "Fix cart totals. Keep refunds. 🧾",
        "--keep",
        "cart.py",
        "--keep",
        "test cart.py",
        "--log",
        "-",
        "--include",
        "notes",
        "--include",
        "hint",
        "--budget",
        "512",
        "--reserve",
        "256",
    ]
    result = json.loads(_run(monkeypatch, capsysbinary, *arguments, "--json", data=logs))
    prompt = result["text"]
    assert "Fix cart totals. Keep refunds. 🧾" in prompt and source in prompt and test in prompt
    assert "\ufeff" not in prompt and "old checks" not in prompt and "Also test refunds" in prompt
    assert prompt.count("INFO") == 1 and "×80" in prompt and "ERROR assertion failed" in prompt
    assert _run(monkeypatch, capsysbinary, *arguments, data=logs) == prompt.encode()
    report = result["report"]
    assert report["reserve"] == 256
    assert report["summary"]["budget"] == 256
    assert report["summary"]["output_tokens"] == count_tokens_uncached(prompt) <= 256
    assert report["final_order"] == ["task", "keep-1", "keep-2", "log-1", "include-2"]
    assert report["files"][2]["changed"] == ["dedup_repeated_lines"]
    assert report["files"][2]["input_tokens"] > report["files"][2]["output_tokens"]
    assert (tmp_path / "cart.py").read_bytes() == source.encode()


def test_report_omits_source_and_task(monkeypatch, capsysbinary, tmp_path):
    path = tmp_path / "report.txt"
    path.write_text("Project-specific info", encoding="utf-8")
    out = _run(
        monkeypatch, capsysbinary, "--task", "Find a typo", "--keep", str(path), "--report-only"
    )
    report = json.loads(out)
    assert b"Project-specific" not in out and b"Find a typo" not in out
    assert str(tmp_path).encode() not in out
    assert report["files"] == [{"block_id": "keep-1", "source": "report.txt"}]
    assert report["summary"]["budget"] == 4000
    assert report["workflow"]["tokens_saved"] == 0
    assert report["workflow"]["input_tokens"] == report["summary"]["input_tokens"]


def test_raw_pipe_preserves_repeated_lines(monkeypatch, capsysbinary):
    raw = b"INFO value\n" * 16
    out = _run(monkeypatch, capsysbinary, "--task", "Trace the loop", "--keep", "-", data=raw)
    assert out.endswith(raw)


@pytest.mark.parametrize(
    ("args", "data", "message"),
    [
        (["--task", " "], b"", "Describe the task"),
        (["--task", "fix", "--keep", "missing.py"], b"", "not a file"),
        (["--task", "fix", "--budget", "12", "--reserve", "12"], b"", "positive prompt"),
        (["--task", "fix", "--reserve", "-1"], b"", "non-negative"),
        (["--task", "fix", "--keep", "-", "--log", "-"], b"", "only once"),
        (["--task", "fix", "--keep", "-"], b"x\x00y", "NUL"),
        (["--task", "fix", "--keep", "-"], b"\xff", "UTF-8"),
        (
            ["--task", "fix", "--log", "-", "--budget", "3"],
            b"ERROR failed\n" * 100,
            "critical blocks need",
        ),
    ],
)
def test_refuse_invalid_or_incomplete_prompt(
    monkeypatch, capsysbinary, tmp_path, args, data, message
):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as error:
        _run(monkeypatch, capsysbinary, *args, data=data)
    assert error.value.code == 2
    out, err = capsysbinary.readouterr()
    assert not out and message.encode() in err


def test_plain_test_output_does_not_need_a_severity_tag(monkeypatch, capsysbinary):
    data = b"ready for next cart\r\n" * 250 + b"FAIL test_empty_cart\r\nAssertionError: None != 0"
    result = json.loads(
        _run(
            monkeypatch,
            capsysbinary,
            "--task",
            "Fix",
            "--log",
            "-",
            "--budget",
            "120",
            "--json",
            data=data,
        )
    )
    assert result["text"].endswith(
        "ready for next cart (×250)\r\nFAIL test_empty_cart\r\nAssertionError: None != 0"
    )
    detail = result["report"]["files"][0]
    assert not detail["pattern_match"] and detail["changed"] == ["dedup_repeated_lines"]
    assert detail["output_tokens"] < detail["input_tokens"]


@pytest.mark.parametrize(
    "data", [b"\n\n\n", b"one\r\ntwo\r\nthree\r\n", b"INFO a\nINFO b\nINFO a\n"]
)
def test_log_keeps_original_when_there_is_no_saving(monkeypatch, capsysbinary, data):
    result = json.loads(
        _run(monkeypatch, capsysbinary, "--task", "Check", "--log", "-", "--json", data=data)
    )
    assert result["text"].encode().endswith(data)
    detail = result["report"]["files"][0]
    assert detail["changed"] == []
    assert detail["output_tokens"] == detail["input_tokens"]


@pytest.mark.parametrize("optional", [False, True])
def test_report_accounts_for_full_raw_input_without_double_counting(
    monkeypatch, capsysbinary, tmp_path, optional
):
    from tokenpak import ContextPack

    monkeypatch.chdir(tmp_path)
    first = "waiting for fixture\n" * 200 + "FAIL test_empty"
    second = "INFO poll\r\n" * 150 + "ERROR exit 2"
    (tmp_path / "test.py").write_bytes(b"assert cart([]) == 0\n")
    (tmp_path / "run.log").write_bytes(second.encode())
    task = "Fix empty carts 🧾"
    parts = [
        task,
        'File keep-1 "test.py"\nassert cart([]) == 0\n',
        'Log log-1 "stdin"\n' + first,
        'Log log-2 "run.log"\n' + second,
    ]
    args = [
        "--task",
        task,
        "--keep",
        "test.py",
        "--log",
        "-",
        "--log",
        "run.log",
        "--budget",
        "175",
    ]
    if optional:
        notes = "background\n" * 250
        (tmp_path / "notes").write_bytes(notes.encode())
        parts.append('File include-1 "notes"\n' + notes)
        args += ["--include", "notes"]
    joined = ContextPack(budget=175).separator.join(parts)
    result = json.loads(_run(monkeypatch, capsysbinary, *args, "--json", data=first.encode()))
    raw_report = _run(monkeypatch, capsysbinary, *args, "--report-only", data=first.encode())
    assert b"FAIL test_empty" not in raw_report and b"ERROR exit 2" not in raw_report
    whole = result["report"]["workflow"]
    assert whole == json.loads(raw_report)["workflow"]
    assert whole["input_tokens"] == count_tokens_uncached(joined)
    assert whole["output_tokens"] == count_tokens_uncached(result["text"])
    assert whole["after_log_tokens"] == result["report"]["summary"]["input_tokens"]
    assert whole["tokens_saved"] == whole["input_tokens"] - whole["output_tokens"]
    assert whole["tokens_saved"] == whole["log_tokens_saved"] + whole["selection_tokens_saved"]
    assert whole["log_tokens_saved"] > 0
    assert (whole["selection_tokens_saved"] > 0) == optional
    assert whole["savings_percent"] == round(100 * whole["tokens_saved"] / whole["input_tokens"], 1)
