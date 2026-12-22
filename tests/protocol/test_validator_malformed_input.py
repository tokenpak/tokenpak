# SPDX-License-Identifier: Apache-2.0
"""Malformed packs get a reported error from the validator, never an exception."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tokenpak.validator import VALID_PACK_MINIMAL, TokenPakValidator

BLOCK: dict[str, Any] = {"type": "knowledge", "id": "ctx", "content": "text"}
PACK_TEXT = json.dumps(VALID_PACK_MINIMAL)


def _pack(**sections: object) -> dict[str, Any]:
    return {**copy.deepcopy(VALID_PACK_MINIMAL), **sections}


def _metadata(**fields: object) -> dict[str, Any]:
    return _pack(metadata={"task": "t", "source": "s", **fields})


# Each of these raised before: the field, and the pack.
RAISED: dict[str, tuple[str, dict[str, Any]]] = {
    "expires-without-offset": ("metadata.expires", _metadata(expires="2026-03-08T00:00:00")),
    "expires-date-only": ("metadata.expires", _metadata(expires="2099-03-08")),
    "tag-object": ("metadata.tags", _metadata(tags=[{"a": 1}])),
    "tag-array": ("metadata.tags", _metadata(tags=["ok", ["a"]])),
    "block-type-array": ("blocks[0].type", _pack(blocks=[{**BLOCK, "type": ["code"]}])),
    "block-type-object": ("blocks[0].type", _pack(blocks=[{**BLOCK, "type": {}}])),
    "priority-array": ("blocks[0].priority", _pack(blocks=[{**BLOCK, "priority": []}])),
    "status-object": ("state.status", _pack(state={"status": {}})),
    "trust-level-array": ("provenance.trust_level", _pack(provenance={"trust_level": []})),
    "transform-type-array": (
        "provenance.transforms[0].type",
        _pack(provenance={"transforms": [{"type": ["merge"]}]}),
    ),
    "compaction-mode-object": (
        "policies.compaction.mode",
        _pack(policies={"compaction": {"mode": {}}}),
    ),
    "block-id-array-with-embeddings": (
        "blocks[0].id",
        _pack(blocks=[{**BLOCK, "id": ["a"]}], embeddings={"block_vectors": {"ctx": [0.1]}}),
    ),
}


@pytest.mark.parametrize("case", RAISED)
@pytest.mark.parametrize("verbose", [False, True])
def test_input_that_raised_is_a_reported_error(case: str, verbose: bool) -> None:
    field, pack = RAISED[case]
    result = TokenPakValidator().validate(pack, verbose=verbose)
    assert field in [issue.field for issue in result.errors]


@pytest.mark.parametrize("pack", [None, 5, "header", ["header"], []])
def test_a_pack_that_is_not_an_object_lacks_every_section(pack: Any) -> None:
    result = TokenPakValidator().validate(pack, verbose=True)
    assert [issue.field for issue in result.errors] == ["header", "metadata", "blocks"]


def test_a_value_too_large_or_too_deep_to_print_is_reported() -> None:
    nested: list[Any] = []
    for _ in range(100_000):
        nested = [nested]
    for value in (10**5000, nested):
        result = TokenPakValidator().validate(_pack(blocks=[{**BLOCK, "id": value}]))
        assert [issue.field for issue in result.errors] == ["blocks[0].id"]


# Default mode accepts these today. The error reports above must not change that.
@pytest.mark.parametrize(
    "pack",
    [
        _pack(header={"version": "1.0", "id": "pak_1", "created": "2026-03-07T00:00:00"}),
        _metadata(tags=[1, None]),
        _metadata(expires="2099-01-01T00:00:00+02:00"),
        _pack(_comment={"any": "type"}, headder={}),
        _pack(blocks=[{**BLOCK, "tokens": True, "quality": True}]),
        _pack(provenance={"signatures": [{"signer": "a"}]}),
        _pack(capabilities={"skills": [{"id": "s"}]}),
    ],
)
def test_default_mode_still_accepts(pack: dict[str, Any]) -> None:
    assert TokenPakValidator().validate(pack).issues == []


FILES: dict[str, bytes] = {
    "not-utf-8": PACK_TEXT.replace("test content", "caf\xe9").encode("latin-1"),
    "too-deep": (PACK_TEXT[:-1] + ',"x":' + "[" * 200_000 + "]" * 200_000 + "}").encode(),
    "number-too-long": (PACK_TEXT[:-1] + ',"x":' + "9" * 5000 + "}").encode(),
}


@pytest.mark.parametrize("name", [*FILES, "directory"])
def test_unreadable_file_is_a_reported_error_in_the_cli(name: str, tmp_path: Path) -> None:
    path = tmp_path
    if name in FILES:
        path = tmp_path / "pack.json"
        path.write_bytes(FILES[name])
    result = TokenPakValidator().validate_file(path)
    assert [(issue.level, issue.field) for issue in result.issues] == [("error", "file")]

    proc = subprocess.run(
        [sys.executable, "-m", "tokenpak", "validate", str(path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stderr
    assert "Traceback" not in proc.stderr
    assert json.loads(proc.stdout) == result.to_dict()
