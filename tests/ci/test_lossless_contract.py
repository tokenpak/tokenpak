"""A fixed independent oracle and real compressor must agree on every case."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from scripts.ci import lossless_replay as replay
from scripts.ci.lossless_spec import cases

ROOT = Path(__file__).resolve().parents[2]


def test_distinct_cases_preserve_lexemes_and_repeated_turns():
    examples = list(cases())
    assert replay.COUNT == len(examples) == len({raw for raw, _ in examples}) == 500
    assert sum(x != y for x, y in examples) == 260
    encoded = json.dumps(examples, separators=(",", ":")).encode("ascii")
    assert (
        sha256(encoded).hexdigest()
        == "15779b5e5efe5309a45effe217bc5bf0f42787232551c0f65911d63201386db7"
    )
    assert all(len(out) <= len(raw) for raw, out in examples)
    assert all(json.loads(out)[0] == json.loads(out)[2] for _, out in examples[6::25])
    assert all("4.200e-012" in out for _, out in examples[12::25])
    assert any(raw.startswith("\ufeff") and raw == out for raw, out in examples)


@pytest.fixture(scope="module")
def observation():
    corpus = json.dumps([raw for raw, _ in cases()]).encode("ascii")
    return replay.observe(ROOT, corpus)


def test_actual_command_implementation_meets_the_specification(observation):
    assert replay.verify(observation, "fixture") > 0


@pytest.mark.parametrize(
    "index,change",
    [
        (0, "dropped duplicate turn"),
        (1, False),
        (1, 1),
        (2, 1),
        (3, 1),
        (4, -1),
        (5, 0),
        (6, 0),
        (7, 0),
        (8, "changes again"),
    ],
)
def test_common_regressions_fail_even_when_both_sides_agree(observation, index, change, capsys):
    result = copy.copy(observation)
    result["rows"] = observation["rows"].copy()
    result["rows"][1] = [*result["rows"][1]]
    result["rows"][1][index] = change
    with pytest.raises(ValueError):
        replay.verify(result, "fixture")
    output = capsys.readouterr().out
    assert "corpus case 1" in output and "dropped duplicate" not in output


def test_short_runs_bad_metrics_and_breakage_fail_closed(monkeypatch, observation):
    for delta in (
        {"rows": []},
        {"rows": observation["rows"][:-1]},
        {"batches": [-1] * 5},
        {"batches": [True] * 5},
    ):
        with pytest.raises(ValueError):
            replay.verify({**observation, **delta}, "fixture")

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("worker", 1)

    monkeypatch.setattr(replay, "observe", timeout)
    monkeypatch.setattr(sys, "argv", ["replay", "base", "candidate"])
    assert replay.main() == 1


def test_uses_separate_environment_and_timeout(monkeypatch):
    monkeypatch.setenv("EXAMPLE_LOCAL_CONFIG", "synthetic")

    def observe_command(args, **opts):
        assert args[1:3] == ["-I", "-B"]
        assert opts["timeout"] == 30 and opts["capture_output"] and opts["check"]
        env = opts["env"]
        assert env["TOKENPAK_HOME"] == env["HOME"] == opts["cwd"]
        assert "EXAMPLE_LOCAL_CONFIG" not in env
        return subprocess.CompletedProcess(args, 0, b"{}")

    monkeypatch.setattr(replay.subprocess, "run", observe_command)
    assert replay.observe(ROOT, b"[]") == {}
    for event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        with pytest.raises(OSError):
            replay.offline(event, ())


@pytest.mark.parametrize(
    "ratios,expected,order",
    [
        ([100, 110], 0, "AB"),
        ([100, 111, 109, 100], 0, "ABBA"),
        ([100, 111, 111, 100], 1, "ABBA"),
    ],
)
def test_confirm_slowdown_in_reverse_order(monkeypatch, observation, ratios, expected, order):
    timings = iter(ratios)
    calls = []

    def observe(tree, corpus):
        calls.append(tree.name)
        assert len(json.loads(corpus)) == 500
        # One noisy sample cannot move the median.
        return {**observation, "batches": [next(timings)] * 4 + [1_000_000]}

    monkeypatch.setattr(replay, "observe", observe)
    monkeypatch.setattr(sys, "argv", ["replay", "A", "B"])
    assert replay.main() == expected
    assert "".join(calls) == order
