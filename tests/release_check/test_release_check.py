"""Tier-1 release-check gate tests — a passing and a deliberately-failing
fixture per deterministic gate.

The module is loaded by path so the test does not depend on a particular
package layout for ``scripts/``. Lives under tests/ (which the release-check
leak gate and the identity scan both skip), so the deliberate leak/literal
fixtures below do not flag the test file itself.
"""

import builtins
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_MOD = Path(__file__).resolve().parents[2] / "scripts" / "release_check" / "release_check.py"
_spec = importlib.util.spec_from_file_location("release_check_under_test", _MOD)
rc = importlib.util.module_from_spec(_spec)
# Register before exec so the module's @dataclass can resolve cls.__module__
# via sys.modules (the standard importlib-by-path requirement).
sys.modules[_spec.name] = rc
_spec.loader.exec_module(rc)


def test_only_the_checks_before_the_cli_have_the_private_list(monkeypatch, tmp_path):
    """The CLI loads installed packages. Without the list, the leak check is not complete."""
    monkeypatch.setenv("PRIVATE_TERMS", "name: Zorblax")
    have_list = {}

    def gate(name):
        def run(*_args, **_options):
            have_list[name] = "PRIVATE_TERMS" in os.environ
            return rc.GateResult(name, True)

        return run

    for name in rc.GATE_NAMES:
        monkeypatch.setattr(rc, f"gate_{name.replace('-', '_')}", gate(name))
    assert rc.main(["--root", str(tmp_path)]) == 0
    assert have_list == {
        "maturity": True,
        "license": True,
        "leak": True,
        "help-verbs": False,
        "tokenpak-literal": False,
    }


def test_the_cli_check_finds_the_packages_without_site(tmp_path):
    # As the workflows start it, so that no installed package runs before.
    (tmp_path / "sitecustomize.py").write_text(
        "import os; print('packages, list:', 'PRIVATE_TERMS' in os.environ)", encoding="utf-8"
    )
    # Not with PYTHONPATH, because the guard of tests/conftest.py can have the first place there.
    start = (
        f"import runpy, sys; sys.path.insert(0, {str(tmp_path)!r});"
        f" sys.argv = [{str(_MOD)!r}, '--root', {str(tmp_path)!r}, '--gate', 'help-verbs'];"
        " runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    ran = subprocess.run(
        [sys.executable, "-S", "-c", start],
        capture_output=True,
        text=True,
        env={**os.environ, "PRIVATE_TERMS": "name: Zorblax"},
    )
    assert ran.stdout.startswith("packages, list: False"), ran.stdout + ran.stderr


# --- maturity ----------------------------------------------------------------
def _write_pkg(root, classifier="4 - Beta", status="Beta", license_ok=True):
    (root / "README.md").write_text(
        f"# TokenPak\n**Status:** {status} — APIs may change.\n"
        "Licensed under the Apache License 2.0.\n",
        encoding="utf-8",
    )
    lic = "Apache License\nVersion 2.0, January 2004\n" if license_ok else "MIT License\n"
    (root / "LICENSE").write_text(lic, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "tokenpak"\n'
        "classifiers = [\n"
        f'    "Development Status :: {classifier}",\n'
        '    "License :: OSI Approved :: Apache Software License",\n'
        "]\n",
        encoding="utf-8",
    )


def test_maturity_pass(tmp_path):
    _write_pkg(tmp_path, classifier="4 - Beta", status="Beta")
    assert rc.gate_maturity(tmp_path).ok


def test_maturity_pass_when_readme_declares_no_marker(tmp_path):
    # Adapted 2026-07-19 (ADAPT-INTO-CURRENT-REPAIR): match-if-declared — a
    # README with no maturity marker contradicts nothing; only a declared
    # marker that mismatches the classifier (or an unknown marker) fails.
    _write_pkg(tmp_path, classifier="5 - Production/Stable", status="Beta")
    (tmp_path / "README.md").write_text(
        "# TokenPak\nLicensed under the Apache License 2.0.\n", encoding="utf-8"
    )
    assert rc.gate_maturity(tmp_path).ok


def test_maturity_fail_production_stable(tmp_path):
    # the anchoring incident: README Beta but classifier Production/Stable
    _write_pkg(tmp_path, classifier="5 - Production/Stable", status="Beta")
    r = rc.gate_maturity(tmp_path)
    assert not r.ok


# --- license -----------------------------------------------------------------
def test_license_pass(tmp_path):
    _write_pkg(tmp_path, license_ok=True)
    assert rc.gate_license(tmp_path).ok


def test_license_fail_non_apache(tmp_path):
    _write_pkg(tmp_path, license_ok=False)
    assert not rc.gate_license(tmp_path).ok


