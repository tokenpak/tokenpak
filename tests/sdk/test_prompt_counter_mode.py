# SPDX-License-Identifier: Apache-2.0
"""A local prompt can use a disclosed estimate without touching vocabulary data."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.core import tokens
from tokenpak.sdk.__main__ import _main


def _call(monkeypatch, *args, data=b""):
    monkeypatch.setattr(sys, "argv", ["tokenpak.sdk", "--task", "Check the cart", *args])
    pipe = io.TextIOWrapper(io.BytesIO(data), encoding="utf8")
    monkeypatch.setattr(sys, "stdin", pipe)
    _main()


def test_import_does_not_load_vocabulary():
    source = Path(__file__).resolve().parents[2]
    snippet = """
import sys, types
def unexpected(*args, **kwargs):
    raise AssertionError("Tried to load vocabulary during import")
fake = types.ModuleType("tiktoken")
fake.encoding_for_model = fake.get_encoding = unexpected
sys.modules["tiktoken"] = fake
from tokenpak import ContextPack, PackBlock
assert ContextPack and PackBlock
"""
    subprocess.run(
        [sys.executable, "-B", "-c", snippet],
        cwd=source,
        check=True,
        timeout=30,
    )


def test_explicit_estimate_handles_log_and_pipe(monkeypatch, capsysbinary):
    def forbidden():
        pytest.fail("Estimate mode tried to load a tokenizer")

    monkeypatch.setattr(tokens, "_get_encoder", forbidden)
    _call(
        monkeypatch,
        "--tokenizer",
        "estimate",
        "--log",
        "-",
        "--json",
        data=b"INFO same line\n" * 100 + b"ERROR cart failed\n",
    )
    out, err = capsysbinary.readouterr()
    result = json.loads(out)
    assert not err
    assert result["report"]["tokenizer"] == "character estimate"
    assert "ERROR cart failed" in result["text"]
    assert result["report"]["workflow"]["tokens_saved"] > 0
    assert not tokens._estimate_prompt.get()


@pytest.mark.parametrize("mode", ["auto", "cl100k_base"])
def test_cold_vocabulary_failure_before_read(monkeypatch, capsysbinary, mode):
    def unavailable():
        raise OSError("offline test detail")

    monkeypatch.setattr(tokens, "_get_encoder", unavailable)
    with pytest.raises(SystemExit) as exc:
        _call(monkeypatch, "--tokenizer", mode, "--keep", "-", data=b"input remains")
    out, err = capsysbinary.readouterr()
    assert exc.value.code == 2 and not out
    assert b"--tokenizer estimate" in err and b"offline test detail" not in err
    assert sys.stdin.buffer.read() == b"input remains"
    assert not tokens._estimate_prompt.get()


def test_require_tokenizer_when_missing(monkeypatch, capsysbinary):
    monkeypatch.setattr(tokens, "_get_encoder", lambda: None)
    with pytest.raises(SystemExit) as exc:
        _call(monkeypatch, "--tokenizer", "cl100k_base")
    out, err = capsysbinary.readouterr()
    assert exc.value.code == 2 and not out and b"tokenpak[tokens]" in err
    _call(monkeypatch, "--report-only")
    assert json.loads(capsysbinary.readouterr().out)["tokenizer"] == "character estimate"


def test_estimate_resets_after_refusal_and_exact_retry(monkeypatch, capsysbinary):
    class Counter:
        def encode(self, text):
            return list(text)

    monkeypatch.setattr(tokens, "_get_encoder", Counter)
    with pytest.raises(SystemExit) as exc:
        _call(monkeypatch, "--tokenizer", "estimate", "--budget", "1")
    assert exc.value.code == 2 and not capsysbinary.readouterr().out
    assert not tokens._estimate_prompt.get()
    _call(monkeypatch, "--tokenizer", "cl100k_base", "--report-only")
    exact = json.loads(capsysbinary.readouterr().out)
    assert exact["tokenizer"] == "tiktoken:cl100k_base"
    assert exact["workflow"]["output_tokens"] == len("Check the cart")


def test_explicit_estimates_never_poison_shared_token_counts(monkeypatch):
    class Counter:
        def encode(self, text):
            return list(text)

    monkeypatch.setattr(tokens, "_get_encoder", Counter)
    key = tokens._estimate_prompt.set(True)
    try:
        assert tokens._count_ordinary("abcdefgh") == 2
        assert tokens.count_tokens_uncached("abcdefgh") == 8
        from tokenpak.compression._token_budget import truncate

        assert truncate("abcdefgh", 1) == ("abcd", 1)
    finally:
        tokens._estimate_prompt.reset(key)
    assert tokens._count_ordinary("abcdefgh") == 8


def test_library_estimate_and_prompt_helper(monkeypatch):
    from tokenpak import ContextPack, PackBlock, pack_prompt

    def denied():
        pytest.fail("Tried to load a vocabulary")

    monkeypatch.setattr(tokens, "_get_encoder", denied)
    task = "Test cart"
    pack = ContextPack(budget=6).add(PackBlock("x", "text", task, priority="critical"))
    result = pack.compile(strict=True, tokenizer="estimate")
    assert result.text == task and result.report.output_tokens == 2
    assert result.tokenizer == "character estimate"
    assert set(result.to_json()) == {"text", "report"}
    assert pack_prompt(system=task, strict=True, tokenizer="estimate", budget=6) == task
    with pytest.raises(ValueError, match="critical"):
        pack_prompt(system=task, strict=True, tokenizer="estimate", budget=1)
    assert not tokens._estimate_prompt.get()


def test_library_exact_and_estimate_in_sequence(monkeypatch):
    from tokenpak import ContextPack, PackBlock

    class Counter:
        def encode(self, text):
            return list(text)

    monkeypatch.setattr(tokens, "_get_encoder", Counter)
    pack = ContextPack(budget=30).add(PackBlock("x", "text", "12345678"))
    before = pack.compile(strict=True, tokenizer="cl100k_base")
    estimate = pack.compile(strict=True, tokenizer="estimate")
    after = pack.compile(strict=True)
    assert before.tokenizer == after.tokenizer == "tiktoken:cl100k_base"
    assert before.report.output_tokens == after.report.output_tokens == 8
    assert estimate.report.output_tokens == 2


@pytest.mark.parametrize("mode", [None, ["estimate"], "cl100k", True])
def test_invalid_mode_never_changes_global_policy(mode):
    from tokenpak import ContextPack

    with pytest.raises(ValueError, match="tokenizer"):
        ContextPack().compile(strict=True, tokenizer=mode)
    assert not tokens._estimate_prompt.get()


def test_strict_override_required_and_import_failure_explained(monkeypatch):
    from tokenpak import ContextPack, pack_prompt

    monkeypatch.setattr(tokens, "_get_encoder", lambda: None)
    with pytest.raises(ValueError, match="strict=True"):
        ContextPack().compile(tokenizer="estimate")
    with pytest.raises(ValueError, match="strict=True"):
        pack_prompt(system="x", tokenizer="estimate")
    with pytest.raises(ValueError, match="tokenpak"):
        ContextPack().compile(strict=True, tokenizer="cl100k_base")
    assert not tokens._estimate_prompt.get()


def test_estimator_is_local_to_calling_context(monkeypatch):
    import contextvars

    monkeypatch.setattr(tokens, "_get_encoder", lambda: object())
    with tokens._prompt_counting("estimate"):
        assert tokens.tokenizer_name() is None
        assert contextvars.Context().run(tokens.tokenizer_name) == "tiktoken:cl100k_base"
        with tokens._prompt_counting("cl100k_base"):
            assert tokens.tokenizer_name() == "tiktoken:cl100k_base"
        assert tokens.tokenizer_name() is None
    assert tokens.tokenizer_name() == "tiktoken:cl100k_base"
