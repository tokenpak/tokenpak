# SPDX-License-Identifier: Apache-2.0
"""The measured set of secrets and harmless texts, without the files of a computer."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval" / "pak_secret_set.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("pak_secret_set", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


def test_the_seed_gives_the_same_set(tool):
    same = tool.secrets() == tool.secrets() and tool.harmless() == tool.harmless()
    other = tool.secrets(seed=1) == tool.secrets()
    assert same and not other


def test_the_gate_counts_only_texts_with_such_a_pattern(tool):
    case = tool.Case("kind", "place", "")
    clean = tool.Result(case, 1, (), ())
    seen = tool.Result(case, 2, ("password",), ())
    refused = tool.Result(case, 3, ("password",), (("password", 1),))
    assert tool.gate([clean] * 100 + [seen] * 19 + [refused]) == (1, 20, True)
    assert tool.gate([clean] * 100 + [seen] * 18 + [refused]) == (1, 19, False)


def test_most_secrets_after_a_name_are_refused(tool):
    results = [r for r in tool.measure(tool.secrets()) if not r.case.place.startswith("open:")]
    missed = [result.number for result in results if not result.refused]
    assert len(missed) <= len(results) * 0.2, f"{len(missed)} missed, first cases {missed[:9]}"
