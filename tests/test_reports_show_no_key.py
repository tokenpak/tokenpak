# SPDX-License-Identifier: Apache-2.0
"""A failure report of this suite never shows a complete key."""

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parents[1]
#: Built at run time, so that this file has none.
KEYS = {
    "openai": "sk-" + "a1B2c3D4" * 5 + "oPeNaI01",
    "anthropic": "sk-ant-" + "api03-" + "a1B2c3D4" * 10 + "x9Y" + "zNtH" + "r0p1c2AA",
    "github": "ghp" + "_" + "a1B2c3D4" * 3 + "x9Y8gItHuB03",
    "aws": "AKIA" + "Q3E4R5T6" + "W7Y2U4I5",
    "google": "AIza" + "a1B2c3D4" * 3 + "x9Ygoogle05",
}
CASES = """
import json, os, sys
import pytest

KEYS = json.loads(os.environ["SYNTHETIC_KEYS"])
each = pytest.mark.parametrize("number", range(len(KEYS)))

@pytest.mark.parametrize("value", [*KEYS, "plain"])
def test_id(value):
    assert value == "other"

@pytest.mark.parametrize("value", [key.encode() for key in KEYS])
def test_bytes(value):
    assert value == b"other"

@each
def test_explanation(number):
    assert {"key": KEYS[number], "count": 1} == {"count": 2}

@each
def test_output(number):
    print("out", KEYS[number])
    print("err", KEYS[number], file=sys.stderr)
    raise AttributeError("no attribute 'x' " + KEYS[number])

@pytest.fixture
def broken(number):
    raise RuntimeError("setup " + KEYS[number])

@each
def test_setup(broken):
    pass

@each
def test_skip(number):
    pytest.skip("reason " + KEYS[number])

@each
def test_expected(number):
    pytest.xfail("known " + KEYS[number])

@each
def test_native(number):
    raise ExceptionGroup("several", [ValueError("first " + KEYS[number]), ValueError("second")])

def test_native_without_a_key():
    raise ExceptionGroup("several", [ValueError("third"), ValueError("fourth")])

@each
def test_setting(number, monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "unknown")
    print(KEYS[number])

def test_ordinary():
    left = "npm_config_audit_level hf_hub_download_model sk-1 task-force"
    assert left == "AKIA"
"""


def reports(folder, hooks):
    """The terminal text and the XML file of one run in its own process."""
    names = "pytest_make_parametrize_id, pytest_runtest_makereport" if hooks else "pytest_addoption"
    (folder / "conftest.py").write_text(f"from tests.conftest import {names}\n", encoding="utf-8")
    (folder / "test_cases.py").write_text(CASES, encoding="utf-8")
    # Its own settings file keeps pytest inside this folder. Above it, other runs delete theirs.
    strict = "[pytest]\nstrict_parametrization_ids = true\n"
    (folder / "pytest.ini").write_text(strict, encoding="utf-8")
    keys = json.dumps(list(KEYS.values()))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rA", "-vv", "--showlocals"]
        + ["--junitxml", str(folder / "report.xml"), str(folder)],
        env={
            **{name: text for name, text in os.environ.items() if name != "PYTEST_ADDOPTS"},
            "PYTHONPATH": str(ROOT),
            "SYNTHETIC_KEYS": keys,
            "TOKENPAK_DLP_MODE": "unknown",  # The scan of the reports reads no setting.
        },
        cwd=folder,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=150,
    )
    assert done.returncode == 1, (
        f"the nested run ended with {done.returncode}, not with failed tests"
    )
    return done.stdout + done.stderr, (folder / "report.xml").read_text(encoding="utf-8")


def kinds_shown(text):
    """Only the kinds: an assertion on the text would show the keys in its explanation."""
    return [kind for kind, key in KEYS.items() if key in text]


def outcomes(xml):
    """The result and the kind of each fault, without a text that can have a key."""
    rows = []
    for case in ElementTree.fromstring(xml).iter("testcase"):
        for child in case:
            if child.tag in ("failure", "error", "skipped"):  # Six letters are before each key.
                rows.append((case.get("name").split("[")[0], child.tag, child.get("message")[:6]))
    return sorted(rows)


@pytest.mark.timeout(330)
def test_a_report_shows_no_key_and_the_same_results(tmp_path):
    runs = {}
    for hooks in (False, True):
        folder = tmp_path / str(hooks)
        folder.mkdir()
        runs[hooks] = reports(folder, hooks)
    for before, after in zip(runs[False], runs[True], strict=True):
        assert (kinds_shown(before), kinds_shown(after)) == (list(KEYS), [])
    terminal, xml = runs[True]
    same, count = outcomes(xml) == outcomes(runs[False][1]), len(KEYS)
    # The replay of a fix reads the start of this message (scripts/ci/regression_replay.py).
    assert same and ("test_output", "failure", "Attrib") in outcomes(xml)
    total = (
        f"{5 * count + 3} failed, {count} passed, {count} skipped, {count} xfailed, {count} errors"
        in terminal
    )
    named = (
        "test_id[value-key-" in terminal
        and "test_bytes[value-key-" in terminal
        and "test_id[plain]" in terminal
    )
    ordinary = "npm_config_audit_level hf_hub_download_model sk-1 task-force" in terminal
    lines = [line.strip(" |") for line in terminal.splitlines()]  # Each line stays a line.
    native = {"ValueError: second", "ValueError: third", "ValueError: fourth"} <= set(lines)
    assert (total, named, ordinary, native) == (True, True, True, True)
