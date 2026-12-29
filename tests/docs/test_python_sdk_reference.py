# SPDX-License-Identifier: Apache-2.0
"""The reference must describe the installed exports and contain runnable examples."""

from __future__ import annotations

import importlib
import inspect
import os
import re
import runpy
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "generate_api_reference.py"
PAGE = ROOT / "docs" / "API_REFERENCE.md"
CONTENT = PAGE.read_text(encoding="utf-8")
EXAMPLES = re.findall(r"^`{3}python\n(.*?)^`{3}$", CONTENT, flags=re.M | re.S)


def test_generated_page_matches_this_checkout():
    generator = runpy.run_path(str(SCRIPT))
    assert generator["build_markdown"]() == CONTENT
    assert not re.search(r" at 0x[0-9A-Fa-f]+>", CONTENT)
    assert "from tokenpak.pack import" not in CONTENT


def test_every_export_can_be_imported_and_looked_up():
    for namespace in ("tokenpak", "tokenpak.sdk"):
        package = importlib.import_module(namespace)
        for name in package.__all__:
            if name.startswith("_"):
                continue
            env = {}
            exec(f"from {namespace} import {name}", env)
            value = env[name]
            assert value is not None
            assert f"`{namespace}.{name}`" in CONTENT
            if inspect.isclass(value):
                for method, descriptor in vars(value).items():
                    if method.startswith("_"):
                        continue
                    if isinstance(
                        descriptor, (classmethod, staticmethod, property)
                    ) or inspect.isfunction(descriptor):
                        assert any(
                            f"#### `{label}.{method}`" in CONTENT
                            for label in (value.__name__, name)
                        ), (namespace, name, method)


def test_signature_rendering_preserves_call_conventions():
    signature = runpy.run_path(str(SCRIPT))["signature"]

    async def example(self, pos: int, /, text="x", *, flag=False, **kw) -> str:
        return text

    assert signature("example", example, bound=True) == (
        "await example(pos: int, /, text='x', *, flag=False, **kw) -> str"
    )


def test_other_imports_exist_and_their_guides_show_them():
    rows = re.findall(r"^\| `(tokenpak\.[\w.]+)` \((.+)\) \| \[.+\]\((.+)\) \|$", CONTENT, re.M)
    assert len(rows) >= 5
    for module, names, guide in rows:
        text = (PAGE.parent / guide).read_text(encoding="utf-8")
        assert f"from {module} import" in text
        for name in re.findall(r"`(\w+)`", names):
            assert getattr(importlib.import_module(module), name)
            assert name in text


def test_reference_has_separate_offline_examples():
    assert len(EXAMPLES) >= 7
    assert "await client.forecast(" in CONTENT
    assert "HandoffWire.from_wire(" in CONTENT


@pytest.mark.parametrize(
    "snippet", EXAMPLES, ids=[f"example-{i + 1}" for i in range(len(EXAMPLES))]
)
def test_example_runs_without_network(snippet, tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TOKENPAK_PROXY_AUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    def offline(*args, **kwargs):
        pytest.fail("The reference example attempted a network operation.")

    connect = socket.socket.connect

    def local_pair(sock, address):
        # Windows implements the asyncio wakeup socket pair via loopback.
        if (
            sys.platform == "win32"
            and isinstance(address, tuple)
            and address[0] in ("127.0.0.1", "::1")
        ):
            return connect(sock, address)
        offline()

    monkeypatch.setattr(socket.socket, "connect", local_pair)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    numbered = "\n" * CONTENT[: CONTENT.index(snippet)].count("\n") + snippet
    exec(compile(numbered, str(PAGE), "exec", dont_inherit=True), {"__name__": "__main__"})


@pytest.mark.timeout(180)
def test_check_mode_does_not_create_or_rewrite_files(tmp_path):
    target = tmp_path / "review" / "SDK page.md"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "TOKENPAK_HOME": str(tmp_path),
        "PYTHONUTF8": "1",
    }

    def generate(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--out", str(target), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=45,
        )

    stale = generate("--check")
    assert stale.returncode == 1 and "Stale reference" in stale.stderr
    assert not target.parent.exists()
    result = generate()
    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8") == CONTENT
    result = generate("--check")
    assert result.returncode == 0, result.stderr
    target.write_text("manual edit", encoding="utf-8")
    assert generate("--check").returncode == 1
    assert target.read_text(encoding="utf-8") == "manual edit"
