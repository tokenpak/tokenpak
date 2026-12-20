# SPDX-License-Identifier: Apache-2.0
"""``tokenpak compress`` loses nothing, unless the user asks for it with ``--lossy``."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import pytest

from tokenpak.cli.commands.compress_cmd import CompressReport, compress, run_compress

PYTHON = (
    '"""Deploy."""\n\n'
    + "".join(
        f"def step_{n}(path, *, retries=3):\n"
        f'    """Step {n}. This text is long, so a summary cuts it after its first sentence."""\n'
        f"    if not path:\n        raise ValueError('step {n} needs a path')\n"
        f"    return path, retries\n\n\n"
        for n in range(60)
    )
    + "# Do NOT deploy on Friday.\n"
)
STEPS = "".join(f"      - name: Step {n}\n        run: make step-{n}\n" for n in range(120))
TEXTS = {
    "python": PYTHON,
    "typescript": "export const a = (x: number): number => {\n\n\n  return x * 2;\n};\n" * 90,
    "yaml": f"---\nname: CI\non: [push]\njobs:\n  test:\n    steps:\n{STEPS}",
    "toml": 'title = "x"\n\n\n[tool.one]\nvalue = 1\n' * 120,
    "toml that starts with a table": "[tool.one]\nvalue = 1\n" * 200,
    "sql": "-- Keep this.\nSELECT *\nFROM requests\nWHERE id = 1;\n\n\n" * 90,
    "diff": "--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n context \n-old  \n+new\n" * 90,
    "markdown": "# Title\n\n- one  \n- two\n\n\n\n1. first\n\n> quote\n\n\tcode\n" * 90,
    "a link first": "[link](https://example.com) and more text. Second sentence.\n" * 90,
    "shell": '#!/bin/sh\nset -eu\nrm -f "$1"  # comment\n\n\n' * 120,
    "prose": "One long line. " * 500,
    "windows": "one\r\n\r\n\r\ntwo \r\n" * 400,
    "mixed line ends": "one\r\ntwo\nthree\rfour\x0bfive\u2028six\n" * 200,
    "byte order mark": "\ufeffname,value\n" + "a,1\n" * 1200,
    "no end of line": "x\n" * 3000 + "end",
    "json lines": '{"a": 1}\n{"a": 2}\n' * 300,
    "cut json": '{"a": [1, 2,\n' + "  3,\n" * 1200,
    "json with a comment": '{\n  // note\n  "a": 1\n}\n' * 200,
}


def start(tmp_path, *options, data: bytes):
    path = tmp_path / "input file.txt"
    path.write_bytes(data)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / ".seen_intro").touch()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(TOKENPAK_HOME=str(tmp_path / "home"), TOKENPAK_PORT="1", PYTHONIOENCODING="cp1252")
    command = [sys.executable, "-m", "tokenpak", "compress", "--file", str(path), *options]
    return command, env


def run(tmp_path, *options, data: bytes):
    command, env = start(tmp_path, *options, data=data)
    done = subprocess.run(
        command,
        capture_output=True,
        env=env,
        timeout=60,
    )
    assert b"Traceback" not in done.stderr, done.stderr
    return done


@pytest.mark.parametrize("name", TEXTS)
def test_other_content_stays_as_it_is(name):
    text = TEXTS[name]
    assert len(text) > 4000
    report = compress(text)
    assert report.compressed == text
    assert (report.engine, report.lossless, report.lost_lines) == ("passthrough", True, 0)
    assert report.chars_saved == report.tokens_saved == report.pct_saved == 0
    assert report.note


@pytest.mark.parametrize(
    "name", ["python", "windows", "mixed line ends", "byte order mark", "cut json"]
)
def test_each_byte_comes_back_from_a_file(tmp_path, name):
    data = TEXTS[name].encode()
    done = run(tmp_path, "--raw", data=data)
    assert (done.returncode, done.stdout, done.stderr) == (0, data, b"")
    done = run(tmp_path, "--json", data=data)
    report = json.loads(done.stdout)
    assert report["compressed"].encode() == data
    assert (report["lossless"], report["pct_saved"], report["original_lines"] > 0) == (
        True,
        0,
        True,
    )


def test_json_gets_smaller_without_loss(tmp_path):
    value = {"a": [1, 2.50, None], "text": " two  spaces \n", "ü": {"b": True}}
    data = json.dumps(value, ensure_ascii=False, indent=4).encode()
    for start in (b"", b"\xef\xbb\xbf", b"\n  "):
        done = run(tmp_path, "--raw", data=start + data)
        assert json.loads(done.stdout) == value and done.stderr == b""
        assert done.stdout == json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    assert compress(data.decode()).lossless
    small = compress('{"a":1}')
    assert (small.compressed, small.engine) == ('{"a":1}', "passthrough")


def test_lossy_never_changes_json():
    """Also if it is not complete, because a summary could change what it says."""
    for name in ("json lines", "cut json", "json with a comment"):
        assert compress(TEXTS[name], lossy=True).compressed == TEXTS[name]
    text = json.dumps({"a": ["word " * 50] * 50}, indent=1)
    report = compress(text, lossy=True, target_tokens=5)
    assert (report.compressed, report.lossless) == (compress(text).compressed, True)
    assert report.note == "The result has more than 5 tokens."


def test_an_answer_that_comes_twice_stays(tmp_path):
    """The user says "yes" to two different questions."""
    talk = [
        {"role": role, "content": text}
        for role, text in (
            ("assistant", "Delete the test data?"),
            ("user", "yes"),
            ("assistant", "Delete the real data?"),
            ("user", "yes"),
        )
    ]
    data = json.dumps(talk, indent=2).encode()
    done = run(tmp_path, "--raw", data=data)
    assert json.loads(done.stdout) == talk and done.stderr == b""
    done = run(tmp_path, "--raw", "--lossy", data=data)
    assert json.loads(done.stdout) == [talk[0], *talk[2:]]
    assert done.stderr.startswith(b"compress: not lossless: 1 copy of a later message gone.")
    answer = json.loads(run(tmp_path, "--json", "--lossy", data=data).stdout)
    assert (answer["lossless"], answer["dedup_turns_removed"]) == (False, 1) and answer["note"]
    assert b"Not lossless" in run(tmp_path, "--lossy", data=data).stdout


@pytest.mark.parametrize("text", ["[2026-12-20 10:00:00] started\n" * 900, TEXTS["yaml"]])
def test_lossy_says_when_nothing_changed(tmp_path, text):
    for limit in ([], ["--target-tokens", "9"]):
        done = run(tmp_path, "--lossy", *limit, "--raw", data=text.encode())
        assert done.stdout == text.encode()
        assert done.stderr.startswith(
            (b"compress: It starts like JSON", b"compress: --lossy found")
        )
        assert (b"The result has more than 9 tokens." in done.stderr) == bool(limit)
    assert run(tmp_path, "--raw", data=text.encode()).stderr == b""


def test_a_byte_order_mark_is_no_line():
    text = "hello world\n\n\nline two\n"
    for start in ("", "\ufeff"):
        report = compress(start + text, lossy=True)
        assert (report.original_lines, report.lost_lines) == (2, 0)
        assert report.note == "Only empty lines or spaces are gone."


@pytest.mark.parametrize("option", ["--raw", "--json", "--verbose"])
@pytest.mark.parametrize("text", ["A short line.\n" * 40_000, json.dumps({"a": [1] * 200_000})])
def test_a_reader_can_stop_early(tmp_path, text, option):
    command, env = start(tmp_path, option, data=text.encode())
    with subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        assert len(process.stdout.read(5)) == 5
        process.stdout.close()
        assert process.stderr.read() == b""
        assert process.wait(60) == 0


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="only on Linux")
@pytest.mark.parametrize("option", ["--raw", "--json", "--verbose"])
def test_a_full_disk_is_told(tmp_path, option):
    command, env = start(tmp_path, option, data=b"text")
    with open("/dev/full", "wb") as full:
        done = subprocess.run(command, env=env, stdout=full, stderr=subprocess.PIPE)
    assert done.returncode == 1
    assert done.stderr.startswith(b"compress: the result is not complete: No space left")


def test_the_data_comes_before_the_message(monkeypatch, tmp_path, capsysbinary):
    class Closed:
        def write(self, text):
            raise OSError("closed")

    (tmp_path / "in").write_text("[not json")
    monkeypatch.setattr(sys, "stderr", Closed())
    given = argparse.Namespace(file=str(tmp_path / "in"), raw=True, lossy=True)
    with pytest.raises(OSError, match="closed"):
        run_compress(given)
    assert capsysbinary.readouterr().out == b"[not json"


def test_no_message_goes_into_the_data(monkeypatch, tmp_path, capsysbinary):
    (tmp_path / "in").write_text("[not json")
    monkeypatch.setattr(sys, "stderr", None)
    given = argparse.Namespace(file=str(tmp_path / "in"), raw=True, lossy=True)
    assert run_compress(given) == 0
    assert capsysbinary.readouterr().out == b"[not json"


def test_lossy_says_what_is_lost(tmp_path):
    report = compress(PYTHON, lossy=True)
    assert report.engine == "heuristic" and not report.lossless
    kept = [line.rstrip() for line in report.compressed.splitlines()]
    lines = [line.rstrip() for line in PYTHON.splitlines() if line.strip()]
    assert report.original_lines == len(lines)
    for line in lines[:]:
        if line in kept:
            kept.remove(line)
            lines.remove(line)
    assert report.lost_lines == len(lines) > 60
    told = f"{report.lost_lines:,} of {report.original_lines:,} lines are gone or shorter."
    done = run(tmp_path, "--lossy", data=PYTHON.encode())
    assert told in done.stdout.decode("cp1252") and b"Not lossless" in done.stdout
    done = run(tmp_path, "--lossy", "--raw", data=PYTHON.encode())
    assert done.stdout == report.compressed.encode()
    assert done.stderr.decode().startswith(f"compress: not lossless: {told}")
    done = run(tmp_path, "--lossy", "--json", data=PYTHON.encode())
    answer = json.loads(done.stdout)
    assert (answer["lossless"], answer["lost_lines"]) == (False, report.lost_lines)
    assert told in answer["note"] and answer["compressed"] == report.compressed


def test_the_same_line_twice_counts_twice():
    text = "# A\n" + "The same short line.\n" * 9
    report = compress(text, lossy=True)
    assert report.lost_lines == 9 - report.compressed.count("The same short line.") > 0


def test_lossy_cuts_only_at_the_number_that_the_user_gives(tmp_path):
    text = "".join(f"# Heading {n}\n\nOne short line for {n}.\n\n\n" for n in range(900))
    whole = compress(text, lossy=True)
    assert len(whole.compressed) > 4 * 1000 * 2  # The old limit was 1,000 tokens.
    assert "# Heading 899" in whole.compressed and whole.lost_lines == 0
    assert not whole.lossless  # Empty lines are gone.
    done = run(tmp_path, "--lossy", "--target-tokens", "100", "--json", data=text.encode())
    report = json.loads(done.stdout)
    assert report["compressed_tokens"] <= 101 and report["lost_lines"] > 1700


def test_lossy_without_effect_gives_the_original():
    report = compress("One line.", lossy=True)
    assert (report.compressed, report.lossless) == ("One line.", True)
    assert report.note == "--lossy found nothing to shorten."


@pytest.mark.parametrize(
    "options",
    [
        ["--target-tokens", "5"],
        ["--lossy", "--target-tokens", "0"],
        ["--lossy", "--target-tokens", "-1"],
        ["--lossy", "--target-tokens", "x"],
    ],
)
def test_a_wrong_limit_is_refused(tmp_path, options):
    done = run(tmp_path, *options, data=b"One. Two.\n")
    assert done.returncode != 0 and done.stdout == b"" and b"--target-tokens" in done.stderr


def test_a_preview_says_that_it_is_only_a_part(tmp_path):
    for count, more in (
        (200, None),
        (201, b"1 more line is not shown"),
        (1300, b"1,100 more lines"),
    ):
        data = "".join(f"line {n}\n" for n in range(count)).encode()
        done = run(tmp_path, "--verbose", data=data)
        assert (b"only a preview" in done.stdout) == bool(more)
        assert more is None or more in done.stdout
        assert run(tmp_path, "--raw", data=data).stdout == data


def test_a_report_without_a_text_is_lossless():
    assert CompressReport().lossless


@pytest.mark.parametrize("data", [b"", b" \n\t\n", b"\xef\xbb\xbf", b"\xef\xbb\xbf \n"])
def test_empty_content_is_refused(tmp_path, data):
    done = run(tmp_path, "--raw", data=data)
    assert (done.returncode, done.stdout) == (1, b"") and b"empty input" in done.stderr
