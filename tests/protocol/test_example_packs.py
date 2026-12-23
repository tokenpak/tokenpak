# SPDX-License-Identifier: Apache-2.0
"""The shipped example packs are canonical v1.0 packs.

A canonical pack has no undeclared key, so each example must pass the JSON
Schema as it is on disk. An example must also stay clean over time, so it has
no ``metadata.expires``. The annotated fixture keeps the older form of the full
example, with a root ``_comment`` and a past expiry, for compatibility tests.
"""

from __future__ import annotations

import json
from importlib.util import find_spec
from pathlib import Path

import pytest

from tokenpak.core import _block_schema
from tokenpak.validator import TokenPakValidator

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((REPO_ROOT / "schemas/tokenpak-v1.0.json").read_text(encoding="utf-8"))
EXAMPLES = sorted((REPO_ROOT / "examples").glob("*.tokenpak.json"))
ANNOTATED = Path(__file__).parent / "fixtures" / "annotated_v1.tokenpak.json"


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
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert list(_block_schema.findings(pack, SCHEMA)) == []
    assert "expires" not in pack["metadata"]
    assert TokenPakValidator().validate_file(path).issues == []


def test_annotated_fixture_fails_the_schema_only_on_its_comment() -> None:
    pack = json.loads(ANNOTATED.read_text(encoding="utf-8"))
    (finding,) = _block_schema.findings(pack, SCHEMA)
    assert (finding.keyword, finding.field) == ("additionalProperties", "_comment")
    assert TokenPakValidator().validate_file(ANNOTATED).valid


@pytest.mark.parametrize("path", [*EXAMPLES, ANNOTATED], ids=lambda path: path.name)
@pytest.mark.skipif(
    find_spec("jsonschema") is None, reason="Independent Draft 7 check needs jsonschema"
)
def test_examples_against_independent_draft7_validator(path: Path) -> None:
    # The shipped validator and all fixtures above run even on a slim install.
    import jsonschema

    pack = json.loads(path.read_text(encoding="utf-8"))
    errors = [error.message for error in jsonschema.Draft7Validator(SCHEMA).iter_errors(pack)]
    if path == ANNOTATED:
        assert len(errors) == 1 and "'_comment' was unexpected" in errors[0]
    else:
        assert errors == []
