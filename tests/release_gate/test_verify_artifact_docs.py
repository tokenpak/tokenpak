# SPDX-License-Identifier: Apache-2.0
"""Local, synthetic archive pairs. No package installation or client processes."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.release import _installed_claims as worker
from scripts.release import verify_artifact_docs as gate

REVISION = "1" * 40
DOCS = "v1.18.5-docs@" + "2" * 40
RELEASE = {"tokenpak_version": "1.37.1", "pinned_docs_revision": DOCS}
BASE = "tokenpak-1.37.1"
META = b"Name: tokenpak\nVersion: 1.37.1\nRequires-Python: >=3.10\n"
SCRIPTS = b"[console_scripts]\ntokenpak=tokenpak.cli:main\ntokenpak-main=tokenpak.cli.main:main\n"
GUIDE = "tokenpak doctor\n"
REMOVE = "tokenpak uninstall --soft\npython -m pip uninstall tokenpak\n"
BAD = [None, [], {}, "", "unknown", True, -1, 0.5, 10**400, float("nan"), float("inf"), "\ud800"]


PYPROJECT = (
    b'[project]\nname = "tokenpak"\nrequires-python = ">=3.10"\n\n'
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
        ".github/workflows/release.yml": ' shape: [slim, dev, full]\n python-version: ["3.10", "3.11", "3.12", "3.13"]',
        "packages/README.md": "".join(
            f"| **[adapter{i}] | In-repo (not yet published to PyPI) |\n" for i in range(5)
        ),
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
    assert len(report["source_only"]["python"]) == 5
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
        {"sdist_delta": {"PKG-INFO": META.replace(b">=3.10", b">=3.12")}},
        {"sdist_delta": {"PKG-INFO": b"Name: tokenpak\nVersion: 1.37.1\n"}},
        {
            "wheel_delta": {"tokenpak/cli.py": None},
            "sdist_delta": {"tokenpak/cli.py": None},
        },
        {
            "wheel_delta": {"tokenpak/models/data/seed_catalog.json": None},
            "sdist_delta": {"tokenpak/models/data/seed_catalog.json": None},
        },
        {"pyproject_bytes": PYPROJECT.replace(b">=3.10", b">=3.12")},
        {"sdist_delta": {"setup.py": b"different build"}},
        {"sdist_delta": {"../bad": b""}},
    ],
)
def test_same_name_or_new_pin_does_not_hide_an_archive_mismatch(tmp_path, monkeypatch, delta):
    argv, _, out = _fixture(tmp_path, monkeypatch, **delta)
    assert gate.main(argv) == 2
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
        ("docs/quickstart.md", GUIDE + "pip install adapter1>=0.1"),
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


def test_accepts_rejects_prebound_and_mixed_nested_suppressed_subparsers():
    class Prebound(argparse._SubParsersAction):
        __call__ = argparse._SubParsersAction.__call__

    # Exact single-level Prebound counterexample (dest=argparse.SUPPRESS)
    single = argparse.ArgumentParser()
    sp = single.add_subparsers(action=Prebound)
    fwd = sp.add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    ok = sp.add_parser("ok")
    ok.add_argument("--json", action="store_true")
    assert worker._accepts(single, ["fwd"]) is True
    assert worker._accepts(single, ["fwd", "sub", "--obsolete", "value"]) is False
    assert worker._accepts(single, ["ok", "--json"]) is True
    assert worker._accepts(single, ["ok", "--bogus"]) is False

    # Mixed nested: Prebound outer -> default suppressed mid -> named inner REMAINDER
    mixed = argparse.ArgumentParser()
    outer = mixed.add_subparsers(action=Prebound).add_parser("outer")
    mid = outer.add_subparsers().add_parser("mid")
    inner_sp = mid.add_subparsers(dest="leaf_cmd")
    inner = inner_sp.add_parser("inner")
    inner.add_argument("rest", nargs=argparse.REMAINDER)
    plain = inner_sp.add_parser("plain")
    plain.add_argument("--ok", action="store_true")
    assert worker._accepts(mixed, ["outer", "mid", "inner"]) is True
    assert worker._accepts(mixed, ["outer", "mid", "inner", "sub", "--obsolete", "value"]) is False
    assert worker._accepts(mixed, ["outer", "mid", "plain", "--ok"]) is True
    assert worker._accepts(mixed, ["outer", "mid", "plain", "--bogus"]) is False


def test_accepts_handles_mixin_subparser_continuous_path_and_option_value_collision():
    class PreboundMixin:
        __call__ = argparse._SubParsersAction.__call__

    class Mixed(PreboundMixin, argparse._SubParsersAction):
        pass

    # B3: mixin-inherited __call__ on single-level suppressed subparsers
    single = argparse.ArgumentParser()
    single.add_argument("--label")
    fwd = single.add_subparsers(action=Mixed).add_parser("fwd")
    fwd.add_argument("rest", nargs=argparse.REMAINDER)
    assert worker._accepts(single, ["fwd"]) is True
    assert worker._accepts(single, ["fwd", "sub", "--obsolete", "value"]) is False
    # R1: option value equal to a subcommand name must not be falsely rejected
    assert worker._accepts(single, ["--label", "fwd"]) is True
    assert worker._accepts(single, ["--label", "x", "fwd"]) is True
    assert worker._accepts(single, ["--label", "x", "fwd", "sub", "--obsolete", "value"]) is False
    assert "__call__" not in Mixed.__dict__

    # B3: outer PreboundMixin cannot be skipped to let nested `creds` masquerade as root `creds`
    nested = argparse.ArgumentParser()
    outer = nested.add_subparsers(action=Mixed).add_parser("outer")
    creds = outer.add_subparsers(dest="sub").add_parser("creds")
    creds.add_argument("args", nargs=argparse.REMAINDER)
    assert worker._accepts(nested, ["outer", "creds"]) is True
    assert worker._accepts(nested, ["outer", "creds", "list"]) is False
    assert "__call__" not in Mixed.__dict__


def test_accepts_fails_closed_on_discontinuous_subparser_chain(monkeypatch):
    root = argparse.ArgumentParser()
    outer = root.add_subparsers().add_parser("outer")
    creds = outer.add_subparsers().add_parser("creds")
    creds.add_argument("args", nargs=argparse.REMAINDER)

    # Simulate a missed outer hop so the recorded chain starts at `outer` instead of `root`.
    monkeypatch.setattr(
        worker,
        "_parse_with_selected_subparsers",
        lambda _p, _a: (argparse.Namespace(args=["list"]), [(outer, "creds", creds)]),
    )
    assert worker._accepts(root, ["outer", "creds", "list"]) is False


def test_accepts_restores_wrappers_on_partial_install_and_parse_errors():
    class PreboundMixin:
        __call__ = argparse._SubParsersAction.__call__

    class Mixed(PreboundMixin, argparse._SubParsersAction):
        pass

    class ReadOnlyCallMeta(type):
        def __setattr__(cls, name, value):
            if name == "__call__":
                raise TypeError("cannot mutate __call__")
            super().__setattr__(name, value)

    class FrozenSubParsers(argparse._SubParsersAction, metaclass=ReadOnlyCallMeta):
        pass

    # B4: partial install failure restores already-wrapped classes and fails closed
    partial = argparse.ArgumentParser()
    branch = partial.add_subparsers(action=Mixed).add_parser("branch")
    leaf = branch.add_subparsers(action=FrozenSubParsers).add_parser("leaf")
    leaf.add_argument("rest", nargs=argparse.REMAINDER)
    orig_base_call = argparse._SubParsersAction.__call__
    assert worker._accepts(partial, ["branch", "leaf", "sub", "--obsolete"]) is False
    assert "__call__" not in Mixed.__dict__
    assert argparse._SubParsersAction.__call__ is orig_base_call

    # B4: parse failure (SystemExit) and unexpected parse exception restore wrappers cleanly
    failing = argparse.ArgumentParser()
    sub = failing.add_subparsers(action=Mixed).add_parser("sub")
    sub.add_argument("--flag", action="store_true")
    assert worker._accepts(failing, ["sub", "--bogus"]) is False
    assert "__call__" not in Mixed.__dict__
    assert argparse._SubParsersAction.__call__ is orig_base_call

    class ExplodingParser(argparse.ArgumentParser):
        def parse_args(self, *a, **kw):
            raise RuntimeError("boom")

    exploding = ExplodingParser()
    exploding.add_subparsers(action=Mixed).add_parser("sub")
    with pytest.raises(RuntimeError, match="boom"):
        worker._accepts(exploding, ["sub"])
    assert "__call__" not in Mixed.__dict__
    assert argparse._SubParsersAction.__call__ is orig_base_call


def test_accepts_handles_lazy_parser_silent_ignore_and_mutate_then_raise():
    class PreboundMixin:
        __call__ = argparse._SubParsersAction.__call__

    class LazyMixed(PreboundMixin, argparse._SubParsersAction):
        pass

    # B3: LazyParser adding standard subparsers inside parse_args
    class LazyStdParser(argparse.ArgumentParser):
        def parse_args(self, args=None, namespace=None):
            if not any(isinstance(a, argparse._SubParsersAction) for a in self._actions):
                fwd = self.add_subparsers().add_parser("fwd")
                fwd.add_argument("rest", nargs=argparse.REMAINDER)
            return super().parse_args(args, namespace)

    assert worker._accepts(LazyStdParser(), ["fwd"]) is True
    assert worker._accepts(LazyStdParser(), ["fwd", "sub", "--obsolete", "value"]) is False

    # B3: LazyParser adding an uninstrumented mixin subclass inside parse_args fails closed
    class LazyMixinParser(argparse.ArgumentParser):
        def parse_args(self, args=None, namespace=None):
            if not any(isinstance(a, argparse._SubParsersAction) for a in self._actions):
                fwd = self.add_subparsers(action=LazyMixed).add_parser("fwd")
                fwd.add_argument("rest", nargs=argparse.REMAINDER)
            return super().parse_args(args, namespace)

    assert worker._accepts(LazyMixinParser(), ["fwd", "sub", "--obsolete", "value"]) is False

    # B3: silent-ignore metaclass (setattr silently ignored) fails closed
    class SilentIgnoreMeta(type):
        def __setattr__(cls, name, value):
            if name == "__call__":
                return
            super().__setattr__(name, value)

    class SilentSubParsers(PreboundMixin, argparse._SubParsersAction, metaclass=SilentIgnoreMeta):
        pass

    silent_parser = argparse.ArgumentParser()
    silent_fwd = silent_parser.add_subparsers(action=SilentSubParsers).add_parser("fwd")
    silent_fwd.add_argument("rest", nargs=argparse.REMAINDER)
    assert worker._accepts(silent_parser, ["fwd", "sub", "--obsolete", "value"]) is False
    assert "__call__" not in SilentSubParsers.__dict__

    # B4: MutateThenRaise metaclass — both inherited and locally-defined __call__ cleanly unwound
    class MutateThenRaiseMeta(type):
        fail_next = False

        def __setattr__(cls, name, value):
            super().__setattr__(name, value)
            if name == "__call__" and cls.fail_next:
                cls.fail_next = False
                raise TypeError("mutated before raising")

    class MutateInherited(PreboundMixin, argparse._SubParsersAction, metaclass=MutateThenRaiseMeta):
        pass

    MutateInherited.fail_next = True
    p_inh = argparse.ArgumentParser()
    p_inh.add_subparsers(action=MutateInherited).add_parser("fwd").add_argument(
        "rest", nargs=argparse.REMAINDER
    )
    assert worker._accepts(p_inh, ["fwd", "sub", "--obsolete"]) is False
    assert "__call__" not in MutateInherited.__dict__

    def _local_call(self, parser_obj, namespace, values, option_string=None):
        return argparse._SubParsersAction.__call__(
            self, parser_obj, namespace, values, option_string
        )

    class MutateLocal(argparse._SubParsersAction, metaclass=MutateThenRaiseMeta):
        __call__ = _local_call

    MutateLocal.fail_next = True
    p_loc = argparse.ArgumentParser()
    p_loc.add_subparsers(action=MutateLocal).add_parser("fwd").add_argument(
        "rest", nargs=argparse.REMAINDER
    )
    assert worker._accepts(p_loc, ["fwd", "sub", "--obsolete"]) is False
    assert MutateLocal.__dict__.get("__call__") is _local_call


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
                "examples_checked": 1,
                "unsupported": [],
                "errors": [],
                **changes,
            }
        ).encode()

    monkeypatch.setattr(subprocess, "check_output", child)
    return gate._probe(
        python, archive, {"sha256": "1" * 64}, "1.37.1", ">=3.10", {}, [("guide:1", ["doctor"])]
    )


def test_subprocess_has_nothing_from_operator_env(tmp_path, monkeypatch):
    assert _probe(tmp_path, monkeypatch, {})[1] == []


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("field", ["examples_checked", "python", "guard_flat_low_to_high"])
def test_malformed_or_skipped_evidence(tmp_path, monkeypatch, bad, field):
    with pytest.raises(ValueError, match="installed probe"):
        _probe(tmp_path, monkeypatch, {field: bad})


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
    meta["Requires-Python"] = ">=3.12" if failure == "requires_python" else ">=3.10"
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
                "requires_python": ">=3.10",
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


def test_offline_commands_require_both_source_modules_and_exact_names():
    assert gate._expected_scripts({}) == gate.SCRIPTS
    for path in gate.OFFLINE_MODULES:
        with pytest.raises(ValueError, match="incomplete"):
            gate._expected_scripts([path])
    assert gate._expected_scripts(gate.OFFLINE_MODULES) == {
        **gate.SCRIPTS,
        "tokenpak-repair": "tokenpak._offline_repair:main",
        "tokenpak-history": "tokenpak._offline_history:main",
    }


def test_offline_guide_requires_client_and_record_previews():
    guide = "\n".join(
        [
            "tokenpak-repair --client aider",
            "tokenpak-repair --client continue",
            "tokenpak-repair --client aider --confirm PREVIEW_ID",
            "tokenpak-repair --client continue --confirm PREVIEW_ID",
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )
    commands, issues = gate._offline_guide(guide)
    assert issues == []
    assert len(commands) == 6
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
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )
    commands, issues = gate._offline_guide(guide)
    assert issues == []

    def repair_main(argv=None):
        p = argparse.ArgumentParser()
        if drop != "repair_client":
            choices = ("aider",) if drop == "repair_continue" else ("aider", "continue")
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
            "tokenpak-history --store canonical",
            "tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID",
        ]
    )

    def repair_main():
        p = argparse.ArgumentParser()
        p.add_argument("--client", choices=("aider", "continue"))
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
    for role in ("wheel", "sdist"):
        assert report["installed"][role]["unsupported_examples"] == [
            "docs/offline-repair.md:6 tokenpak-history --store canonical --record PENDING_ID --confirm PREVIEW_ID"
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
    else:
        with pytest.raises(ValueError, match="offline previews"):
            worker._empty_previews(scripts, tmp_path)
