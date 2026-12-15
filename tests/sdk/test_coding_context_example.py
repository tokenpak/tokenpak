# SPDX-License-Identifier: Apache-2.0
"""The coding-context example runs offline and refuses a budget it cannot meet."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "coding_context.py"


@pytest.fixture
def example():
    spec = importlib.util.spec_from_file_location("coding_context_example", EXAMPLE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_example_builds_a_prompt_within_budget(example, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["coding_context.py", "--json"])
    example.main()
    result = json.loads(capsys.readouterr().out)
    summary = result["report"]["summary"]
    assert summary["output_tokens"] <= 160
    assert result["raw_tokens"] > summary["output_tokens"]
    assert "ERROR test_empty failed" in result["text"]
    assert result["changed"] == ["dedup_repeated_lines"]


def test_example_refuses_a_budget_below_the_required_context(example, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["coding_context.py", "--budget", "10"])
    with pytest.raises(SystemExit) as error:
        example.main()
    assert error.value.code == 2
    assert "critical blocks need" in capsys.readouterr().err
