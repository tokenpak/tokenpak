# SPDX-License-Identifier: Apache-2.0
"""CLI display preserves Unicode and escapes undecodable filesystem names."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow

_ROOT = Path(__file__).resolve().parents[2]
_CASES = {
    "home_path": ("home", "path"),
    "home_explain": ("home", "explain"),
    "config_show": ("config", "show"),
    "config_path": ("config", "path"),
    "config_validate": ("config", "validate"),
    "version": ("version",),
    "config_doctor": ("config", "doctor"),
    "config_doctor_verbose": ("config", "doctor", "--verbose"),
    "config_doctor_quiet": ("config", "doctor", "--quiet"),
    "validate_existing": ("validate", "{file}"),
    "validate_missing": ("validate", "{file}"),
    "compress_existing": ("compress", "--file", "{file}", "--verbose"),
    "preview_missing": ("preview", "--file", "{file}"),
    "preview_invalid_json": ("preview", "--file", "{file}"),
    "preview_existing_verbose": ("preview", "--file", "{file}", "--verbose"),
    "config_validate_corrupt": ("config", "validate"),
    "config_validate_modern": ("config", "validate"),
    "config_validate_modern_corrupt": ("config", "validate"),
    "version_locked": ("version",),
    "config_init": ("config", "init"),
    "config_init_existing": ("config", "init"),
}


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _run(home, args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_PORT="1",
        PYTHONIOENCODING="utf-8:strict",
        PYTHONPATH=str(_ROOT),
    )
    # These diagnostics must not inspect a developer's provider configuration.
    for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        env.pop(key, None)
    return subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=30,
    )


def _prepare(root, name, case):
    file_case = any("{file}" in arg for arg in _CASES[case])
    home = root / ("home" if file_case else f"home-{name}")
    home.mkdir(parents=True)
    path = home / f"folder-{name}" / f"file-{name}.json"
    if file_case:
        path.parent.mkdir()
        if not case.endswith("missing"):
            path.write_text("{}" if case == "validate_existing" else "not json", encoding="utf-8")
            if case == "preview_existing_verbose":
                path.write_text(
                    '[{"role": "user", "content": "A café with a quiet reading room."}]',
                    encoding="utf-8",
                )
    config = home / ".tpk"
    if case in {"config_doctor_quiet", "config_validate_corrupt"}:
        config.mkdir()
        filename = "config.yaml" if case == "config_doctor_quiet" else "config.json"
        (config / filename).write_text("{broken", encoding="utf-8")
    elif case in {"config_validate_modern", "config_init_existing"}:
        _write_json(config / "config.yaml", {"port": 1})
    elif case == "config_validate_modern_corrupt":
        config.mkdir()
        (config / "config.yaml").write_text("{broken", encoding="utf-8")
    elif case == "version_locked":
        _write_json(home / "vault" / "System" / "tokenpak.lock.json", {"proxyVersion": name})
    return home, [arg.replace("{file}", str(path)) for arg in _CASES[case]]


def _assert_clean(result):
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    assert "UnicodeEncodeError" not in output, output


@pytest.fixture(params=["unicode", "undecodable"])
def path_name(request, tmp_path):
    if request.param == "unicode":
        return "café"
    if os.name != "posix":
        pytest.skip("Undecodable byte names require a POSIX filesystem")
    name = os.fsdecode(b"name\xff")
    try:
        probe = tmp_path / name
        probe.mkdir()
        assert os.fsencode(probe.name) == b"name\xff"
        assert name in os.listdir(tmp_path)
    except (OSError, UnicodeError) as exc:
        pytest.skip(f"Filesystem refuses undecodable byte names: {exc!r}")
    return name


@pytest.mark.parametrize("case", _CASES)
def test_cli_path_display(tmp_path, path_name, case):
    ascii_home, ascii_args = _prepare(tmp_path / "ascii", "plain", case)
    baseline = _run(ascii_home, ascii_args)
    _assert_clean(baseline)
    home, args = _prepare(tmp_path / "named", path_name, case)
    result = _run(home, args)
    _assert_clean(result)
    assert result.returncode == baseline.returncode, result.stdout + result.stderr
    if case == "preview_existing_verbose":
        assert baseline.returncode == result.returncode == 0
        source = args[2].encode("utf-8", "backslashreplace").decode("utf-8")
        content = Path(args[2]).read_bytes()
        provenance = result.stdout.split("  Measurement provenance:\n", 1)[1].splitlines()
        assert provenance[0] == f"    Input          {source} ({len(content):,} bytes)"
        assert provenance[1] == f"    Input SHA-256  {hashlib.sha256(content).hexdigest()}"
        assert [line.split()[0] for line in provenance[2:]] == ["Tokenizer", "Stages", "TokenPak"]
    expected = "café" if path_name == "café" else r"name\udcff"
    assert expected in result.stdout + result.stderr


@pytest.mark.parametrize("command", [("config", "show"), ("home", "explain"), ("version",)])
@pytest.mark.parametrize("value", ["café", "value\ud800x\udcff"])
def test_config_values_display_only(tmp_path, command, value):
    home = tmp_path / "home"
    home.mkdir()
    config = home / ".tpk" / "config.json"
    data = {"vault_path": value, "meta": {"configVersion": value}}
    _write_json(config, data)
    _write_json(config.with_suffix(".yaml"), {"db": value})
    original = config.read_bytes()
    result = _run(home, command)
    _assert_clean(result)
    assert result.returncode == 0
    expected = "café" if value == "café" else r"value\ud800x\udcff"
    assert expected in result.stdout
    assert config.read_bytes() == original


@pytest.mark.parametrize("command", [("home", "path"), ("home", "explain"), ("config", "doctor")])
def test_json_paths_round_trip(tmp_path, path_name, command):
    home = tmp_path / f"home-{path_name}"
    home.mkdir()
    result = _run(home, (*command, "--json"))
    _assert_clean(result)
    assert result.returncode == 0
    data = json.loads(result.stdout)
    if command == ("home", "path"):
        actual = data["home"]
    elif command == ("home", "explain"):
        actual = data["home"]["value"]
    else:
        actual = data["home"]["path"]
    assert actual == str(home / ".tpk")


@pytest.mark.parametrize("mode", ["json", "raw"])
@pytest.mark.parametrize("verbose", [False, True])
def test_preview_machine_output_preserved(tmp_path, path_name, mode, verbose):
    outputs = []
    for directory, name in (("ascii", "plain"), ("named", path_name)):
        home, args = _prepare(tmp_path / directory, name, "preview_existing_verbose")
        path = Path(args[2])
        content = path.read_bytes()
        # --file must still win over a positional input, including in raw mode.
        command = [*args[:-1], "ignored positional text", f"--{mode}"]
        if verbose:
            command.append("--verbose")
        result = _run(home, command)
        _assert_clean(result)
        assert result.returncode == 0, result.stdout + result.stderr
        assert path.read_bytes() == content
        if mode == "json":
            data = json.loads(result.stdout)
            assert data["state"] == "measured"
            provenance = data["provenance"]
            assert provenance.pop("input_source") == str(path)
            assert provenance["input_sha256"] == hashlib.sha256(content).hexdigest()
            assert provenance["input_bytes"] == len(content)
            assert data.pop("duration_ms") > 0
            outputs.append(data)
        else:
            assert result.stdout.startswith("Input:     ")
            assert "\nBlocks:\n" in result.stdout
            assert "Measurement provenance" not in result.stdout
            outputs.append(result.stdout)
    assert outputs[0] == outputs[1]


def test_compress_json_source_round_trip(tmp_path, path_name):
    home, args = _prepare(tmp_path, path_name, "compress_existing")
    result = _run(home, (*args, "--json"))
    _assert_clean(result)
    assert result.returncode == 0
    assert json.loads(result.stdout)["source"] == args[2]
