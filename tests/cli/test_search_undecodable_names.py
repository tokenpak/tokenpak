"""Search renders stored paths without losing their citation identity."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.compression.wire import make_slice_id, pack
from tokenpak.core.registry import Block, BlockRegistry

CONTENT = "searchneedle café 日本語 🙂"
VALID_PATHS = ["notes/café.txt", "notes/日本語🙂.txt", "notes/a�.txt"]
ESCAPED_PATHS = dict(
    [
        ("notes/a\udcff.txt", r"notes/a\udcff.txt"),
        ("notes/a\udcfe.txt", r"notes/a\udcfe.txt"),
        ("notes/a\ud800.txt", r"notes/a\ud800.txt"),
        ("notes/a\udfff.txt", r"notes/a\udfff.txt"),
        ("notes/a\udc80.txt", r"notes/a\udc80.txt"),
        (r"notes/a\udcff.txt", r"notes/a\\udcff.txt"),
        (r"notes/a\\udcff.txt", r"notes/a\\\\udcff.txt"),
        (r"notes/a\xff.txt", r"notes/a\\xff.txt"),
        ("notes/\\café\udcff.txt", r"notes/\\café\udcff.txt"),
    ]
)


def _block(path):
    return Block(
        path=path,
        content_hash=hashlib.sha256(CONTENT.encode("utf-8")).hexdigest(),
        version=1,
        file_type="text",
        raw_tokens=20,
        compressed_tokens=20,
        compressed_content=CONTENT,
    )


def _cli(tmp_path, db, *args):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_PORT="1",
        PYTHONIOENCODING="utf-8:strict",
        PYTHONPATH=str(Path(__file__).resolve().parents[2]),
    )
    return subprocess.run(
        [sys.executable, "-m", "tokenpak", "--db", str(db), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=30,
    )


@pytest.mark.parametrize("inject_refs", [False, True], ids=["default", "inject_refs"])
@pytest.mark.parametrize("mixed", [False, True], ids=["valid_unicode", "mixed"])
def test_search_strict_utf8_and_distinct_references(tmp_path, inject_refs, mixed):
    shown_paths = {path: path for path in VALID_PATHS}
    if mixed:
        shown_paths.update(ESCAPED_PATHS)
    db = tmp_path / "registry.db"
    with BlockRegistry(str(db)) as registry:
        for path in shown_paths:
            registry.add_block(_block(path))
        before = {block.path: block.slice_id for block in registry.list_blocks()}

    result = _cli(
        tmp_path,
        db,
        "search",
        "searchneedle",
        "--budget",
        "8000",
        "--top-k",
        "50",
        *(["--inject-refs"] if inject_refs else []),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    result.stdout.encode("utf-8", "strict")
    headers = re.findall(r"^\[REF: (.*?)\].*?\[SLICE: (.*?)\]$", result.stdout, re.MULTILINE)
    assert len(headers) == len(shown_paths)
    assert len({ref for ref, _ in headers}) == len(shown_paths)
    assert len({slice_id for _, slice_id in headers}) == len(shown_paths)
    expected = {}
    for path, shown in shown_paths.items():
        ref = f"{path}#v1"
        # Raw UTF-8 hashes stay identical for valid Unicode, including backslashes.
        raw = ref.encode("utf-8", "surrogatepass") + b":" + CONTENT.encode("utf-8")
        expected[f"{shown}#v1"] = "s_" + hashlib.sha256(raw).hexdigest()[:8]
    assert dict(headers) == expected
    assert result.stdout.count(CONTENT) == len(shown_paths)
    with BlockRegistry(str(db)) as registry:
        after = {block.path: block.slice_id for block in registry.list_blocks()}
    assert after == before
    assert set(after) == set(shown_paths)


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX undecodable byte names")
@pytest.mark.parametrize("inject_refs", [False, True], ids=["default", "inject_refs"])
def test_search_after_indexing_undecodable_filename(tmp_path, inject_refs):
    folder = tmp_path / "input"
    folder.mkdir()
    paths = [folder / os.fsdecode(b"note\xff.txt"), folder / "café.txt"]
    for path in paths:
        path.write_text(CONTENT, encoding="utf-8")
    db = tmp_path / "registry.db"
    indexed = _cli(tmp_path, db, "index", str(folder), "--workers", "1")
    assert indexed.returncode == 0, indexed.stdout + indexed.stderr
    with BlockRegistry(str(db)) as registry:
        assert {block.path for block in registry.list_blocks()} == {str(path) for path in paths}
    result = _cli(
        tmp_path, db, "search", "searchneedle", *(["--inject-refs"] if inject_refs else [])
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BLOCKS: 2" in result.stdout
    assert r"note\udcff.txt#v1]" in result.stdout
    assert "café.txt#v1]" in result.stdout


@pytest.mark.parametrize("ref, shown", list(ESCAPED_PATHS.items()))
@pytest.mark.parametrize("slice_id", [None, "s_supplied"])
def test_pack_escapes_only_reference_presentation(ref, shown, slice_id):
    block = {"ref": ref, "content": CONTENT, "tokens": 20, "slice_id": slice_id}
    before = block.copy()
    output = pack([block], 8000)
    output.encode("utf-8", "strict")
    assert f"[REF: {shown}]" in output
    assert CONTENT in output
    expected_id = slice_id or make_slice_id(CONTENT, ref)
    assert f"[SLICE: {expected_id}]" in output
    assert block == before


@pytest.mark.parametrize("ref", VALID_PATHS + [r"notes/a\udcff.txt"])
def test_slice_id_valid_unicode_parity(ref):
    expected = "s_" + hashlib.sha256(f"{ref}:{CONTENT}".encode("utf-8")).hexdigest()[:8]
    assert make_slice_id(CONTENT, ref) == expected


@pytest.mark.parametrize("ref", VALID_PATHS + list(ESCAPED_PATHS))
def test_litellm_caller_keeps_validation_and_reference_identity(ref):
    from tokenpak.sdk.integrations.litellm.formatter import blocks_to_messages

    block = _block(ref)
    if any(0xD800 <= ord(char) <= 0xDFFF for char in ref):
        # This caller already rejects unencodable paths before reaching pack.
        with pytest.raises(ValueError, match=r"tokenpak\[0\]\.path"):
            blocks_to_messages([block], compaction="none")
        return
    output = blocks_to_messages([block], compaction="none")[0]["content"]
    output.encode("utf-8", "strict")
    assert f"[REF: {ESCAPED_PATHS.get(ref, ref)}]" in output
    assert f"[SLICE: {block.slice_id}]" in output
    assert block.path == ref
