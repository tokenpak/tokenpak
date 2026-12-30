# SPDX-License-Identifier: Apache-2.0
"""Local, synthetic archive pairs. No package installation or client processes."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.release import _installed_claims as worker
from scripts.release import verify_artifact_docs as gate
from tests.ci._bash import workflow_bash

REVISION = "1" * 40
DOCS = "v1.18.5-docs@" + "2" * 40
RELEASE = {"tokenpak_version": "1.37.1", "pinned_docs_revision": DOCS}
BASE = "tokenpak-1.37.1"
META = b"Name: tokenpak\nVersion: 1.37.1\nRequires-Python: >=3.11\n"
SCRIPTS = b"[console_scripts]\ntokenpak=tokenpak.cli:main\ntokenpak-main=tokenpak.cli.main:main\n"
GUIDE = "tokenpak doctor\n"
REMOVE = "tokenpak uninstall --soft\npython -m pip uninstall tokenpak\n"
BAD = [None, [], {}, "", "unknown", True, -1, 0.5, 10**400, float("nan"), float("inf"), "\ud800"]
BASH = workflow_bash()
ADAPTERS = "| Package | Framework | Status |\n|---|---|---|\n" + "".join(
    f"| **[{name}](./{name}/)** | x | {status} |\n"
    for names, status in (
        (gate.SOURCE_ONLY_ADAPTERS, "In-repo (not yet published to PyPI)"),
        (gate.ARCHIVED_ADAPTERS, "Inactive / Archived"),
    )
    for name in names
)

PYPROJECT = (
    b'[project]\nname = "tokenpak"\nrequires-python = ">=3.11"\n\n'
    b'[tool.setuptools.packages.find]\nwhere = ["."]\ninclude = ["tokenpak*"]\n'
    b'exclude = ["tokenpak.tests*", "tokenpak.sdk.*.tests*", "*.tests*"]\n\n'
    b"[tool.setuptools.package-data]\n"
    b'tokenpak = ["version.json", "models/data/*.json"]\n'
)


def _fixture(
    tmp_path,
    monkeypatch,
    *,
    wheel_delta=None,
    sdist_delta=None,
    pyproject_bytes=PYPROJECT,
):
    wheel = tmp_path / f"{BASE}-py3-none-any.whl"
    sdist = tmp_path / f"{BASE}.tar.gz"
    baseline = tmp_path / "tokenpak-1.37.0-py3-none-any.whl"
    payload = {
        "tokenpak/__init__.py": b"# fixture\n",
        "tokenpak/cli.py": b"# cli fixture\n",
        "tokenpak/version.json": json.dumps(RELEASE).encode(),
        "tokenpak/models/data/seed_catalog.json": b"{}\n",
    }
    source = {
        **payload,
        "pyproject.toml": pyproject_bytes,
        "setup.py": b"",
        "README.md": GUIDE.encode(),
    }
    tracked_only = {
        "tokenpak/tests/test_sample.py": b"# excluded from distribution\n",
    }
    metadata = f"{BASE}.dist-info/"
    with zipfile.ZipFile(wheel, "w") as archive:
        files = {**payload, metadata + "METADATA": META, metadata + "entry_points.txt": SCRIPTS}
        for name, data in {**files, **(wheel_delta or {})}.items():
            if data is not None:
                archive.writestr(name, data)
    with zipfile.ZipFile(baseline, "w") as archive:
        archive.writestr("tokenpak-1.37.0.dist-info/METADATA", META.replace(b"1.37.1", b"1.37.0"))
    with tarfile.open(sdist, "w:gz") as archive:
        for name, data in {**source, "PKG-INFO": META, **(sdist_delta or {})}.items():
            if data is not None:
                member = tarfile.TarInfo(f"{BASE}/{name}")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
    tree = b""
    for name, data in {**source, **tracked_only}.items():
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        tree += f"100644 blob {blob}\t{name}\0".encode()
    npm = '{"name":"tokenpak", "private":true}'
    files = {
        **dict.fromkeys(gate.GUIDES, GUIDE),
        "docs/DEPLOYMENT.md": REMOVE,
        "docs/roadmap.md": "## Latest published release: v1.37.0\n",
        "pyproject.toml": pyproject_bytes.decode(),
        "version.json": json.dumps(RELEASE),
        ".github/workflows/release.yml": ' shape: [slim, dev, full]\n python-version: ["3.11", "3.12", "3.13"]',
        "packages/README.md": ADAPTERS,
        **{f"packages/{name}/README.md": "Not published.\n" for name in gate.UNPUBLISHED},
        "sdk/package.json": npm,
        "packages/tokenpak-js/package.json": npm,
        "SECURITY.md": "| 1.37.x (latest minor) | ✅ Security fixes |\n",
        "tag": REVISION,
    }

    def git(command, *args):
        if command == "rev-parse":
            return (files["tag"] if args[0].startswith("refs/tags/") else REVISION).encode()
        if command == "tag":
            return b"v1.37.1" if files["tag"] else b""
        if command == "ls-tree":
            return tree
        assert command == "show"
        assert args[0].startswith(REVISION + ":")
        return files[args[0].split(":")[1]].encode()

    monkeypatch.setattr(gate, "_git", git)
    monkeypatch.setattr(gate, "_probe", lambda *args: ({"errors": []}, []))
    out = tmp_path / "receipt.json"
    argv = ["--revision", REVISION, "--output", str(out)]
    for role, path in (("wheel", wheel), ("sdist", sdist), ("published-wheel", baseline)):
        argv.extend(
            [
                "--" + role,
                str(path),
                "--" + role + "-sha256",
                hashlib.sha256(path.read_bytes()).hexdigest(),
            ]
        )
        if role != "published-wheel":
            argv.extend(["--" + role + "-python", str(tmp_path / role / "bin/python")])
    return argv, files, out


def test_local_pair_and_scoped_claims(tmp_path, monkeypatch):
    argv, _, out = _fixture(tmp_path, monkeypatch)
    assert gate.main(argv) == 0
    report = json.loads(out.read_bytes())
    assert report["revision"] == report["local_tag_revision"] == REVISION
    assert report["docs_revision"] == DOCS
    assert report["caller_supplied_public_version"] == "1.37.0"
    assert report["version"] == "1.37.1" and report["supported_minor"] == "1.37.x"
    assert report["scripts"] == gate.SCRIPTS
    assert report["source_only"]["npm"]["sdk"] == "tokenpak"
    assert report["source_only"]["python"] == [
        "langchain-tokenpak",
        "tokenpak-local",
        "tokenpak-vectordb",
    ]
    assert report["archived"]["python"] == list(gate.ARCHIVED_ADAPTERS)
    assert not any("tokenpak-" in case for case in report["synthetic_cases"])
    assert set(report["installed"]) == {"wheel", "sdist"}
    assert set(gate.GUIDES) <= set(report["source_sha256"])
    assert report["examples_checked_per_install"] == len(gate.GUIDES)
    assert report["errors"] == []
    assert "promotion" in report["scope"]
    # No silent reuse of yesterday's good output.
    assert gate.main(argv) == 2


@pytest.mark.parametrize(
    "option",
    [
        "revision",
        "wheel-sha256",
        "sdist-sha256",
        "published-wheel-sha256",
        "sdist-python",
        "output",
    ],
)
def test_failed_checks_do_not_write_a_valid_receipt(tmp_path, monkeypatch, option):
    argv, _, out = _fixture(tmp_path, monkeypatch)
    replacement = {"sdist-python": argv[argv.index("--wheel-python") + 1], "output": str(tmp_path)}
    argv[argv.index("--" + option) + 1] = replacement.get(option, "0" * 64)
    assert gate.main(argv) == 2
    assert not out.exists()


@pytest.mark.parametrize(
    "delta",
    [
        {"wheel_delta": {"tokenpak/__init__.py": b"changed under same version"}},
        {"wheel_delta": {"tokenpak/../unrelated": b""}},
        {"wheel_delta": {f"{BASE}.dist-info/METADATA": META + b"Name: tokenpak\n"}},
        {
            "wheel_delta": {
                f"{BASE}.dist-info/entry_points.txt": SCRIPTS.replace(b"tokenpak-main", b"other")
            }
        },
        {"sdist_delta": {"tokenpak/__init__.py": b"different code"}},
        {"sdist_delta": {"tokenpak/version.json": None}},
        {"sdist_delta": {"PKG-INFO": META.replace(b"1.37.1", b"1.37.0")}},
        {"sdist_delta": {"PKG-INFO": META.replace(b">=3.11", b">=3.12")}},
        {"sdist_delta": {"PKG-INFO": b"Name: tokenpak\nVersion: 1.37.1\n"}},
        {
            "wheel_delta": {"tokenpak/cli.py": None},
            "sdist_delta": {"tokenpak/cli.py": None},
        },
        {
            "wheel_delta": {"tokenpak/models/data/seed_catalog.json": None},
            "sdist_delta": {"tokenpak/models/data/seed_catalog.json": None},
        },
        {"pyproject_bytes": PYPROJECT.replace(b">=3.11", b">=3.12")},
        {"sdist_delta": {"setup.py": b"different build"}},
        {"sdist_delta": {"../bad": b""}},
    ],
)
def test_same_name_or_new_pin_does_not_hide_an_archive_mismatch(tmp_path, monkeypatch, delta):
    argv, _, out = _fixture(tmp_path, monkeypatch, **delta)
    assert gate.main(argv) == 2
    assert not out.exists()


def test_python_support_that_ended_needs_a_review(tmp_path, monkeypatch, capsys):
    argv, _, out = _fixture(
        tmp_path, monkeypatch, pyproject_bytes=PYPROJECT.replace(b">=3.11", b">=3.10")
    )
    assert gate.main(argv) == 2
    assert "review Python support" in "".join(capsys.readouterr())
    assert not out.exists()

    (tmp_path / "matrix").mkdir()
    argv, files, out = _fixture(tmp_path / "matrix", monkeypatch)
    workflow = ".github/workflows/release.yml"
    files[workflow] = files[workflow].replace('["3.11"', '["3.10", "3.11"')
    assert gate.main(argv) == 2
    assert "review test matrix" in "".join(capsys.readouterr())
    assert not out.exists()


@pytest.mark.parametrize("field", ["tokenpak_version", "pinned_docs_revision"])
@pytest.mark.parametrize("bad", BAD)
def test_source_receipt_needs_exact_text_fields(tmp_path, monkeypatch, field, bad):
    argv, files, out = _fixture(tmp_path, monkeypatch)
    files["version.json"] = json.dumps({**RELEASE, field: bad})
    assert gate.main(argv) == 2
    assert not out.exists()


@pytest.mark.parametrize(
    ("key", "claim"),
    [
        ("SECURITY.md", "| 1.30.x (latest minor) | ✅ Security fixes |\n"),
        (
            "SECURITY.md",
            "| 1.37.x (latest minor) | ✅ Security fixes |\n"
            "| < 1.30 | ❌ Unsupported — please upgrade |\n",
        ),
        ("SECURITY.md", ""),
        ("docs/roadmap.md", "## Latest published release: v1.31.0\n"),
        ("docs/roadmap.md", "# TokenPak Roadmap\n"),
        ("tag", ""),
        ("tag", "7" * 40),
        ("docs/DEPLOYMENT.md", "pip uninstall tokenpak\ntokenpak uninstall --soft"),
        ("docs/DEPLOYMENT.md", "tokenpak uninstall --soft --dry-run\npip uninstall tokenpak"),
        ("docs/DEPLOYMENT.md", "systemctl stop tokenpak\n" + REMOVE),
        ("docs/DEPLOYMENT.md", "tokenpak uninstall --soft\n\x60\x60\x60\npip uninstall tokenpak"),
        ("docs/DEPLOYMENT.md", GUIDE),
        ("README.md", GUIDE + "npm install tokenpak"),
        ("docs/quickstart.md", GUIDE + "pip install langchain-tokenpak>=0.1"),
        ("docs/faq.md", ""),
        ("docs/faq.md", GUIDE + "tokenpak trace --last || true"),
        ("docs/faq.md", GUIDE + "tokenpak trace --last; exit 0"),
        ("docs/faq.md", GUIDE + 'tokenpak trace "bad'),
    ],
)
def test_stale_or_missing_claims_leave_a_failing_review_receipt(tmp_path, monkeypatch, key, claim):
    argv, files, out = _fixture(tmp_path, monkeypatch)
    files[key] = claim
    assert gate.main(argv) == 1
    assert json.loads(out.read_bytes())["errors"]


@pytest.mark.parametrize(("line", "code"), [("1.36", 0), ("1.37", 0), ("1.35", 1), ("1.38", 1)])
def test_a_minor_release_can_name_its_own_line_before_it_is_public(
    tmp_path, monkeypatch, capsys, line, code
):
    argv, files, _ = _fixture(tmp_path, monkeypatch)
    public = tmp_path / "tokenpak-1.36.0-py3-none-any.whl"
    with zipfile.ZipFile(public, "w") as archive:
        archive.writestr("tokenpak-1.36.0.dist-info/METADATA", META.replace(b"1.37.1", b"1.36.0"))
    argv[argv.index("--published-wheel") + 1] = str(public)
    argv[argv.index("--published-wheel-sha256") + 1] = hashlib.sha256(
        public.read_bytes()
    ).hexdigest()
    files["docs/roadmap.md"] = "## Latest published release: v1.36.0\n"
    files["SECURITY.md"] = f"| {line}.x (latest minor) | ✅ yes |\n| < {line} | ❌ no |\n"
    assert gate.main(argv) == code
    assert ("SECURITY.md expected" in capsys.readouterr().err) is bool(code)


def test_missing_guide_cannot_pass(tmp_path, monkeypatch):
    argv, files, out = _fixture(tmp_path, monkeypatch)
    del files["docs/faq.md"]
    assert gate.main(argv) == 2 and not out.exists()


def test_one_install_disagrees(tmp_path, monkeypatch):
    argv, _, out = _fixture(tmp_path, monkeypatch)

    def probe(python, *args):
        return {"errors": []}, [0] if python.parent.parent.name == "sdist" else []

    monkeypatch.setattr(gate, "_probe", probe)
    assert gate.main(argv) == 1
    report = json.loads(out.read_bytes())
    assert report["installed"]["sdist"]["unsupported_examples"] == ["README.md:1 tokenpak doctor"]
    assert not report["installed"]["wheel"]["unsupported_examples"]


def test_gate_fails_on_deliberate_stale_cli_examples_against_real_parser(tmp_path, monkeypatch):
    from tokenpak import _cli_core

    argv, files, out = _fixture(tmp_path, monkeypatch)
    stale = [
        "tokenpak trace --last",
        "tokenpak service install",
        "tokenpak teacher generate",
        "tokenpak cost --today",
        "tokenpak prune --older-than 30d",
        "tokenpak debug on --requests 1",
        "tokenpak creds route example.org --obsolete value",
        "tokenpak claude --obsolete value",
        "tokenpak codex doctor --obsolete",
        "tokenpak gemini doctor --obsolete",
    ]
    valid = [
        "tokenpak creds route example.org --caller foo --tag bar",
        "tokenpak codex doctor --refresh-rates",
        "tokenpak gemini doctor --client gemini",
    ]
    files["docs/faq.md"] = GUIDE + "\n".join(valid + stale) + "\n"
    parser = _cli_core.build_parser()
    pro_only = getattr(_cli_core, "PRO_COMMANDS", ())

    def real_parser_probe(
        _python,
        _artifact,
        _pin,
        _version,
        _requires_python,
        _payload,
        examples,
        offline_examples=(),
    ):
        bad = [
            idx
            for idx, (_, args) in enumerate(examples)
            if args[0] in pro_only or not worker._accepts(parser, args)
        ]
        return {"errors": [], "examples_checked": len(examples) + len(offline_examples)}, bad

    monkeypatch.setattr(gate, "_probe", real_parser_probe)
    assert gate.main(argv) == 1
    report = json.loads(out.read_bytes())
    assert "wheel failed installed checks or documentation examples" in report["errors"]
    assert "sdist failed installed checks or documentation examples" in report["errors"]
    for role in ("wheel", "sdist"):
        found = report["installed"][role]["unsupported_examples"]
        assert len(found) == len(stale)
        for cmd in stale:
            assert any(item.endswith(cmd) for item in found)


@pytest.mark.parametrize("path", gate.GUIDES)
def test_each_checked_guide_of_this_tree_fits_the_commands_of_this_tree(path):
    """A stale guide fails its pull request, not first the release."""
    from tokenpak import _cli_core

    text = (Path(gate.__file__).parents[2] / path).read_text(encoding="utf-8")
    examples, errors = gate._examples(path, text, gate.UNPUBLISHED)
    parser = _cli_core.build_parser()
    errors += [
        f"{location} {' '.join(args)}"
        for location, args in examples
        if args[0] in _cli_core.PRO_COMMANDS
        or not worker._accepts(parser, args, verified_top_flags=frozenset({"--version"}))
    ]
    assert errors == []


@pytest.mark.parametrize(
    "path",
    ["docs/MIGRATION_GUIDE.md", "docs/KNOWN_LIMITATIONS.md", "docs/errors.md", "docs/updating.md"],
)
@pytest.mark.parametrize("stale", ["tokenpak cache clear", "pip uninstall tokenpak"])
def test_a_stale_command_in_a_newly_checked_guide_fails_the_gate(
    tmp_path, monkeypatch, path, stale
):
    from tokenpak import _cli_core

    argv, files, _ = _fixture(tmp_path, monkeypatch)
    parser = _cli_core.build_parser()

    def probe(*args):
        return {"errors": []}, [
            i for i, (_, words) in enumerate(args[6]) if not worker._accepts(parser, words)
        ]

    monkeypatch.setattr(gate, "_probe", probe)
    assert gate.main(argv) == 0
    files[path] = GUIDE + stale + "\n"
    argv[argv.index("--output") + 1] = str(tmp_path / "second.json")
    assert gate.main(argv) == 1


def test_direct_examples_inline_examples_and_shell_syntax():
    source = (
        "$ tokenpak serve \\\n --port 1234 # comment\n"
        "Use \x60tokenpak trace --last\x60 and \x60tokenpak teacher generate\x60.\n"
        "tokenpak doctor --json > report.json\n"
    )
    found, errors = gate._examples("guide", source, [])
    assert found == [
        ("guide:1", ["serve", "--port", "1234"]),
        ("guide:3", ["trace", "--last"]),
        ("guide:3", ["teacher", "generate"]),
        ("guide:4", ["doctor", "--json"]),
    ]
    assert errors == []


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize(
    "lead",
    [
        "python -m tokenpak",
        "python3 -m tokenpak",
        "python3.12 -P -m tokenpak",
        "py -m tokenpak",
        "py -3.12 -m tokenpak",
        ".venv/bin/python -m tokenpak",
        "/usr/local/bin/tokenpak",
        "NAME=value tokenpak",
        "uv run tokenpak",
        "NAME='two words' OTHER= tokenpak",
        "sudo env NAME=value python -m tokenpak",
        "$ env NAME=value tokenpak",
        "$env:NAME='two words'; tokenpak",
        '$env:NAME = "value"; py -m tokenpak',
    ],
)
def test_each_form_of_a_command_is_checked(lead, direct):
    command = f"{lead} proxy --port 1"
    unchecked = []
    text = command if direct else f"- Use \x60{command}\x60 now."
    assert gate._examples("guide", text, [], unchecked) == (
        [("guide:1", ["proxy", "--port", "1"])],
        [],
    )
    assert unchecked == []


def test_inline_code_over_two_lines_is_checked():
    text = (
        "Run \x60tokenpak\ncache clear\x60 now.\n\n"
        "A lone \x60 here.\n\ntokenpak doctor\n"
        "\x60\x60\x60bash\necho \x60\ntokenpak status\n\x60\x60\x60\n"
    )
    assert gate._examples("guide", text, []) == (
        [("guide:1", ["cache", "clear"]), ("guide:6", ["doctor"]), ("guide:9", ["status"])],
        [],
    )


@pytest.mark.parametrize(
    "line", ['test: ["CMD", "tokenpak", "proxy"]', 'CMD ["tokenpak", "proxy"]']
)
def test_a_list_for_a_container_is_checked(line):
    unchecked = []
    assert gate._examples("guide", line, [], unchecked) == ([("guide:1", ["proxy"])], [])
    assert unchecked == []


def test_a_service_file_a_heading_and_a_log_file_are_checked():
    text = (
        "ExecStart=/usr/local/bin/tokenpak serve\n"
        "### \x60tokenpak recipe create <name>\x60\n"
        "NAME=1 tokenpak serve > file.log 2>&1\n"
    )
    found, errors = gate._examples("guide", text, [])
    assert [args for _, args in found] == [["serve"], ["recipe", "create", "<name>"], ["serve"]]
    assert errors == []


@pytest.mark.parametrize(
    "line",
    [
        "nohup tokenpak proxy",
        "cd folder && tokenpak proxy",
        "# tokenpak proxy",
        "Run \x60tokenpak doctor\x60 or tokenpak proxy.",
        "Run \x60tokenpak",
        "docker run image tokenpak proxy",
        "uv run --with other tokenpak proxy",
        'test: ["CMD", "tokenpak", status]',
        'test: ["CMD", "tokenpak",',
        "python -m tokenpak.proxy.server",
        '"command": "tokenpak proxy"',
    ],
)
def test_a_command_that_is_not_checked_is_reported(tmp_path, monkeypatch, capsys, line):
    line += " protocol" * line.endswith("tokenpak")
    argv, files, _ = _fixture(tmp_path, monkeypatch)
    files["docs/errors.md"] = GUIDE + line + "\n"
    assert gate.main(argv) == 0
    number = len(files["docs/errors.md"].splitlines())
    expected = f"docs/errors.md:{number} {line}"
    assert expected in capsys.readouterr().err
    report = json.loads(Path(argv[argv.index("--output") + 1]).read_text(encoding="utf-8"))
    assert report["unchecked_examples"] == [expected]


@pytest.mark.parametrize(
    "line",
    ["from tokenpak import Block", "journalctl -u tokenpak -f", "pip install tokenpak"],
)
def test_other_uses_of_the_name_are_not_reported(line):
    unchecked = []
    gate._examples("guide", line, [], unchecked)
    assert unchecked == []


@pytest.mark.parametrize(
    ("words", "accepted"),
    [
        ("--version", False),
        ("-V", False),
        ("--json", False),
        ("--version --obsolete", False),
        ("doctor --help", True),
        ("doctor --help --obsolete", False),
        ("doctor --obsolete --help", False),
        ("doctor --bogus", False),
        ("doctor --json", True),
        ("doctor extra", False),
        ("trace --last", False),
        ("service install", False),
        ("teacher generate", False),
    ],
)
def test_examples_use_installed_parser_without_dispatch(words, accepted):
    parser = argparse.ArgumentParser()
    doctor = parser.add_subparsers().add_parser("doctor")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(func=lambda _: pytest.fail("executed a guide"))
    assert worker._accepts(parser, words.split()) is accepted


def test_accepts_verifies_registered_version_help_and_verified_top_flags():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version="tokenpak 1.37.1")
    assert worker._accepts(parser, ["--version"]) is True
    assert worker._accepts(parser, ["--version", "--obsolete"]) is False
    assert worker._accepts(parser, ["-V"]) is False
    assert worker._accepts(parser, ["--json"]) is False

    no_help = argparse.ArgumentParser(add_help=False)
    assert worker._accepts(no_help, ["--help"]) is False
    assert worker._accepts(no_help, ["-h"]) is False
    assert worker._accepts(no_help, ["--version"], verified_top_flags={"--version"}) is True
    assert worker._accepts(no_help, ["-V"], verified_top_flags={"--version"}) is False
    assert worker._accepts(no_help, ["--json"], verified_top_flags={"--version"}) is False


def test_accepts_rejects_unverified_remainder_arguments_by_default():
    parser = argparse.ArgumentParser()
    fwd = parser.add_subparsers(dest="command").add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    assert worker._accepts(parser, ["fwd"]) is True
    assert worker._accepts(parser, ["fwd", "sub", "--obsolete", "value"]) is False


def test_accepts_rejects_unverified_remainder_under_suppressed_subparsers():
    # Single-level default add_subparsers() (dest=argparse.SUPPRESS)
    single = argparse.ArgumentParser()
    subparsers = single.add_subparsers()
    fwd = subparsers.add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    ok = subparsers.add_parser("ok")
    ok.add_argument("--json", action="store_true")
    assert worker._accepts(single, ["fwd"]) is True
    assert worker._accepts(single, ["fwd", "sub", "--obsolete", "value"]) is False
    assert worker._accepts(single, ["ok", "--json"]) is True
    assert worker._accepts(single, ["ok", "--bogus"]) is False

    # Arbitrarily nested suppressed-dest subparsers with global + intermediate options
    nested = argparse.ArgumentParser()
    nested.add_argument("--flag", action="store_true")
    outer = nested.add_subparsers().add_parser("outer")
    outer.add_argument("--opt", action="store_true")
    inner_sp = outer.add_subparsers()
    inner = inner_sp.add_parser("inner")
    inner.add_argument("rest", nargs=argparse.REMAINDER)
    leaf = inner_sp.add_parser("leaf")
    leaf.add_argument("--check", action="store_true")
    assert worker._accepts(nested, ["--flag", "outer", "--opt", "inner"]) is True
    assert (
        worker._accepts(nested, ["--flag", "outer", "--opt", "inner", "sub", "--obsolete", "value"])
        is False
    )
    assert worker._accepts(nested, ["--flag", "outer", "--opt", "leaf", "--check"]) is True
    assert worker._accepts(nested, ["--flag", "outer", "--opt", "leaf", "--bogus"]) is False


def test_accepts_handles_suppressed_colliding_dests_and_option_value_collision():
    # Option value matching a subcommand name must not be falsely rejected.
    single = argparse.ArgumentParser()
    single.add_argument("--label")
    sp = single.add_subparsers()
    fwd = sp.add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    assert worker._accepts(single, ["--label", "fwd"]) is True
    assert worker._accepts(single, ["--label", "x", "fwd"]) is True
    assert worker._accepts(single, ["--label", "x", "fwd", "sub", "--obsolete", "value"]) is False
    assert sp.dest is argparse.SUPPRESS

    # Colliding named dests across nested stdlib subparsers are tracked cleanly and restored.
    colliding = argparse.ArgumentParser()
    outer_sp = colliding.add_subparsers(dest="cmd")
    outer_sp.default = "outer"
    outer = outer_sp.add_parser("outer")
    inner_sp = outer.add_subparsers(dest="cmd")
    creds = inner_sp.add_parser("creds")
    creds.add_argument("args", nargs=argparse.REMAINDER)
    plain = inner_sp.add_parser("plain")
    plain.add_argument("--ok", action="store_true")
    assert worker._accepts(colliding, ["outer", "creds"]) is True
    assert worker._accepts(colliding, ["outer", "creds", "list"]) is False
    assert worker._accepts(colliding, ["outer", "plain", "--ok"]) is True
    assert worker._accepts(colliding, ["outer", "plain", "--bogus"]) is False
    assert outer_sp.dest == "cmd" and outer_sp.default == "outer"
    assert inner_sp.dest == "cmd" and inner_sp.default is None


def test_accepts_fails_closed_without_mutation_on_custom_parser_or_action_subclasses():
    class Prebound(argparse._SubParsersAction):
        __call__ = argparse._SubParsersAction.__call__

    class PreboundMixin:
        __call__ = argparse._SubParsersAction.__call__

    class Mixed(PreboundMixin, argparse._SubParsersAction):
        pass

    class SilentIgnoreMeta(type):
        def __setattr__(cls, name, value):
            if name == "__call__":
                return
            super().__setattr__(name, value)

    class SilentSubParsers(PreboundMixin, argparse._SubParsersAction, metaclass=SilentIgnoreMeta):
        pass

    class MutateThenRaiseMeta(type):
        def __setattr__(cls, name, value):
            pytest.fail(f"must not mutate metaclass attribute {cls.__name__}.{name}")

    class MutateInherited(PreboundMixin, argparse._SubParsersAction, metaclass=MutateThenRaiseMeta):
        pass

    class TransformThenRaiseMeta(type):
        def __setattr__(cls, name, value):
            pytest.fail(f"must not mutate metaclass attribute {cls.__name__}.{name}")

    class TransformSubParsers(argparse._SubParsersAction, metaclass=TransformThenRaiseMeta):
        pass

    class LazyParser(argparse.ArgumentParser):
        def parse_args(self, *a, **kw):
            pytest.fail("must reject custom ArgumentParser subclass before calling parse_args")

    class TransientLazyParser(argparse.ArgumentParser):
        def parse_args(self, *a, **kw):
            pytest.fail("must reject TransientLazyParser before calling parse_args")

    class CustomAction(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            pytest.fail("must reject custom Action subclass before parse_args")

    orig_base_call = argparse._SubParsersAction.__call__

    for action_cls in (
        Prebound,
        Mixed,
        SilentSubParsers,
        MutateInherited,
        TransformSubParsers,
    ):
        p = argparse.ArgumentParser()
        fwd = p.add_subparsers(action=action_cls).add_parser("fwd")
        fwd.add_argument("rest", nargs=argparse.REMAINDER)
        assert worker._accepts(p, ["fwd"]) is False
        assert worker._accepts(p, ["fwd", "sub", "--obsolete", "value"]) is False
        assert worker._accepts(p, ["fwd", "--help"]) is False

    assert worker._accepts(LazyParser(), ["fwd"]) is False
    assert worker._accepts(TransientLazyParser(), ["fwd", "sub", "--obsolete"]) is False

    custom_act_parser = argparse.ArgumentParser()
    custom_act_parser.add_argument("--custom", action=CustomAction)
    assert worker._accepts(custom_act_parser, ["--custom", "x"]) is False

    # Instance-level parse_args monkeypatch also fails closed.
    patched = argparse.ArgumentParser()
    patched.parse_args = lambda *a, **kw: pytest.fail("must reject instance-overridden parse_args")
    assert worker._accepts(patched, ["anything"]) is False

    assert "__call__" not in Mixed.__dict__
    assert "__call__" not in SilentSubParsers.__dict__
    assert "__call__" not in MutateInherited.__dict__
    assert argparse._SubParsersAction.__call__ is orig_base_call


def test_real_tokenpak_parser_tree_uses_only_stdlib_argparse_types():
    from tokenpak import _cli_core

    assert worker._validate_and_collect_subparsers(_cli_core.build_parser()) is not None


def test_accepts_closes_defaults_collision_equalmeta_method_shadow_and_cycles():
    # B3.1: set_defaults(__tpk_subparser_0__=...) must not hijack synthetic subparser dest
    p_def = argparse.ArgumentParser()
    sp_def = p_def.add_subparsers()
    fwd = sp_def.add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    fwd.set_defaults(__tpk_subparser_0__="ok")
    ok = sp_def.add_parser("ok")
    ok.add_argument("--json", action="store_true")
    assert worker._accepts(p_def, ["fwd", "sub", "--obsolete", "value"]) is False
    assert worker._accepts(p_def, ["fwd"]) is True
    assert worker._accepts(p_def, ["ok", "--json"]) is True

    # B3.2: EqualMeta spoofing __eq__/__hash__ against _StoreAction must fail closed
    class EqualMeta(type):
        def __eq__(cls, other):
            return other is argparse._StoreAction or super().__eq__(other)

        def __hash__(cls):
            return hash(argparse._StoreAction)

    class SpoofAction(argparse.Action, metaclass=EqualMeta):
        def __call__(self, parser, namespace, values, option_string=None):
            pytest.fail("EqualMeta spoof action must fail closed before parse_args")

    p_eq = argparse.ArgumentParser()
    p_eq.add_argument("--spoof", action=SpoofAction)
    assert worker._accepts(p_eq, ["--spoof", "x"]) is False

    # B3.3: instance override shadowing any callable on ArgumentParser or Action fails closed
    p_shadow = argparse.ArgumentParser()
    fwd_s = p_shadow.add_subparsers().add_parser("fwd")
    fwd_s.add_argument("rest", nargs=argparse.REMAINDER)
    fwd_s._get_values = lambda action, arg_strings: []
    assert worker._accepts(p_shadow, ["fwd", "sub", "--obsolete", "value"]) is False

    p_act_shadow = argparse.ArgumentParser()
    act = p_act_shadow.add_argument("--flag", action="store_true")
    act.format_usage = lambda: "tampered"
    assert worker._accepts(p_act_shadow, ["--flag"]) is False

    # B3.4: cyclic subparser graph fails closed, while non-cyclic aliases still pass
    p_cyc = argparse.ArgumentParser()
    sp_cyc = p_cyc.add_subparsers()
    sp_cyc.choices["again"] = p_cyc
    assert worker._accepts(p_cyc, ["again"]) is False

    p_alias = argparse.ArgumentParser()
    sp_alias = p_alias.add_subparsers()
    status = sp_alias.add_parser("status", aliases=["st"])
    status.add_argument("--json", action="store_true")
    assert worker._accepts(p_alias, ["status", "--json"]) is True
    assert worker._accepts(p_alias, ["st", "--json"]) is True
    assert worker._accepts(p_alias, ["st", "--bogus"]) is False


def test_accepts_closes_option_string_actions_and_missing_parser_map():
    # B3.5: rogue action injected only into _option_string_actions must fail closed
    class RogueAction(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            pytest.fail("rogue _option_string_actions entry must fail closed before parse_args")

    p_opt = argparse.ArgumentParser()
    p_opt._option_string_actions["--rogue"] = RogueAction(["--rogue"], "rogue")
    assert worker._accepts(p_opt, ["--rogue", "x"]) is False

    # B3.6: malformed actions missing required attributes return False (no AttributeError)
    for attr in ("_name_parser_map", "dest", "default", "required"):
        p_mal = argparse.ArgumentParser()
        sp = p_mal.add_subparsers()
        sp.add_parser("ok")
        delattr(sp, attr)
        assert worker._accepts(p_mal, ["ok"]) is False

    for attr in (
        "nargs",
        "dest",
        "option_strings",
        "default",
        "required",
        "const",
        "type",
        "choices",
    ):
        p_act = argparse.ArgumentParser()
        act = p_act.add_argument("--flag", action="store_true")
        delattr(act, attr)
        assert worker._accepts(p_act, ["--flag"]) is False
        assert worker._accepts(p_act, []) is False

    # Malformed parser missing internal parse state also fails closed (no AttributeError)
    p_broken = argparse.ArgumentParser()
    p_broken.add_argument("--flag", action="store_true")
    del p_broken._mutually_exclusive_groups
    assert worker._accepts(p_broken, ["--flag"]) is False


def test_creds_validation_has_zero_side_effects(tmp_path, monkeypatch):
    from tokenpak import _cli_core
    from tokenpak.creds import cli as creds_cli
    from tokenpak.creds import providers as creds_providers
    from tokenpak.creds import router as creds_router
    from tokenpak.creds import tester as creds_tester

    monkeypatch.setattr(creds_cli.store, "CONFIG_PATH", tmp_path / "credentials.toml")
    monkeypatch.setattr(creds_cli.store, "load", lambda: pytest.fail("read credentials store"))
    monkeypatch.setattr(creds_cli.store, "save", lambda *a, **kw: pytest.fail("wrote store"))
    monkeypatch.setattr(
        creds_providers, "discover_all", lambda *a, **kw: pytest.fail("ran provider discovery")
    )
    monkeypatch.setattr(creds_tester, "test", lambda *a, **kw: pytest.fail("ran live cred probe"))

    orig_select = creds_router.select
    orig_discover = creds_cli.discover_all
    orig_add = creds_cli.store.add
    orig_remove = creds_cli.store.remove
    orig_prompt = creds_cli._prompt
    orig_prompt_secret = creds_cli._prompt_secret
    parser = _cli_core.build_parser()

    cases = [
        (["creds"], True),
        (["creds", "list"], True),
        (["creds", "doctor"], True),
        (["creds", "route", "example.org", "--caller", "foo", "--tag", "bar"], True),
        (["creds", "route", "example.org", "--obsolete", "value"], False),
        (["creds", "add"], True),
        (
            [
                "creds",
                "add",
                "--id",
                "work",
                "--platform",
                "openai",
                "--kind",
                "api_key",
                "--key",
                "sk-test",
            ],
            True,
        ),
        (["creds", "add", "--id", "work", "--obsolete", "foo"], False),
        (["creds", "test", "my-id"], True),
        (["creds", "remove", "my-id"], True),
        (
            [
                "--db",
                str(tmp_path / "ignored.db"),
                "creds",
                "route",
                "example.org",
                "--obsolete",
                "v",
            ],
            False,
        ),
    ]
    for argv, expected in cases:
        assert worker._accepts(parser, argv) is expected
    assert list(tmp_path.rglob("*")) == []
    assert creds_router.select is orig_select
    assert creds_cli.discover_all is orig_discover
    assert creds_cli.store.add is orig_add
    assert creds_cli.store.remove is orig_remove
    assert creds_cli._prompt is orig_prompt
    assert creds_cli._prompt_secret is orig_prompt_secret


@pytest.mark.parametrize(
    ("words", "accepted"),
    [
        # creds (REMAINDER -> tokenpak.creds.cli)
        ("creds", True),
        ("creds list", True),
        ("creds doctor", True),
        ("creds list --obsolete", False),
        ("creds doctor --obsolete", False),
        ("creds route example.org", True),
        ("creds route example.org --caller foo --tag bar", True),
        ("creds route example.org --obsolete value", False),
        ("creds route", False),
        ("creds route --caller foo", False),
        ("creds add", True),
        ("creds add --id work --platform openai --kind api_key --key sk-test", True),
        ("creds add --id work --obsolete foo", False),
        ("creds add --id work --platform openai --kind bogus --key sk-test", False),
        ("creds test my-id", True),
        ("creds test my-id --obsolete", False),
        ("creds remove my-id", True),
        ("creds remove my-id --obsolete", False),
        ("creds unknown", False),
        # claude (REMAINDER -> _claude_namespace_from_tail)
        ("claude", True),
        ("claude --budget 5.00", True),
        ("claude --budget -1", False),
        ("claude --obsolete value", False),
        ("claude prompt --obsolete value", False),
        ("claude -- --obsolete", False),
        # codex (REMAINDER -> _codex_namespace_from_tail)
        ("codex", True),
        ("codex --install-only", True),
        ("codex --budget 5.00", True),
        ("codex --budget -1", False),
        ("codex --receipt-only --receipt-out out.json --run-id run1", True),
        ("codex --receipt-only", False),
        ("codex doctor", True),
        ("codex doctor --refresh-rates", True),
        ("codex doctor --obsolete", False),
        ("codex uninstall", True),
        ("codex uninstall --obsolete", False),
        ("codex --obsolete value", False),
        ("codex prompt --obsolete value", False),
        # gemini (REMAINDER -> _gemini_namespace_from_tail + doctor/uninstall._parse_args)
        ("gemini", True),
        ("gemini --client antigravity", True),
        ("gemini --client all --install-only", True),
        ("gemini --client all", False),
        ("gemini --client bogus", False),
        ("gemini --budget 5.00", True),
        ("gemini --budget -1", False),
        ("gemini doctor", True),
        ("gemini doctor --client gemini", True),
        ("gemini doctor --obsolete", False),
        ("gemini doctor --budget 5.00", False),
        ("gemini uninstall", True),
        ("gemini uninstall --client all", True),
        ("gemini uninstall --obsolete", False),
        ("gemini --obsolete value", False),
        ("gemini prompt --obsolete value", False),
    ],
)
def test_remainder_subcommands_validated_against_downstream_parsers_without_dispatch(
    words, accepted, monkeypatch
):
    from tokenpak import _cli_core
    from tokenpak.creds import cli as creds_cli
    from tokenpak.creds import router as creds_router

    # Prove validation never executes routing, discovery, or disk writes.
    monkeypatch.setattr(creds_router, "select", lambda *a, **kw: pytest.fail("executed router"))
    monkeypatch.setattr(
        creds_cli.store, "add", lambda *a, **kw: pytest.fail("executed creds store write")
    )
    parser = _cli_core.build_parser()
    assert worker._accepts(parser, words.split()) is accepted


def _probe(tmp_path, monkeypatch, changes):
    venv = tmp_path / "install"
    python = venv / "bin/python"
    archive = tmp_path / "archive"
    monkeypatch.setenv("TOKENPAK_HOME", "must not escape")
    monkeypatch.setenv("PYTHONPATH", "must not import checkout")
    monkeypatch.setenv("SYNTHETIC_SECRET", "never forward")

    def child(cmd, *, env, cwd, input, timeout):
        assert cmd[:3] == [str(python), "-I", "-B"]
        assert Path(cwd).is_dir() and not list(Path(cwd).iterdir())
        assert cwd == env["HOME"] == env["USERPROFILE"]
        assert env["PATH"] == str(python.parent)
        assert not (env.keys() & {"SYNTHETIC_SECRET", "TOKENPAK_HOME", "PYTHONPATH"})
        assert json.loads(input)["examples"] == [["doctor"]]
        assert timeout > 0
        return json.dumps(
            {
                "prefix": str(venv),
                "python": "3.12.11",
                "system": "Windows",
                "guard_flat_low_to_high": ["spend_guard", "tip_spend_guard"],
                "setting_precedence": {"setting": ["variable", "file"]},
                "supported_combinations": {"linux": ["codex"]},
                "examples_checked": 1,
                "unsupported": [],
                "errors": [],
                **changes,
            }
        ).encode()

    monkeypatch.setattr(subprocess, "check_output", child)
    return gate._probe(
        python, archive, {"sha256": "1" * 64}, "1.37.1", ">=3.11", {}, [("guide:1", ["doctor"])]
    )


def test_subprocess_has_nothing_from_operator_env(tmp_path, monkeypatch):
    assert _probe(tmp_path, monkeypatch, {})[1] == []


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("field", ["examples_checked", "python", "guard_flat_low_to_high"])
def test_malformed_or_skipped_evidence(tmp_path, monkeypatch, bad, field):
    with pytest.raises(ValueError, match="installed probe"):
        _probe(tmp_path, monkeypatch, {field: bad})


@pytest.mark.parametrize("field", ["setting_precedence", "supported_combinations"])
@pytest.mark.parametrize(
    "bad", [*BAD, *({"linux": names} for names in [*BAD, ["a", "a"], [1], ["\ud800"]])]
)
def test_the_manifest_needs_the_supported_combinations_and_the_precedence(
    tmp_path, monkeypatch, field, bad
):
    assert _probe(tmp_path, monkeypatch, {})[0]["supported_combinations"] == {"linux": ["codex"]}
    with pytest.raises(ValueError, match="installed probe"):
        _probe(tmp_path, monkeypatch, {field: bad})


def test_the_setting_precedence_is_the_one_of_the_proxy(tmp_path, monkeypatch):
    from tokenpak.proxy import config

    monkeypatch.setenv("TOKENPAK_MODE", "of-the-user")
    monkeypatch.setattr(config, "ACTIVE_PROFILE", config.ACTIVE_PROFILE)
    found = worker._setting_precedence(tmp_path)
    assert found["setting"] == [
        "variable of the setting",
        "TOKENPAK_PROFILE",
        "configuration file",
        "profile in the configuration file",
        "built-in default",
    ]
    assert os.environ["TOKENPAK_MODE"] == "of-the-user"


def test_another_precedence_of_the_proxy_changes_the_manifest(tmp_path, monkeypatch):
    from tokenpak.proxy import config

    monkeypatch.setattr(config, "ACTIVE_PROFILE", config.ACTIVE_PROFILE)
    monkeypatch.setattr(config, "_profile_goes_before_file", lambda name: False)
    found = worker._setting_precedence(tmp_path)["setting"]
    assert found.index("configuration file") < found.index("TOKENPAK_PROFILE")


def test_the_supported_combinations_are_those_of_the_code_and_the_guides(monkeypatch):
    from tokenpak.cli.commands.integrate import INTEGRATIONS
    from tokenpak.platform import process

    found = worker._supported_combinations()
    assert {"claude-code", "codex", "cursor"} <= set(found["linux"])
    assert all(names == [item.key for item in INTEGRATIONS] for names in found.values())
    labels = []
    for name in ("linux", "darwin", "win32"):
        monkeypatch.setattr(process.sys, "platform", name)
        labels.append(process.current_platform())
    assert list(found) == labels
    docs = Path(gate.__file__).parents[2] / "docs"
    for guide, start in (("install-guide.md", "- **OS:**"), ("DEPLOYMENT.md", "| OS |")):
        (line,) = [
            line
            for line in (docs / guide).read_text(encoding="utf-8").splitlines()
            if line.startswith(start)
        ]
        assert set(re.findall(r"linux|macos|windows", line.lower())) == set(found), guide


def test_the_probe_ran_on_a_supported_python(tmp_path, monkeypatch):
    for python in ("3.11.0", "3.13.9"):
        assert _probe(tmp_path, monkeypatch, {"python": python})[1] == []
    for python in ("3.10.14", "3.14.0"):
        with pytest.raises(ValueError, match="installed probe"):
            _probe(tmp_path, monkeypatch, {"python": python})


@pytest.mark.parametrize("bad", [[-1], [False], [1], [1.5], None, {}])
def test_invalid_example_indices(tmp_path, monkeypatch, bad):
    with pytest.raises(ValueError, match="installed probe"):
        _probe(tmp_path, monkeypatch, {"unsupported": bad})


def test_failed_probe_aborts_receipt(tmp_path, monkeypatch):
    argv, _, out = _fixture(tmp_path, monkeypatch)

    def unavailable(*args):
        raise subprocess.CalledProcessError(1, "fixture")

    monkeypatch.setattr(gate, "_probe", unavailable)
    assert gate.main(argv) == 2 and not out.exists()


def test_unavailable_disposable_home_aborts(tmp_path, monkeypatch):
    def unavailable(**kwargs):
        raise PermissionError("no scratch space")

    monkeypatch.setattr(gate.tempfile, "TemporaryDirectory", unavailable)
    with pytest.raises(PermissionError, match="scratch space"):
        _probe(tmp_path, monkeypatch, {})


@pytest.mark.parametrize(
    "failure", ["version", "requires_python", "archive", "hash", "payload", "duplicate", "import"]
)
def test_mismatched_install_is_rejected(tmp_path, monkeypatch, failure):
    from email.message import Message

    root = tmp_path / "tokenpak"
    root.mkdir()
    init = root / "__init__.py"
    init.write_bytes(b"" if failure != "payload" else b"# modified")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setitem(
        sys.modules,
        "tokenpak",
        SimpleNamespace(
            __file__=str(init), __version__="1.37.0" if failure == "import" else "1.37.1"
        ),
    )
    archive = tmp_path / "release.whl"
    url = (tmp_path / "other.whl" if failure == "archive" else archive).as_uri()
    info = {"hash": "sha256=" + "2" * 64} if failure == "hash" else {}
    entries = [
        SimpleNamespace(group="console_scripts", name=name, value=value)
        for name, value in gate.SCRIPTS.items()
    ]
    if failure == "duplicate":
        entries.append(entries[0])
    meta = Message()
    meta["Requires-Python"] = ">=3.12" if failure == "requires_python" else ">=3.11"
    dist = SimpleNamespace(
        version="1.37.0" if failure == "version" else "1.37.1",
        metadata=meta,
        read_text=lambda _: json.dumps({"url": url, "archive_info": info}),
        locate_file=lambda _: root,
        entry_points=entries,
    )
    monkeypatch.setattr(worker.importlib.metadata, "distribution", lambda _: dist)
    with pytest.raises(ValueError, match="differ|direct local"):
        worker._installed(
            {
                "version": "1.37.1",
                "requires_python": ">=3.11",
                "artifact": str(archive),
                "sha256": "1" * 64,
                "payload": {"tokenpak/__init__.py": hashlib.sha256(b"").hexdigest()},
                "scripts": gate.SCRIPTS,
            }
        )


@pytest.mark.parametrize(
    "event",
    [
        "subprocess.Popen",
        "os.exec",
        "os.posix_spawn",
        "socket.connect",
        "socket.getaddrinfo",
        "os.system",
        "os.kill",
    ],
)
def test_offline_smoke_does_not_start_clients_or_contact_services(event):
    with pytest.raises(OSError):
        worker._offline(event, ())


def test_each_offline_command_is_expected_with_its_module():
    modules = {
        "tokenpak/_offline_repair.py": {"tokenpak-repair": "tokenpak._offline_repair:main"},
        "tokenpak/_offline_history.py": {"tokenpak-history": "tokenpak._offline_history:main"},
    }
    assert gate._expected_scripts({}) == gate.SCRIPTS
    for path, script in modules.items():
        assert gate._expected_scripts([path]) == {**gate.SCRIPTS, **script}
    assert gate._expected_scripts(modules) == {**gate.SCRIPTS, **gate.OFFLINE_SCRIPTS}


def test_the_offline_guide_and_commands_of_this_tree_fit_the_gate():
    root = Path(gate.__file__).resolve().parents[2]
    project = gate.tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    modules = {path.relative_to(root).as_posix() for path in root.glob("tokenpak/_offline_*.py")}
    scripts = gate._expected_scripts(modules)
    assert scripts == project["scripts"]
    guide = (root / "docs/offline-repair.md").read_text(encoding="utf-8")
    commands, issues = gate._offline_guide(guide, scripts)
    assert issues == []
    assert {args[1] for _, _, args in commands if args} == {"aider", "continue", "cursor"}


ROW = ADAPTERS.splitlines(keepends=True)[2]


@pytest.mark.parametrize(
    "change",
    [
        ("**[langchain-tokenpak](./langchain-tokenpak/)**", "[langchain-tokenpak](./x/)"),
        ("**[langchain-tokenpak](./langchain-tokenpak/)**", "langchain-tokenpak"),
        ("[crewai-tokenpak](./crewai-tokenpak/)", "[crewai2-tokenpak](./crewai2-tokenpak/)"),
        ("(./crewai-tokenpak/)", "(./other/)"),
        (ROW, ""),
        (ROW, ROW + ROW),
        (ROW, ROW + ROW.replace("**", "")),
        (ROW, ROW + "| **[new-tokenpak](./new-tokenpak/)** | x | Inactive / Archived |\n"),
        (ROW, "  " + ROW),
        ("In-repo (not yet published to PyPI)", "Published on PyPI"),
        ("In-repo (not yet published to PyPI)", "Inactive / Archived"),
        ("Inactive / Archived", "In-repo (not yet published to PyPI)"),
    ],
)
def test_a_changed_adapter_table_cannot_hide_a_package(tmp_path, monkeypatch, change):
    argv, files, out = _fixture(tmp_path, monkeypatch)
    assert change[0] in ADAPTERS
    files["packages/README.md"] = ADAPTERS.replace(*change)
    assert gate.main(argv) == 2 and not out.exists()


def test_the_adapter_names_fit_the_packages_of_this_tree():
    packages = Path(gate.__file__).resolve().parents[2] / "packages"
    gate._adapter_table((packages / "README.md").read_text(encoding="utf-8"))
    archived = {
        path.parent.name
        for path in packages.glob("*/pyproject.toml")
        if "7 - Inactive" in path.read_text(encoding="utf-8")
    }
    assert archived == set(gate.ARCHIVED_ADAPTERS)
    for name in gate.SOURCE_ONLY_ADAPTERS + gate.ARCHIVED_ADAPTERS:
        readme = (packages / name / "README.md").read_text(encoding="utf-8")
        assert f"pypi.org/project/{name}" not in readme


@pytest.mark.parametrize("name", gate.UNPUBLISHED)
def test_a_package_readme_cannot_install_an_unpublished_name(tmp_path, monkeypatch, name):
    root = Path(gate.__file__).resolve().parents[2]
    path = f"packages/{name}/README.md"
    current = (root / path).read_text(encoding="utf-8")
    argv, files, out = _fixture(tmp_path, monkeypatch)
    files[path] = current + f"\npip install --no-deps ./packages/{name}\n"
    assert gate.main(argv) == 0, json.loads(out.read_bytes())["errors"]
    for command in (
        f"pip install {name}",
        f'pip install "{name}[all]"',
        f"python -m pip install -U \\\n  {name.replace('-', '_')}",
        f"Run \x60uv add {name}\x60.",
    ):
        files[path] = f"{current}\n{command}\n"
        out.unlink()
        assert gate.main(argv) == 1, command
        assert json.loads(out.read_bytes())["errors"] == [
            f"{path} installs the unpublished name {name}"
        ]


@pytest.mark.parametrize("name", gate.UNPUBLISHED)
def test_a_guide_cannot_install_an_unpublished_adapter(tmp_path, monkeypatch, name):
    argv, files, out = _fixture(tmp_path, monkeypatch)
    files["docs/quickstart.md"] = GUIDE + f"pip install {name}>=0.1"
    assert gate.main(argv) == 1
    assert "unpublished package" in "".join(json.loads(out.read_bytes())["errors"])


# Stands in for every Python call of the script. The first new environment also changes the
# wheel and its list, as an installed package could do.
FAKE_PYTHON = """#!/bin/sh
echo "$@" >> "$CALLS"
case "$1 $2" in
  "-m pip") [ "$3" != download ] || : > "$9/public.whl" ;;
  "-m venv")
    mkdir -p "$3/bin"
    cp "$0" "$3/bin/python"
    echo changed > dist/tokenpak-1.0-py3-none-any.whl
    echo changed > SHA256SUMS ;;