# --- leak (delta-style shared scanner) --------------------------------------
def test_leak_gate_allows_public_fleet_and_openclaw_forms(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "x.md").write_text(
        "Run `tokenpak fleet` with caller `openclaw:main`.\n", encoding="utf-8"
    )
    result = rc.gate_leak(tmp_path, changed=["docs/x.md"])
    assert result.ok, result.messages


def test_leak_gate_flags_ticket_and_path(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "x.md").write_text(
        "Tracked in ABC-7; logs under {}/zorbot/run.\n".format("/home"), encoding="utf-8"
    )
    monkeypatch.setenv("PRIVATE_TERMS", "name: Zorblax\n")
    result = rc.gate_leak(tmp_path, changed=["docs/x.md"])
    assert not result.ok
    assert len(result.messages) == 2
    assert all(message.startswith("docs/x.md:1: ") for message in result.messages)
    assert "zorbot" not in str(result.messages)


def test_leak_gate_uses_the_private_list_and_says_when_it_is_missing(tmp_path, monkeypatch):
    (tmp_path / "x.md").write_text("Reviewed by Zorblax.\n", encoding="utf-8")
    monkeypatch.setenv("PRIVATE_TERMS", "name: Zorblax\n")
    result = rc.gate_leak(tmp_path, changed=["x.md"])
    assert not result.ok
    assert result.messages == ["x.md:1: private-name"]

    monkeypatch.setenv("PRIVATE_TERMS", "")
    monkeypatch.setenv("PRIVATE_TERMS_FILE", str(tmp_path / "absent"))
    result = rc.gate_leak(tmp_path, changed=["x.md"])
    assert result.ok
    assert result.messages[-1].startswith("NOT COMPLETE")

    monkeypatch.setenv("PRIVATE_TERMS", "no kind")
    assert not rc.gate_leak(tmp_path, changed=["x.md"]).ok


def test_leak_gate_fails_when_base_is_unavailable(tmp_path):
    result = rc.gate_leak(tmp_path, base=None, changed=None)
    assert not result.ok
    assert "cannot resolve" in result.messages[0]


def test_leak_gate_scans_extensionless_public_files(tmp_path):
    (tmp_path / "Makefile").write_text("Tracked in ABC-7.\n", encoding="utf-8")
    result = rc.gate_leak(tmp_path, changed=["Makefile"])
    assert not result.ok


def test_leak_gate_skips_pattern_register_scripts(tmp_path):
    # Register-bearing scanner scripts at their canonical relpaths are
    # self-referential and must be skipped; identical content at any other
    # path must still be scanned.
    reg = tmp_path / "scripts" / "release_gate"
    reg.mkdir(parents=True)
    body = "PATTERN = 'Tracked in ABC-7'\n"
    (reg / "public_safety_scan.py").write_text(body, encoding="utf-8")
    (reg / "check_release_leaks.py").write_text(body, encoding="utf-8")
    result = rc.gate_leak(
        tmp_path,
        changed=[
            "scripts/release_gate/public_safety_scan.py",
            "scripts/release_gate/check_release_leaks.py",
        ],
    )
    assert result.ok, result.messages

    (reg / "other_module.py").write_text(body, encoding="utf-8")
    result = rc.gate_leak(tmp_path, changed=["scripts/release_gate/other_module.py"])
    assert not result.ok


def test_leak_gate_reads_a_changed_file_with_an_odd_name(tmp_path):
    """Git puts a name with other letters or a line break in quotes by default."""
    names = ["--hash=x.md", "caf\u00e9.md", " a b.md"] + ["a\nb.md"] * (os.name != "nt")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run([*git, "commit", "-qm", "base", "--allow-empty"], check=True)
    base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    for name in names:
        (tmp_path / name).write_text("Tracked in ABC-7.\n", encoding="utf-8")
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "change"], check=True)
    result = rc.gate_leak(tmp_path, base=base)
    assert not result.ok
    found = {message.split(":1: ")[0] for message in result.messages if ":1: " in message}
    assert found == set(names), result.messages


def test_leak_gate_fails_when_changed_file_is_unavailable(tmp_path):
    result = rc.gate_leak(tmp_path, changed=["docs/missing.md"])
    assert not result.ok
    assert "unavailable" in result.messages[0]


def test_leak_gate_fails_when_changed_file_cannot_be_read(tmp_path, monkeypatch):
    target = tmp_path / "Makefile"
    target.write_text("release: all\n", encoding="utf-8")
    original_open = builtins.open

    def denied_open(file, *args, **kwargs):
        if Path(file) == target:
            raise PermissionError("read denied")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", denied_open)
    result = rc.gate_leak(tmp_path, changed=["Makefile"])
    assert not result.ok
    assert "scanner failed" in result.messages[0]


