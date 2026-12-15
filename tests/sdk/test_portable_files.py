# SPDX-License-Identifier: Apache-2.0
"""A directory Pak must remain portable between toolchains."""

import argparse
import hashlib
import json

import pytest

from tokenpak.cli.commands import pak
from tokenpak.cli.commands.pak import cmd_pak_create, cmd_pak_export


def make_pak(src, out, include=True, limit=256):
    args = argparse.Namespace(
        source_dir=str(src),
        output=str(out),
        title="review",
        objective="Inspect a patch",
        summary="",
        ttl="",
        continuation_notes="",
        include_content=include,
        max_bytes=limit,
    )
    assert cmd_pak_create(args) == 0
    return json.loads(out.read_text(encoding="utf-8"))


def test_export_preserves_bytes_and_repeat_creation_excludes_output(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "nested").mkdir()
    files = {
        "nested/a.py": b"def f():\r\n    return 42\r\n",
        "Z.txt": "🐍\nline\n".encode(),
        "README.md": b"first\r\nsecond\nthird\r",
        "raw.bin": b"\x00\xff\x01",
    }
    for name, data in files.items():
        (src / name).write_bytes(data)
    out = src / "review.pak.json"
    first = make_pak(src, out)
    second = make_pak(src, out)
    assert [a["path"] for a in first["anchors"]] == sorted(files)
    assert first["anchors"] == second["anchors"]
    assert first["source"]["source_hash"] == second["source"]["source_hash"]
    restored = tmp_path / "restored"
    assert cmd_pak_export(argparse.Namespace(pak_ref=str(out), output=str(restored))) == 0
    assert {name: (restored / name).read_bytes() for name in files} == files


def test_reference_only_and_oversize_anchors_are_streamed(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    out = tmp_path / "test.pak.json"
    data = b"x" * 250_521
    path = src / "large.txt"
    path.write_bytes(data)

    def no_full_read(*args, **kwargs):
        raise AssertionError("An omitted file should not be read into one bytes object")

    monkeypatch.setattr(type(path), "read_bytes", no_full_read)
    for include, limit in [(False, len(data)), (True, 47)]:
        anchor = make_pak(src, out, include, limit)["anchors"][0]
        assert anchor["source_hash"] == hashlib.sha256(data).hexdigest()
        assert anchor["bytes"] == len(data)
        assert not anchor["snippet_available"] and "content" not in anchor


def test_inspect_handles_vault_ids_containing_paths(monkeypatch):
    ref = "vault:src/components/card.ts#def456"
    monkeypatch.setattr(
        pak, "_inspect_vault_id", lambda value, as_json: 0 if value == ref and as_json else 1
    )
    assert pak.cmd_pak_inspect(argparse.Namespace(pak_ref=ref, json=True)) == 0


def test_archive_metadata_does_not_overwrite_embedded_pak_json(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "pak.json").write_text("{}")
    (src / "test.txt").write_text("中" * 12, encoding="utf-8")
    out = tmp_path / "bundle"
    payload = make_pak(src, out)
    assert payload["token_estimate"] == 10
    restored = tmp_path / "restored"
    assert cmd_pak_export(argparse.Namespace(pak_ref=str(out), output=str(restored))) == 0
    assert (restored / "pak.json").read_text() == "{}"
    assert json.loads((restored / "pak.manifest.json").read_text()) == payload


def test_export_reserves_anchor_directories_and_alternate_manifest_names(tmp_path):
    src = tmp_path / "src"
    (src / "pak.json").mkdir(parents=True)
    (src / "pak.json" / "cart.py").write_bytes(b"sample")
    (src / "PAK.MANIFEST.JSON").write_bytes(b"first")
    (src / "pak.manifest.2.json").write_bytes(b"second")
    out = tmp_path / "export.pak"
    payload = make_pak(src, out)
    restored = tmp_path / "restored"
    assert cmd_pak_export(argparse.Namespace(pak_ref=str(out), output=str(restored))) == 0
    assert (restored / "pak.json" / "cart.py").read_bytes() == b"sample"
    assert (restored / "PAK.MANIFEST.JSON").read_bytes() == b"first"
    assert (restored / "pak.manifest.2.json").read_bytes() == b"second"
    assert json.loads((restored / "pak.manifest.3.json").read_text()) == payload


def test_export_checks_declared_checksum_before_writing_content(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("f()")
    out = tmp_path / "test.pak.json"
    payload = make_pak(src, out)
    payload["anchors"][0]["content"] = "g()"
    out.write_text(json.dumps(payload))
    restored = tmp_path / "restored"
    assert cmd_pak_export(argparse.Namespace(pak_ref=str(out), output=str(restored))) == 1
    assert not list(restored.iterdir())


@pytest.mark.parametrize(
    "bad", [b"[]", b'{"anchors": [123]}', b'{"scope": 7}', b'{"checksum": 222}', b"\xff"]
)
def test_invalid_archive_reports_failure_with_structured_inspect_output(tmp_path, capsys, bad):
    path = tmp_path / "bad.pak.json"
    path.write_bytes(bad)
    args = argparse.Namespace(pak_ref=str(path), output=str(tmp_path / "out"), json=True)
    assert pak.cmd_pak_inspect(args) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_pak_file"
    assert cmd_pak_export(args) == 1