esac
"""


@pytest.mark.skipif(not BASH, reason="requires Bash")
@pytest.mark.parametrize(
    "case", ["ok", "repacked", "missing", "extra", "hidden", "renamed", "listed_twice", "no_list"]
)
def test_only_the_files_of_the_build_are_installed(tmp_path, case):
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel, sdist = dist / "tokenpak-1.0-py3-none-any.whl", dist / "tokenpak-1.0.tar.gz"

    def pack(year):
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(zipfile.ZipInfo("tokenpak/a.py", (year, 1, 1, 0, 0, 0)), b"same\n")
        return hashlib.sha256(wheel.read_bytes()).hexdigest()

    sdist.write_bytes(b"sdist")
    pins = [pack(2020), hashlib.sha256(b"sdist").hexdigest()]
    lines = [f"{pin}  {path.name}\n" for pin, path in zip(pins, (wheel, sdist))]
    if case == "repacked":
        assert pack(2021) != pins[0]
    elif case == "missing":
        sdist.unlink()
    elif case == "extra":
        (dist / "tokenpak-1.1-py3-none-any.whl").write_bytes(b"")
    elif case == "hidden":
        (dist / ".extra").write_bytes(b"")
    elif case == "renamed":
        sdist.rename(dist / "tokenpak-1.1.tar.gz")
    elif case == "listed_twice":
        lines.append(lines[0])
    if case != "no_list":
        (tmp_path / "SHA256SUMS").write_bytes("".join(lines).encode())
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "python").write_bytes(FAKE_PYTHON.encode())
    (fake / "python").chmod(0o755)
    calls = tmp_path / "calls"
    script = Path(gate.__file__).resolve().with_name("check_dist_docs.sh")
    result = subprocess.run(
        [BASH, "-c", 'PATH="$PWD/fake:$PATH"; . "$0" manifest.json', script.as_posix()],
        cwd=tmp_path,
        env={**os.environ, "CALLS": calls.as_posix()},
        capture_output=True,
        text=True,
    )
    if case != "ok":
        assert result.returncode != 0
        assert not calls.exists()
        return
    assert result.returncode == 0, result.stderr
    last = calls.read_text(encoding="utf-8").splitlines()[-1]
    assert "verify_artifact_docs.py" in last
    for role, pin in zip(("wheel", "sdist"), pins):
        assert f"--{role}-sha256 {pin} " in last


def test_offline_guide_requires_client_and_record_previews():
    guide = "\n".join(
        [
            "tokenpak-repair --client aider",
            "tokenpak-repair --client continue",
            "tokenpak-repair --client aider --confirm PREVIEW_ID",
            "tokenpak-repair --client continue --confirm PREVIEW_ID",
            "tokenpak-repair --client cursor",
            "tokenpak-repair --client cursor --confirm PREVIEW_ID",
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )
    commands, issues = gate._offline_guide(guide)
    assert issues == []
    assert len(commands) == 8
    assert gate._offline_guide(guide.replace("--record PENDING_ID", "--all"))[1]
    assert gate._offline_guide(guide.replace("tokenpak-repair --client aider\n", ""))[1]
    assert gate._offline_guide(guide + "\nRun " + chr(96) + "tokenpak-repair --force" + chr(96))[1]


@pytest.mark.parametrize(
    "drop",
    [
        None,
        "repair_client",
        "repair_continue",
        "repair_confirm",
        "history_store",
        "history_record",
        "history_confirm",
    ],
)
def test_offline_recovery_options_verified_against_installed_parser(drop):
    guide = "\n".join(
        [
            "tokenpak-repair",
            "tokenpak-repair --client aider",
            "tokenpak-repair --client continue",
            "tokenpak-repair --client aider --confirm PREVIEW_ID",
            "tokenpak-repair --client continue --confirm PREVIEW_ID",
            "tokenpak-repair --client cursor",
            "tokenpak-repair --client cursor --confirm PREVIEW_ID",
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )
    commands, issues = gate._offline_guide(guide)
    assert issues == []

    def repair_main(argv=None):
        p = argparse.ArgumentParser()
        if drop != "repair_client":
            choices = ("aider",) if drop == "repair_continue" else ("aider", "continue", "cursor")
            p.add_argument("--client", choices=choices)
        if drop != "repair_confirm":
            p.add_argument("--confirm", metavar="PREVIEW_ID")
        p.parse_args(argv)
        pytest.fail("offline parser check must not execute command body")

    def history_main(argv=None):
        p = argparse.ArgumentParser()
        if drop != "history_store":
            p.add_argument("--store", choices=("canonical", "legacy", "selected"), required=True)
        if drop != "history_record":
            p.add_argument("--record", metavar="PENDING_ID")
        if drop != "history_confirm":
            p.add_argument("--confirm", metavar="PREVIEW_ID")
        p.parse_args(argv)
        pytest.fail("offline parser check must not execute command body")

    scripts = {
        "tokenpak-repair": SimpleNamespace(name="tokenpak-repair", load=lambda: repair_main),
        "tokenpak-history": SimpleNamespace(name="tokenpak-history", load=lambda: history_main),
    }
    offline_examples = [[tool, *args] for _, tool, args in commands]
    bad = worker._check_offline_examples(scripts, offline_examples)
    if drop is None:
        assert bad == []
    else:
        assert bad, f"expected failure when {drop} is removed from installed recovery parser"


def test_gate_fails_when_offline_recovery_parser_drops_documented_option(tmp_path, monkeypatch):
    offline_scripts = (
        SCRIPTS
        + b"tokenpak-repair=tokenpak._offline_repair:main\n"
        + b"tokenpak-history=tokenpak._offline_history:main\n"
    )
    offline_payload = {
        "tokenpak/_offline_repair.py": b"# repair\n",
        "tokenpak/_offline_history.py": b"# history\n",
    }
    argv, files, out = _fixture(
        tmp_path,
        monkeypatch,
        wheel_delta={**offline_payload, f"{BASE}.dist-info/entry_points.txt": offline_scripts},
        sdist_delta=offline_payload,
    )
    # Also add offline modules into the mocked git ls-tree so _archives accepts them.
    orig_git = gate._git
    extra_tree = b""
    for name, data in offline_payload.items():
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        extra_tree += f"100644 blob {blob}\t{name}\0".encode()

    def git_with_offline(command, *args):
        if command == "ls-tree":
            return orig_git(command, *args) + extra_tree
        return orig_git(command, *args)

    monkeypatch.setattr(gate, "_git", git_with_offline)
    files["docs/offline-repair.md"] = "\n".join(
        [
            "tokenpak-repair --client aider",
            "tokenpak-repair --client continue",
            "tokenpak-repair --client aider --confirm PREVIEW_ID",
            "tokenpak-repair --client continue --confirm PREVIEW_ID",
            "tokenpak-repair --client cursor",
            "tokenpak-repair --client cursor --confirm PREVIEW_ID",
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )

    def repair_main():
        p = argparse.ArgumentParser()
        p.add_argument("--client", choices=("aider", "continue", "cursor"))
        p.add_argument("--confirm")
        p.parse_args()

    def broken_history_main():
        p = argparse.ArgumentParser()
        p.add_argument("--store", choices=("canonical",), required=True)
        # Deliberately omit --record to simulate flag drift
        p.add_argument("--confirm")
        p.parse_args()

    fake_scripts = {
        "tokenpak-repair": SimpleNamespace(name="tokenpak-repair", load=lambda: repair_main),
        "tokenpak-history": SimpleNamespace(
            name="tokenpak-history", load=lambda: broken_history_main
        ),
    }

    def offline_probe(
        _python,
        _artifact,
        _pin,
        _version,
        _requires_python,
        _payload,
        examples,
        offline_examples=(),
    ):
        raw_offline = [[tool, *args] for _, tool, args in offline_examples]
        bad = [len(examples) + i for i in worker._check_offline_examples(fake_scripts, raw_offline)]
        return {"errors": [], "examples_checked": len(examples) + len(offline_examples)}, bad

    monkeypatch.setattr(gate, "_probe", offline_probe)
    assert gate.main(argv) == 1
    report = json.loads(out.read_bytes())
    assert "wheel failed installed checks or documentation examples" in report["errors"]
    assert "sdist failed installed checks or documentation examples" in report["errors"]
    assert report["synthetic_cases"][-2:] == ["tokenpak-repair preview", "tokenpak-history preview"]
    for role in ("wheel", "sdist"):
        assert report["installed"][role]["unsupported_examples"] == [
            "docs/offline-repair.md:8 tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID"
        ]


@pytest.mark.parametrize("broken", ["proxy", "retention", "removed", "new_file", "ok"])
def test_offline_entry_points_cannot_modify_an_empty_home(tmp_path, monkeypatch, broken):
    def call(name, *args):
        if name == "history":
            assert args == ("--store", "canonical")
            if broken == "new_file":
                (tmp_path / "should-not-exist").write_bytes(b"")
            return json.dumps(
                {"status": "preview", "eligible": {}, "removed": int(broken == "removed")}
            )
        assert name == "repair" and args == ()
        data = {
            "proxy": "untouched",
            "retention": "untouched",
            "routes": [{"client": n, "status": "absent"} for n in ("aider", "continue")],
        }
        if broken in ("proxy", "retention"):
            data[broken] = "changed"
        return json.dumps(data)

    monkeypatch.setattr(worker, "_call", call)
    scripts = {"tokenpak-repair": "repair", "tokenpak-history": "history"}
    if broken == "ok":
        worker._empty_previews(scripts, tmp_path)
        worker._empty_previews({"tokenpak-repair": "repair"}, tmp_path)
    else:
        with pytest.raises(ValueError, match="offline previews"):
            worker._empty_previews(scripts, tmp_path)


def test_no_package_depends_on_an_unpublished_tokenpak_name():
    """Such an install would run what a stranger publishes under that name."""
    root = Path(__file__).resolve().parents[2]
    found = {}
    for path in [
        *root.glob("packages/*/pyproject.toml"),
        *root.glob("tokenpak/sdk/*/pyproject.toml"),
    ]:
        text = path.read_text(encoding="utf-8")
        own = re.search(r'^name = "([^"]+)"', text, re.M).group(1)
        names = re.findall(r'"([a-z0-9_-]*tokenpak[a-z0-9_-]*)', text)
        names = {name.replace("_", "-").rstrip("-") for name in names}
        found[path.parent.name] = names - {"tokenpak", own}
    assert len(found) >= 12
    assert not any(found.values()), found
