# SPDX-License-Identifier: Apache-2.0
"""The shipped example packs are canonical v1.0 packs.

A canonical pack has no undeclared key, so each example must pass the JSON
Schema as it is on disk. An example must also stay clean over time, so it has
no ``metadata.expires``. The annotated fixture keeps the older form of the full
example, with a root ``_comment`` and a past expiry, for compatibility tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from tokenpak.validator import TokenPakValidator

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((REPO_ROOT / "schemas/tokenpak-v1.0.json").read_text(encoding="utf-8"))
EXAMPLES = sorted((REPO_ROOT / "examples").glob("*.tokenpak.json"))
ANNOTATED = Path(__file__).parent / "fixtures" / "annotated_v1.tokenpak.json"


def _schema_errors(path: Path) -> list[str]:
    pack = json.loads(path.read_text(encoding="utf-8"))
    return [error.message for error in jsonschema.Draft7Validator(SCHEMA).iter_errors(pack)]


def test_the_five_examples_are_present() -> None:
    assert {path.name.partition(".")[0] for path in EXAMPLES} >= {
        "agent_handoff",
        "full",
        "mcp_enabled",
        "minimal",
        "rag_retrieval",
    }


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.name)
def test_example_passes_the_schema_and_does_not_expire(path: Path) -> None:
    assert _schema_errors(path) == []
    assert "expires" not in json.loads(path.read_text(encoding="utf-8"))["metadata"]
    assert TokenPakValidator().validate_file(path).issues == []


def test_annotated_fixture_fails_the_schema_only_on_its_comment() -> None:
    errors = _schema_errors(ANNOTATED)
    assert len(errors) == 1 and "'_comment' was unexpected" in errors[0]
    assert TokenPakValidator().validate_file(ANNOTATED).valid
