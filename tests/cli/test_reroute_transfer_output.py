# SPDX-License-Identifier: Apache-2.0
"""``tokenpak reroute transfer --out`` writes a new file and never replaces one."""

import argparse
import os

import pytest

from tokenpak.cli.commands import reroute


def test_a_new_file_is_complete_and_an_existing_one_is_kept(tmp_path):
    target = tmp_path / "handoff.json"
    reroute._write_new_file(str(target), "first")
    with pytest.raises(FileExistsError):
        reroute._write_new_file(str(target), "second")
    assert target.read_text(encoding="utf-8") == "first"
    assert [p.name for p in tmp_path.iterdir()] == ["handoff.json"]


def test_a_failed_write_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        reroute._write_new_file(str(tmp_path / "handoff.json"), "text")
    assert list(tmp_path.iterdir()) == []


def test_without_hard_links_the_file_is_still_new_only(tmp_path, monkeypatch):
    def no_links(_source, _target):
        raise OSError("not supported")

    monkeypatch.setattr(os, "link", no_links)
    target = tmp_path / "handoff.json"
    reroute._write_new_file(str(target), "first")
    with pytest.raises(FileExistsError):
        reroute._write_new_file(str(target), "second")
    assert target.read_text(encoding="utf-8") == "first"


@pytest.mark.parametrize("action", ["confirm", "retrieve"])
def test_an_existing_output_is_refused_before_the_transfer(tmp_path, monkeypatch, capsys, action):
    from tokenpak.proxy import _handoff_transfer

    def never(*_args, **_kwargs):
        raise AssertionError("the transfer started")

    monkeypatch.setattr(_handoff_transfer, "confirm_held_transfer", never)
    monkeypatch.setattr(_handoff_transfer, "retrieve_committed_transfer", never)
    target = tmp_path / "handoff.json"
    target.write_text("mine", encoding="utf-8")
    args = argparse.Namespace(hold_id="tpg_1", out=str(target), json=False, **{action: True})
    assert reroute._cmd_reroute_transfer(args) == 1
    assert "already exists" in capsys.readouterr().err
    assert target.read_text(encoding="utf-8") == "mine"
