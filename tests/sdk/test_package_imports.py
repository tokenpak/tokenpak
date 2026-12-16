# SPDX-License-Identifier: Apache-2.0
"""The local CLI and package introspection must work before loading HTTP adapters."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


def test_sdk_import_and_discovery_need_no_3rd_party_packages():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            """
import json, sys
sys.path.insert(0, sys.argv[1])
import tokenpak.sdk as sdk
listed = dir(sdk)
print(json.dumps({
    'http': 'httpx' in sys.modules,
    'adapters': [m for m in sys.modules if m.startswith('tokenpak.sdk.')],
    'exports': set(sdk.__all__).issubset(listed),
    'unknown': hasattr(sdk, 'an_unknown_name'),
}))
""",
            str(root),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert json.loads(result.stdout) == {
        "http": False,
        "adapters": [],
        "exports": True,
        "unknown": False,
    }


def test_sdk_exports_are_identical_to_their_definitions():
    import tokenpak.sdk as sdk

    for name in sdk.__all__:
        value = getattr(sdk, name)
        if name in sdk._EXPORTS:
            module = importlib.import_module("tokenpak.sdk." + sdk._EXPORTS[name])
            assert value is getattr(module, name)
        else:
            assert value is importlib.import_module("tokenpak.sdk." + name)
        assert getattr(sdk, name) is value
        assert vars(sdk)[name] is value

    with pytest.raises(AttributeError, match="an_unknown_name"):
        getattr(sdk, "an_unknown_name")


def test_package_and_submodule_imports_share_class_identity():
    from tokenpak import TokenPakClient as public
    from tokenpak.sdk import TokenPakClient as unified
    from tokenpak.sdk.client import TokenPakClient as direct

    assert direct is public is unified


def test_local_cli_help_works_without_third_party_packages():
    result = subprocess.run(
        [sys.executable, "-E", "-S", "-B", "-m", "tokenpak.sdk", "--help"],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "--task" in result.stdout
    assert "--log" in result.stdout
    assert "--report-only" in result.stdout
