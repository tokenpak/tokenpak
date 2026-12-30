# SPDX-License-Identifier: Apache-2.0
"""The strict, receiver and compat profiles of the block document validator."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
from collections.abc import Iterator
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest

from tokenpak._cli_core import _build_validate_parser, cmd_validate
from tokenpak.core import _block_schema
from tokenpak.core import validator as core
from tokenpak.validator import VALID_PACK_MINIMAL, TokenPakValidator

ANNOTATED = Path(__file__).parent / "fixtures" / "annotated_v1.tokenpak.json"
SCHEMA = json.loads(core._SCHEMA_PATH.read_text(encoding="utf-8"))
PROFILES = ("strict", "receiver", "compat")
KNOWN: dict[str, Any] = {"type": "knowledge", "id": "k", "content": "text"}
FUTURE: dict[str, Any] = {"type": "audio_transcript", "id": "f", "content": "text"}


def _pack(**sections: object) -> dict[str, Any]:
    return {**copy.deepcopy(VALID_PACK_MINIMAL), **sections}


def _header(**fields: object) -> dict[str, Any]:
    return _pack(header={**VALID_PACK_MINIMAL["header"], **fields})


def _issues(profile: str | None, pack: dict[str, Any], level: str) -> list[str]:
    issues = TokenPakValidator(profile=profile).validate(pack).issues
    return [issue.field for issue in issues if issue.level == level]


# name: (pack, field, outcome for strict, receiver and compat)
# outcome: E = error at the field, W = accepted with a warning there, ok = no issue
CASES: dict[str, tuple[dict[str, Any], str, tuple[str, str, str]]] = {
    "minimal": (_pack(), "", ("ok", "ok", "ok")),
    "minor-version": (_header(version="1.99"), "header.version", ("E", "W", "W")),
    "version-1.00": (_header(version="1.00"), "header.version", ("E", "W", "W")),
    "version-with-newline": (_header(version="1.0\n"), "header.version", ("E", "E", "E")),
    "major-version": (_header(version="2.0"), "header.version", ("E", "E", "E")),
    "version-number": (_header(version=1.0), "header.version", ("E", "E", "E")),
    "created-without-offset": (
        _header(created="2026-03-07T00:00:00"),
        "header.created",
        ("E", "E", "E"),
    ),
    "missing-metadata-task": (_pack(metadata={"source": "s"}), "metadata.task", ("E", "E", "E")),
    "undeclared-root-key": (_pack(headder={}), "headder", ("E", "W", "E")),
    "root-comment": (_pack(_comment="note"), "_comment", ("E", "W", "W")),
    "root-comment-object": (_pack(_comment={"exec": "x"}), "_comment", ("E", "W", "E")),
    "comment-in-a-section": (
        _pack(state={"_comment": "note"}),
        "state._comment",
        ("E", "W", "W"),
    ),
    "undeclared-policy": (
        _pack(policies={"x_vendor": {"allow": True}}),
        "policies.x_vendor",
        ("E", "W", "W"),
    ),
    "per-type-limit-extension": (
        _pack(policies={"compaction": {"per_type_limits": {"code": {"x_any": 1}}}}),
        "",
        ("ok", "ok", "ok"),
    ),
    "bad-mode-next-to-a-comment": (
        _pack(_comment="note", policies={"compaction": {"mode": "ultra"}}),
        "policies.compaction.mode",
        ("E", "E", "E"),
    ),
    "unknown-block-type": (_pack(blocks=[KNOWN, FUTURE]), "blocks[1].type", ("E", "W", "W")),
    "unknown-critical-block": (
        _pack(blocks=[KNOWN, {**FUTURE, "priority": "critical"}]),
        "blocks[1].type",
        ("E", "E", "E"),
    ),
    "skipped-block-without-content": (
        _pack(blocks=[KNOWN, {"type": "audio", "id": "f"}]),
        "blocks[1].content",
        ("E", "E", "E"),
    ),
    "block-type-array": (_pack(blocks=[{**KNOWN, "type": []}]), "blocks[0].type", ("E", "E", "E")),
    "null-block": (_pack(blocks=[None]), "blocks[0]", ("E", "E", "E")),
    "duplicate-block-id": (_pack(blocks=[KNOWN, KNOWN]), "blocks[1].id", ("E", "E", "E")),
    "boolean-tokens": (_pack(blocks=[{**KNOWN, "tokens": True}]), "blocks[0].tokens", ("E",) * 3),
    "boolean-quality": (
        _pack(blocks=[{**KNOWN, "quality": True}]),
        "blocks[0].quality",
        ("E", "E", "E"),
    ),
    "infinite-cost": (
        _pack(constraints={"guardrails": {"max_cost_usd": float("inf")}}),
        "constraints.guardrails.max_cost_usd",
        ("E", "E", "E"),
    ),
    "zero-timeout": (
        _pack(constraints={"guardrails": {"timeout_seconds": 0}}),
        "constraints.guardrails.timeout_seconds",
        ("E", "E", "E"),
    ),
    "permission-text": (
        _pack(constraints={"permissions": {"can_execute_code": "no"}}),
        "constraints.permissions.can_execute_code",
        ("E", "E", "E"),
    ),
    "incomplete-signature": (
        _pack(provenance={"signatures": [{"signer": "a"}]}),
        "provenance.signatures[0]",
        ("E", "E", "E"),
    ),
    "incomplete-skill": (
        _pack(capabilities={"skills": [{"id": "s"}]}),
        "capabilities.skills[0]",
        ("E", "E", "E"),
    ),
    "unknown-transform": (
        _pack(provenance={"transforms": [{"type": "translate"}]}),
        "provenance.transforms[0].type",
        ("E", "W", "W"),
    ),
    "repeated-tag": (
        _pack(metadata={"task": "t", "source": "s", "tags": ["a", "a"]}),
        "metadata.tags",
        ("E", "W", "W"),
    ),
    "relative-schema-url": (_header(schema="v1.0.json"), "header.schema", ("E", "W", "W")),
    "relative-block-url": (
        _pack(blocks=[{**KNOWN, "provenance": {"url": "page.html"}}]),
        "blocks[0].provenance.url",
        ("E", "W", "W"),
    ),
    "leap-second": (_header(created="2016-12-31T23:59:60Z"), "header.created", ("E", "E", "E")),
    "lower-case-z": (
        _pack(metadata={"task": "t", "source": "s", "expires": "2099-01-01t00:00:00.5z"}),
        "",
        ("ok", "ok", "ok"),
    ),
    "lower-case-z-in-the-past": (
        _pack(metadata={"task": "t", "source": "s", "expires": "2020-01-01T00:00:00z"}),
        "metadata.expires",
        ("W", "W", "W"),
    ),
    "whole-number-floats": (
        _pack(
            blocks=[{**KNOWN, "tokens": 2.0}],
            state={"step_index": 1.0, "total_steps": 2.0},
            constraints={"guardrails": {"timeout_seconds": 2.0}},
            policies={"compaction": {"max_tokens": 2.0}},
        ),
        "",
        ("ok", "ok", "ok"),
    ),
    "fractional-tokens": (
        _pack(blocks=[{**KNOWN, "tokens": 2.5}]),
        "blocks[0].tokens",
        ("E", "E", "E"),
    ),
    "budget-with-whole-number-floats": (
        _pack(policies={"budget": {"total": 1.0, "per_block_max": 2.0}}),
        "policies.budget.per_block_max",
        ("W", "W", "W"),
    ),
}


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("case", CASES)
def test_profile_outcome(case: str, profile: str) -> None:
    pack, field, outcomes = CASES[case]
    outcome = outcomes[PROFILES.index(profile)]
    errors, warnings = _issues(profile, pack, "error"), _issues(profile, pack, "warning")
    if outcome == "E":
        assert field in errors
        assert field not in warnings
    elif outcome == "W":
        assert errors == []
        assert warnings == [field]
    else:
        assert errors + warnings == []


@pytest.mark.parametrize("profile", ["receiver", "compat"])
def test_reader_needs_one_usable_block(profile: str) -> None:
    pack = _pack(blocks=[FUTURE, {**FUTURE, "id": "g"}])
    assert _issues(profile, pack, "error") == ["blocks"]


def test_annotated_pack_is_for_the_compat_and_receiver_profiles() -> None:
    results = {name: TokenPakValidator(profile=name).validate_file(ANNOTATED) for name in PROFILES}
    assert [issue.field for issue in results["strict"].errors] == ["_comment"]
    for name in ("receiver", "compat"):
        assert results[name].valid
        assert [issue.field for issue in results[name].warnings] == [
            "metadata.expires",
            "_comment",
        ]


def test_examples_have_no_issue_in_any_profile() -> None:
    examples = sorted((Path(__file__).resolve().parents[2] / "examples").glob("*.tokenpak.json"))
    assert len(examples) >= 5
    for path in examples:
        for profile in PROFILES:
            assert TokenPakValidator(profile=profile).validate_file(path).issues == [], path.name


def test_reading_does_not_change_the_pack() -> None:
    pack = _pack(_comment="note", policies={"x": 1}, blocks=[KNOWN, FUTURE])
    before = copy.deepcopy(pack)
    for profile in PROFILES:
        TokenPakValidator(profile=profile).validate(pack)
    assert pack == before


# ── Strict rules that the schema does not state ──────────────────────────────


@pytest.mark.parametrize("number", ["NaN", "-Infinity", "1e999"])
def test_non_finite_number_in_free_form_data(number: str, tmp_path: Path) -> None:
    tool = '{"name": "t", "description": "d", "parameters": {"a": [{"b": %s}]}}' % number
    path = tmp_path / "pack.json"
    path.write_text(
        json.dumps(VALID_PACK_MINIMAL)[:-1] + ', "capabilities": {"tools": [%s]}}' % tool,
        encoding="utf-8",
    )
    errors = TokenPakValidator(profile="strict").validate_file(path).errors
    assert [e.field for e in errors] == ["capabilities.tools[0].parameters.a[0].b"]
    for profile in ("receiver", "compat"):
        issues = TokenPakValidator(profile=profile).validate_file(path).issues
        assert [(i.level, i.field) for i in issues] == [("warning", errors[0].field)]
    assert TokenPakValidator().validate_file(path).issues == []


def test_repeated_key(tmp_path: Path) -> None:
    path = tmp_path / "pack.json"
    path.write_text(
        json.dumps(VALID_PACK_MINIMAL)[:-1]
        + ', "state": {"resumable": true, "resumable": false}, "state": {}, "state": {"status": 5}}',
        encoding="utf-8",
    )
    errors = TokenPakValidator(profile="strict").validate_file(path).errors
    assert [(e.field, "repeated key 'resumable'" in e.message) for e in errors] == [("file", True)]
    for profile in ("receiver", "compat"):
        issues = TokenPakValidator(profile=profile).validate_file(path).issues
        assert [(i.level, i.field) for i in issues] == [
            ("warning", "file"),
            ("warning", "file"),
            ("error", "state.status"),  # the last value is the one that is checked
        ]
        assert "'resumable'" in issues[0].message and "'state'" in issues[1].message
    assert [i.field for i in TokenPakValidator().validate_file(path).issues] == ["state.status"]


def test_default_mode_keeps_its_own_number_and_time_rules() -> None:
    pack = _pack(
        blocks=[{**KNOWN, "tokens": 2.0}],
        metadata={"task": "t", "source": "s", "expires": "2099-01-01T00:00:00z"},
    )
    assert _issues(None, pack, "error") == ["metadata.expires", "blocks[0].tokens"]


def test_strict_handles_deep_and_cyclic_free_form_data() -> None:
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    tool = {"name": "t", "description": "d", "parameters": {"deep": deep, "cyclic": cyclic}}
    pack = _pack(capabilities={"tools": [tool]})
    assert TokenPakValidator(profile="strict").validate(pack).issues == []


# ── The schema reader ────────────────────────────────────────────────────────


def _nodes(value: object, path: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    yield path
    items = (
        value.items()
        if isinstance(value, dict)
        else enumerate(value)
        if isinstance(value, list)
        else ()
    )
    for key, child in items:
        yield from _nodes(child, (*path, key))


def _replace(value: Any, path: tuple[Any, ...], new: object) -> Any:
    if not path:
        return new
    changed = copy.copy(value)
    changed[path[0]] = _replace(value[path[0]], path[1:], new)
    return changed


def _full_pack() -> dict[str, Any]:
    pack = json.loads(ANNOTATED.read_text(encoding="utf-8"))
    pack["embeddings"] = {"model": "m", "dimensions": 2, "block_vectors": {"b": [0.1, 1]}}
    return pack


@pytest.mark.timeout(120)  # Thousands of checks: more than 30 seconds on a busy computer.
@pytest.mark.skipif(
    find_spec("jsonschema") is None, reason="Independent Draft 7 check needs jsonschema"
)
def test_schema_reader_agrees_with_jsonschema() -> None:
    import jsonschema

    reference = jsonschema.Draft7Validator(SCHEMA)
    pack = _full_pack()
    junk = [None, True, 0, -1, 1.5, 2.0, 10**400, "", "x", "a b", "x" * 600, [], {}]
    junk += [["a", "a"], [1], {"x": 1}, [{}], ["a"] * 51]
    checked = 0
    for path in _nodes(pack):
        for value in junk:
            changed = _replace(pack, path, value)
            expected = {
                (error.validator, tuple(error.absolute_path))
                for error in reference.iter_errors(changed)
            }
            # The reader stops at a wrong type, and has rules of its own for `format`.
            wrong_type = {where for keyword, where in expected if keyword == "type"}
            expected = {item for item in expected if item[0] == "type" or item[1] not in wrong_type}
            found = set()
            for finding in _block_schema.findings(changed, SCHEMA):
                if not finding.keyword.startswith("format"):
                    field = finding.field
                    if finding.keyword == "additionalProperties":
                        field = field.removesuffix(finding.key).removesuffix(".")
                    found.add((finding.keyword, field))
            assert found == {
                (
                    keyword,
                    "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in where).lstrip("."),
                )
                for keyword, where in expected
            }, (path, value)
            checked += 1
    assert checked > 2000


def test_schema_uses_only_what_the_reader_supports() -> None:
    annotations = {"$schema", "$id", "title", "description", "examples", "definitions"}
    used: set[str] = set()

    def visit(schema: dict[str, Any]) -> None:
        used.update(schema)
        if schema.get("uniqueItems"):
            assert schema["items"]["type"] == "string"
        if isinstance(schema.get("type"), list) or isinstance(schema.get("items"), list):
            raise AssertionError("a list of types or items is not supported")
        assert schema.get("format") in (None, "date-time", "uri")
        for group in ("properties", "definitions"):
            for child in schema.get(group, {}).values():
                visit(child)
        for key in ("items", "additionalProperties"):
            if isinstance(schema.get(key), dict):
                visit(schema[key])

    visit(SCHEMA)
    assert used - annotations == _block_schema.ASSERTIONS


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("2026-03-07T00:00:00Z", True),
        ("2026-03-07t00:00:00.123456789z", True),
        ("2026-03-07T00:00:00-08:00", True),
        ("2026-03-07T00:00:00", False),
        ("2026-03-07", False),
        ("2026-03-07 00:00:00Z", False),
        ("2026-02-30T00:00:00Z", False),
        ("2026-03-07T00:00:00+24:00", False),
        ("2026-03-07T00:00:00Z\n", False),
        ("\u0662026-03-07T00:00:00Z", False),
    ],
)
def test_date_time(value: str, valid: bool) -> None:
    assert (_block_schema.parse_date_time(value) is not None) is valid


# ── API and CLI ──────────────────────────────────────────────────────────────


def test_unknown_profile_is_refused() -> None:
    with pytest.raises(ValueError, match="Unknown profile 'lenient'"):
        TokenPakValidator(profile="lenient")


def test_a_subclass_with_its_own_constructor_keeps_the_default_mode() -> None:
    class Older(TokenPakValidator):
        def __init__(self) -> None:
            self.extra = 1

    assert Older().validate(_pack(headder={})).issues == []


def _parser() -> argparse.ArgumentParser:
    return _build_validate_parser(argparse.ArgumentParser().add_subparsers())


def test_cli_offers_the_profiles_of_the_validator() -> None:
    option = next(a for a in _parser()._actions if "--profile" in a.option_strings)
    assert tuple(option.choices or ()) == TokenPakValidator.PROFILES
    assert option.default is None


@pytest.mark.parametrize(
    ("profile", "code"), [(None, 0), ("strict", 1), ("receiver", 0), ("compat", 0), ("other", 2)]
)
def test_cli_exit_code(profile: str | None, code: int) -> None:
    option = [] if profile is None else ["--profile", profile]
    proc = subprocess.run(
        [sys.executable, "-m", "tokenpak", "validate", str(ANNOTATED), "--json", *option],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert proc.returncode == code, proc.stderr
    if code != 2:
        payload = json.loads(proc.stdout)
        assert set(payload) == {"valid", "errors", "warnings", "issues"}
        assert all(set(issue) == {"level", "field", "message"} for issue in payload["issues"])


def test_cli_reports_a_damaged_schema_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(core, "_SCHEMA_PATH", tmp_path / "absent.json")
    core._load_schema.cache_clear()
    try:
        with pytest.raises(SystemExit) as stopped:
            cmd_validate(_parser().parse_args([str(ANNOTATED), "--profile", "strict", "--json"]))
        assert stopped.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Cannot read the packaged schema" in captured.err
    finally:
        core._load_schema.cache_clear()