def test_leak_gate_excludes_only_the_canonical_scanner_self_register(tmp_path):
    scanner = tmp_path / "scripts" / "release_gate" / "check_release_leaks.py"
    scanner.parent.mkdir(parents=True)
    scanner.write_text('PATTERNS = [r"Tracked in ABC-[0-9]"]\n', encoding="utf-8")
    result = rc.gate_leak(
        tmp_path,
        changed=["scripts/release_gate/check_release_leaks.py"],
    )
    assert result.ok, result.messages

    sibling = scanner.with_name("another_gate.py")
    sibling.write_text("Tracked in ABC-7.\n", encoding="utf-8")
    result = rc.gate_leak(tmp_path, changed=["scripts/release_gate/another_gate.py"])
    assert not result.ok


# --- help-verbs (pure core) --------------------------------------------------
def test_help_verbs_all_resolve():
    assert rc.check_help_verbs([("serve", True), ("config", True)]) == []


def test_help_verbs_detects_phantom():
    assert rc.check_help_verbs([("serve", True), ("ghost", False)]) == ["ghost"]


def test_live_cli_has_no_phantom_verbs():
    # integration: the real parser must expose no unresolved verb. Guards the
    # ancestor-dispatch case (e.g. `openclaw refresh-models` has no own func but
    # is dispatched by the openclaw handler — must count as resolved).
    verbs = rc.collect_cli_verbs()
    assert verbs, "expected the live CLI to expose verbs"
    assert rc.check_help_verbs(verbs) == []


# --- tokenpak-literal regression --------------------------------------------
def test_tokenpak_literal_pass_when_baselined(tmp_path):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "legacy.py").write_text('HOME = "~/.tokenpak/config.yaml"\n', encoding="utf-8")
    r = rc.gate_tokenpak_literal(tmp_path, allowed={"tokenpak/legacy.py"})
    assert r.ok


def test_tokenpak_literal_fail_on_new_offender(tmp_path):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "newmod.py").write_text('p = "~/.tokenpak/new.db"\n', encoding="utf-8")
    r = rc.gate_tokenpak_literal(tmp_path, allowed=set())
    assert not r.ok


def test_tokenpak_literal_ignores_identifiers_attributes_and_comments(tmp_path):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "preview.py").write_text(
        "value = self.tokenpak_version\n# legacy text: ~/.tokenpak/config.yaml\n",
        encoding="utf-8",
    )
    r = rc.gate_tokenpak_literal(tmp_path, allowed=set())
    assert r.ok, r.messages


def test_tokenpak_literal_ignores_dotted_module_identifiers(tmp_path):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "shim.py").write_text(
        'TARGET = "tokenpak.proxy.tokenpak_guard.audit"\n',
        encoding="utf-8",
    )
    r = rc.gate_tokenpak_literal(tmp_path, allowed=set())
    assert r.ok, r.messages


@pytest.mark.parametrize(
    "source",
    [
        'path = "~/.tokenpak/config.yaml"\n',
        'path = b"~/.tokenpak/config.yaml"\n',
        'path = f"{root}/.tokenpak/config.yaml"\n',
    ],
    ids=["string", "bytes", "f-string"],
)
def test_tokenpak_literal_fails_on_python_literal_values(tmp_path, source):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "newmod.py").write_text(source, encoding="utf-8")
    r = rc.gate_tokenpak_literal(tmp_path, allowed=set())
    assert not r.ok
    assert r.messages == ["NEW .tokenpak literal outside the legacy baseline: tokenpak/newmod.py"]


def test_tokenpak_literal_fails_closed_on_unparseable_python(tmp_path):
    pkg = tmp_path / "tokenpak"
    pkg.mkdir()
    (pkg / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    r = rc.gate_tokenpak_literal(tmp_path, allowed=set())
    assert not r.ok
    assert r.messages[0].startswith("cannot parse scanned Python source: tokenpak/broken.py:1:")


# --- orchestrator exit code --------------------------------------------------
def test_main_single_gate_exit_zero_on_clean(tmp_path):
    _write_pkg(tmp_path, classifier="4 - Beta", status="Beta")
    assert rc.main(["--root", str(tmp_path), "--gate", "maturity"]) == 0


def test_main_single_gate_exit_one_on_incident(tmp_path):
    _write_pkg(tmp_path, classifier="5 - Production/Stable", status="Beta")
    assert rc.main(["--root", str(tmp_path), "--gate", "maturity"]) == 1
