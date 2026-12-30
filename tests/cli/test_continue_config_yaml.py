# SPDX-License-Identifier: Apache-2.0
"""Continue reads config.json only if there is no config.yaml beside it."""

from __future__ import annotations

import json
import os
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from tokenpak import _offline_repair as repair
from tokenpak.cli.commands import integrate, uninstall
from tokenpak.cli.commands.doctor import verify_integration_target

URL = "http://localhost:8766"
YAML = b"# mine\nname: x\nversion: 1.0.0\nschema: v1\nmodels: &all\n  - name: a\n"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TOKENPAK_") or name.endswith(("_BASE_URL", "_API_BASE")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    for name in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    folder = tmp_path / ".continue"
    folder.mkdir()
    return folder


def run(**more):
    options = {"client": "continue", "proxy_url": URL, "apply": False, "revert": False}
    return integrate.run_integrate(Namespace(**{**options, "all": False, **more}))


def files(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir()}


@pytest.mark.parametrize("old", [None, b"{}\n", b"{broken"])
@pytest.mark.parametrize("url", [URL, "http://127.0.0.1:9000/"])
def test_a_config_yaml_stops_the_installation(folder, capsys, old, url):
    (folder / "config.yaml").write_bytes(YAML)
    if old is not None:
        (folder / "config.json").write_bytes(old)
    before = files(folder)
    assert run(apply=True, proxy_url=url) == 1
    out = capsys.readouterr().out
    assert files(folder) == before
    assert "Nothing was changed" in out and "Applied" not in out

    # The text can be copied: it starts at the first column.
    block = out[out.index("\nmodels:\n") : out.index("\n\nIf the file already")]
    assert yaml.safe_load(block)["models"] == [
        {
            "name": entry["title"],
            "provider": entry["provider"],
            "model": entry["model"],
            "apiBase": url.rstrip("/") + "/v1",
        }
        for entry in json.loads(repair.installed("continue", b"{}", url))["models"]
    ]
    preview = integrate._preview_continue(url)
    assert "Cannot apply" in preview and "config.yaml" in preview


def test_an_active_route_ends_with_a_config_yaml(folder, monkeypatch, capsys):
    assert run(apply=True) == 0
    assert "deprecated" in capsys.readouterr().out
    assert run(apply=True) == 0
    assert "no changes. Continue calls config.json deprecated" in capsys.readouterr().out
    assert verify_integration_target("continue", URL)[0]
    assert repair.main(["--client", "continue"]) == 0
    assert "note" not in json.loads(capsys.readouterr().out)["routes"][0]

    (folder / "config.yaml").write_bytes(YAML)
    ok, message = verify_integration_target("continue", URL)
    assert not ok and "ignores the config.json" in message

    assert run(default="status", json=True) == 0
    status = json.loads(capsys.readouterr().out)["inspect"]
    assert status["actual_routing"] == "unknown" and status["legacy_leftovers"] == []
    assert any("not active" in warning for warning in status["warnings"])

    assert repair.main(["--client", "continue"]) == 0
    assert "have no effect" in json.loads(capsys.readouterr().out)["routes"][0]["note"]
    steps = uninstall._local_route_steps(uninstall._find_local_routes())
    assert "have no effect" in steps[0]

    # The way back stays open.
    assert run(revert=True) == 0
    assert "tokenpak" not in (folder / "config.json").read_text()
    assert (folder / "config.yaml").read_bytes() == YAML


def test_the_question_does_not_claim_an_effect(folder, monkeypatch, capsys):
    (folder / "config.yaml").write_bytes(YAML)
    (folder / "config.json").write_bytes(repair.installed("continue", b"{}", URL, 1))
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    repair.ask_unproven(repair.find_unproven("continue"), uninstalling=True)
    out = capsys.readouterr().out
    assert out.count("Your answer changes nothing for Continue now.") == 3
    assert "cannot connect" not in out and "loses the model" not in out


def test_the_printed_instructions_name_the_file_that_continue_reads(folder, capsys):
    text = integrate._instr_continue(URL)
    assert "config.yaml" in text and text.count(f"apiBase: {URL}/v1") == 3


@pytest.mark.parametrize("url", [URL, "https://gateway.invalid/x"])
def test_the_old_form_without_v1_is_corrected_and_undone(folder, capsys, url):
    """Continue adds only ``messages`` to the address, and TokenPak has no such path."""
    prior = b'{"models": [], "mine": 1.50}'
    path = folder / "config.json"
    backup = folder / "config.json.bak.1000"
    backup.write_bytes(prior)
    old = repair.installed("continue", prior, url, 1)
    bases = [entry["apiBase"] for entry in json.loads(old)["models"]]
    assert bases == [url, url, url + "/v1"]
    path.write_bytes(old)
    if url == URL:
        record = repair._entry("continue", backup, url, old, form=1)
    else:
        record = {
            "client": "continue",
            "version": 1,
            "state": "custom",
            "backup": backup.name,
            "before": repair._hash(prior),
            "after": repair._hash(old),
        }
    receipt = repair._paths("continue")[1]
    receipt.write_bytes(repair._json(record))
    ok, message = verify_integration_target("continue", url)
    assert not ok and "/v1" in message

    assert run(apply=True, proxy_url=url) == 0
    models = json.loads(path.read_bytes())["models"]
    assert [entry["apiBase"] for entry in models] == [url + "/v1"] * 3
    assert json.loads(receipt.read_bytes())["version"] == 2
    assert verify_integration_target("continue", url)[0]
    assert run(revert=True) == 0
    assert path.read_bytes() == prior


def test_an_old_receipt_can_still_be_undone(folder):
    path = folder / "config.json"
    old = repair.installed("continue", b"", URL, 1)
    path.write_bytes(old)
    record = repair._entry("continue", None, URL, old, form=1)
    repair._paths("continue")[1].write_bytes(repair._json(record))
    assert run(revert=True) == 0
    assert path.read_bytes() == b"{}\n"
