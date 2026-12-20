"""Offline prompt workflows, including real pipes and legacy Windows consoles."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from tokenpak.cli.commands.compress_cmd import compress
from tokenpak.cli.commands.optimize_prompt import analyze


def _run(home, *args, stdin=b""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_PORT="1",
        PYTHONIOENCODING="cp1252:strict",
        TOKENPAK_NONINTERACTIVE="1",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=30,
    )
    assert b"Traceback" not in result.stderr, result.stderr
    return result


def test_raw_provider_request_roundtrip(tmp_path):
    request = {
        "model": "example",
        "system": 'Quote: "\\"  \n  café, 東京.',
        "tools": [{"name": "one", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
            {"role": "tool", "tool_call_id": "1", "content": "same"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "2"}]},
            {"role": "tool", "tool_call_id": "2", "content": "same"},
        ],
    }
    source = json.dumps(request, ensure_ascii=False, indent=4).encode()
    result = _run(tmp_path, "compress", "--raw", stdin=source)
    assert result.returncode == 0 and result.stderr == b""
    assert result.stdout == json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(result.stdout) < len(source)
    report = json.loads(_run(tmp_path, "compress", "--json", stdin=source).stdout)
    assert report["compressed"].encode() == result.stdout
    assert report["dedup_turns_removed"] == 0


def test_exact_messages_only():
    original = {"role": "user", "content": "Verify device connections. " * 20 + "enable"}
    near = dict(original, content=original["content"][:-6] + "disable")
    assert json.loads(compress(json.dumps([original, original, near])).compressed) == [
        original,
        original,
        near,
    ]
    report = compress(json.dumps([original, original, near]), lossy=True)
    assert report.dedup_turns_removed == 1
    assert json.loads(report.compressed) == [original, near]
    for data in (
        [dict(original, name="a"), dict(original, name="b")],
        [
            {"role": "user", "content": [{"type": "image", "source": "a"}]},
            {"role": "user", "content": [{"type": "image", "source": "b"}]},
        ],
        {"messages": [original, original], "model": "one"},
        [],
        {},
    ):
        report = compress(json.dumps(data), lossy=True)
        assert json.loads(report.compressed) == data
        assert report.dedup_turns_removed == 0


@pytest.mark.parametrize(
    "raw",
    [
        '{"x":1.000000000000000001}',
        '{"x":1,"x":2}',
        r'{"x":"\ud800"}',
        r'[{"role":"user","content":"\ud800"},{"role":"user","content":"?"}]',
        '{"x": NaN }',
        '{"x":1}\n{"x":2}',
        '{"x":',
        "[]",
        '["a b",2]',
    ],
)
def test_already_compact_and_ambiguous_json_is_preserved(raw):
    assert compress(raw).compressed == compress(raw, lossy=True).compressed == raw


def test_long_strings_and_mixed_line_endings():
    content = "a" * 500_000 + ' "quoted text" '
    assert json.loads(compress(json.dumps({"content": content})).compressed)["content"] == content
    text = " " * 100_000 + "example  \r\n \r\n\n\r\nnext\t"
    report = analyze(text, strategy="conservative")
    assert report.est_chars_saved == len("   \n\r\n\t")
    assert [f.count for f in report.findings] == [3, 1]


@pytest.mark.parametrize("command", ["preview", "compress", "optimize"])
def test_failed_read_is_json_and_success_is_console_safe(tmp_path, command):
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\xff\x80")
    for path in [bad, tmp_path, tmp_path / "absent"]:
        result = _run(tmp_path, command, "--file", str(path), "--json")
        assert result.returncode != 0
        assert json.loads(result.stdout)["state"] == "error"
    result = _run(tmp_path, command, stdin="Please note that 東京 is here.  \n".encode())
    assert result.returncode == 0 and result.stdout


@pytest.mark.parametrize("command", ["demo", "version"])
def test_first_run_legacy_console(tmp_path, command):
    result = _run(tmp_path, command)
    assert result.returncode == 0 and b"TokenPak" in result.stdout


@pytest.mark.parametrize("command", ["stats", "home explain", "demo --list", "integrate"])
def test_plain_output_is_readable_on_legacy_stdout(tmp_path, command):
    result = _run(tmp_path, *command.split())
    assert result.returncode == 0 and result.stdout
    assert b"\\u2500" not in result.stdout


def test_console_fallback_is_scoped_to_human_output(monkeypatch):
    import io

    from tokenpak.cli._ui import console_output

    buffer = io.BytesIO()
    out = io.TextIOWrapper(buffer, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    with console_output(machine=True):
        assert out.errors == "strict"
    with pytest.raises(SystemExit), console_output(machine=False):
        print("café ── 東京", end="")
        raise SystemExit(1)
    assert out.errors == "strict"
    assert buffer.getvalue().decode("cp1252") == "café -- \\u6771\\u4eac"


def test_preview_jsonl_unicode_boundaries(tmp_path):
    data = [
        {"role": "user", "content": "one\u2028two"},
        {"role": "assistant", "content": "three\u0085four"},
    ]
    path = tmp_path / "export.jsonl"
    path.write_bytes(
        ("\r\n".join(json.dumps(m, ensure_ascii=False) for m in data)).encode("utf-8-sig")
    )
    result = _run(tmp_path, "preview", "--file", str(path), "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout)["provenance"]["turns"] == 2


def test_optimize_selects_strategy_and_estimates_nonoverlapping_changes(tmp_path):
    text = (
        "Please note that this description contains four extremely lengthy recurring phrases.   \n"
        * 2
    )
    conservative = analyze(text, strategy="conservative")
    assert {f.kind for f in conservative.findings} == {"whitespace"}
    balanced = analyze(text)
    assert {f.kind for f in balanced.findings} == {"whitespace", "verbose"}
    aggressive = analyze(text, strategy="aggressive")
    assert any(f.kind == "repeated_phrase" for f in aggressive.findings)
    for sample in (text * 100, "unnecessarily repetitive workflow instructions " * 500, "\n" * 100):
        report = analyze(sample)
        assert 0 <= report.est_pct_saved <= 100
        assert report.est_chars_saved <= len(sample)
        assert report.est_tokens_saved <= report.original_tokens
    result = _run(
        tmp_path, "optimize", "--strategy", "aggressive", "--show-diff", stdin=text.encode()
    )
    assert b"aggressive" in result.stdout and b" -> " in result.stdout
    parsed = json.loads(
        _run(tmp_path, "optimize", "--strategy", "aggressive", "--json", stdin=text.encode()).stdout
    )
    assert parsed["est_tokens_after"] == aggressive.original_tokens - aggressive.est_tokens_saved


def test_http_optimize_estimate_matches_cli():
    from tokenpak.proxy.app_endpoints import _handle_optimize

    text = "Please note that this description contains several repeated instructions. " * 100
    handler = Mock(headers={})
    _handle_optimize(handler, {"text": text})
    handler.send_response.assert_called_once_with(200)
    response = json.loads(handler.wfile.write.call_args.args[0])
    assert response == analyze(text, source="<http>").to_dict()
    assert 0 <= response["est_pct_saved"] <= 100
