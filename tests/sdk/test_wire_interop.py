# SPDX-License-Identifier: Apache-2.0
"""The same protocol examples run against Python and the browser-friendly SDK."""

import copy
import json
from pathlib import Path

import pytest

from tokenpak.core.validator import TokenPakValidator

CASES = json.loads(Path(__file__).with_name("wire_cases.json").read_text(encoding="utf-8"))


def test_reference_pack_validates_in_both_modes():
    validator = TokenPakValidator()
    assert validator.validate(CASES["valid"]).valid
    assert validator.validate(CASES["valid"], strict=True).valid


@pytest.mark.parametrize("field,value", CASES["invalid"])
def test_strict_wire_cases_reject_invalid_sections_without_throwing(field, value):
    pack = copy.deepcopy(CASES["valid"])
    parent = pack
    *path, key = field.split(".")
    for part in path:
        parent = parent[int(part) if isinstance(parent, list) else part]
    parent[int(key) if isinstance(parent, list) else key] = value
    validator = TokenPakValidator()
    result = validator.validate(pack, verbose=True, strict=True)
    assert not result.valid
    assert any(e.field.startswith(field.split(".")[0]) for e in result.errors)
    assert validator.validate(pack, verbose=True).issues


@pytest.mark.parametrize("value", [None, "str", 123, [], {3: "not a text key"}])
def test_invalid_root(value):
    assert not TokenPakValidator().validate(value).valid


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), 10**500, object(), "\ud800"],
    ids=["nan", "inf", "huge-int", "object", "surrogate"],
)
def test_parameters_require_serializable_json(value):
    pack = copy.deepcopy(CASES["valid"])
    pack["capabilities"]["tools"][0]["parameters"]["example"] = value
    assert not TokenPakValidator().validate(pack, strict=True).valid


def test_unreadable_input_produces_a_validation_issue(tmp_path):
    path = tmp_path / "pack.json"
    path.write_bytes(b"\xff\xff")
    validator = TokenPakValidator()
    assert not validator.validate_file(path).valid
    assert not validator.validate_file(tmp_path).valid
    path.write_text(json.dumps(CASES["valid"]), encoding="utf-8")
    assert validator.validate_file(path, strict=True).valid


def test_strict_mode_is_opt_in_for_extensions():
    pack = dict(CASES["valid"], extension={"version": 2})
    validator = TokenPakValidator()
    assert validator.validate(pack).valid
    assert not validator.validate(pack, strict=True).valid


def test_wheel_schema_matches_repository():
    from tokenpak.core.validator import _SCHEMA_PATH

    canonical = Path(__file__).resolve().parents[2] / "schemas" / _SCHEMA_PATH.name
    assert json.loads(_SCHEMA_PATH.read_text(encoding="utf-8")) == json.loads(
        canonical.read_text(encoding="utf-8")
    )
