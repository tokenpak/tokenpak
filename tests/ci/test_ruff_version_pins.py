"""Keep every Ruff entry point on the dev extra's pin."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from scripts import ci_ruff

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "python scripts/ci_ruff.py"
PIN_PATHS = {
    "pyproject.toml",
    ".github/workflows/ci.yml",
    "scripts/ci_ruff.py",
    ".pre-commit-config.yaml",
    "Makefile",
}
EXCLUDE = (
    "(?x)^(\n  \\.venv/|\n  dist/|\n  build/|\n  .*\\.egg-info/|\n  htmlcov/|\n  \\.git/\n)$\n"
)


def test_lint_job_uses_shared_runner():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert_lint_workflow(workflow)


def assert_lint_workflow(workflow):
    # PyYAML's YAML 1.1 loader reads the unquoted `on` key as True.
    assert workflow.keys() == {"name", True, "concurrency", "permissions", "jobs"}
    assert workflow["name"] == "CI — Lint & Test"
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": True,
    }
    assert workflow["concurrency"]["cancel-in-progress"] is True
    assert workflow["permissions"] == {"contents": "read", "id-token": "write"}
    assert workflow[True].keys() == {"push", "pull_request", "workflow_dispatch"}
    assert workflow[True]["workflow_dispatch"] is None
    for event in ("push", "pull_request"):
        trigger = workflow[True][event]
        assert trigger.keys() == {"branches", "paths"}
        assert trigger["branches"] == ["main", "develop"]
        paths = trigger["paths"]
        assert isinstance(paths, list) and all(isinstance(path, str) for path in paths)
        assert PIN_PATHS <= set(paths)
        assert all(not path.startswith("!") for path in paths)
    job = workflow["jobs"]["lint"]
    assert job.keys() == {"name", "runs-on", "steps"}
    assert job["name"] == "Lint (Ruff)"
    assert job["runs-on"] == "ubuntu-latest"
    assert isinstance(job["steps"], list) and len(job["steps"]) == 3
    checkout, setup, lint = job["steps"]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout == {"name": "Checkout repository", "uses": checkout["uses"]}
    assert re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup["uses"])
    assert setup == {
        "name": "Set up Python",
        "uses": setup["uses"],
        "with": {"python-version": "3.11", "cache": "pip"},
    }
    assert lint == {"name": "Lint and format with pinned Ruff", "run": COMMAND}


def test_pre_commit_uses_shared_runner():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    assert_hook_config(config)


def assert_hook_config(config):
    # Default files/stages must still include Python and pre-commit execution.
    assert config.keys() == {"repos", "exclude"}
    assert config["exclude"] == EXCLUDE
    assert isinstance(config["repos"], list) and config["repos"]
    hooks = [
        {
            "id": hook_id,
            "name": f"ruff {name}",
            "language": "system",
            "entry": f"{COMMAND} {command}",
            "require_serial": True,
            "types_or": ["python", "pyi"],
        }
        for hook_id, name, command in (
            ("ruff", "lint", "check"),
            ("ruff-format", "format", "format"),
        )
    ]
    assert yaml.safe_dump(config["repos"][0]) == yaml.safe_dump({"repo": "local", "hooks": hooks})
    # Check all other repos/hooks, including new IDs and additional_dependencies.
    assert "ruff" not in yaml.safe_dump(config["repos"][1:]).lower()


def test_make_uses_shared_runner():
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert_makefile(makefile)


def assert_makefile(makefile):
    assert re.findall(r"(?m)^\.PHONY: pre-push-ruff$", makefile) == [".PHONY: pre-push-ruff"]
    definitions = re.findall(r"^pre-push-ruff[^\n]*\n(?:\t[^\n]*\n)*", makefile, re.M)
    assert len(definitions) == 1
    assert re.fullmatch(
        r"pre-push-ruff:[ \t]*(?:#[^\n]*)?\n\t\$\(PYTHON\) scripts/ci_ruff\.py\n",
        definitions[0],
    )
    # Keep the execution context simple: no includes, generated rules, alternate
    # shell, ignored failures, target-specific assignments, or recipe prefixes.
    assert not re.search(
        r"(?m)^(?:-?include|sinclude|define|override|export|unexport|ifeq|ifneq|ifdef|ifndef)\b"
        r"|\$\((?:eval|file)\b"
        r"|(?m:^\s*(?:SHELL|\.SHELLFLAGS|\.RECIPEPREFIX|MAKEFLAGS|GNUMAKEFLAGS|MAKEFILES)\s*[:?+!]?=)"
        r"|(?m:^\.(?:ONESHELL|IGNORE|SILENT|POSIX|SECONDEXPANSION)\s*:)",
        makefile,
    )
    assert re.findall(r"(?m)^PYTHON\s*:?=\s*(.*?)\s*$", makefile) == ["python3"]


MAKE = shutil.which("make")
# Names that GNU Make itself adds to a recipe's environment, plus those that
# /bin/sh adds when it runs a recipe line.
MAKE_ADDITIONS = re.compile(r"MAKELEVEL|MAKEFLAGS|MFLAGS|MAKE_TERMINAL_.*")
SHELL_ADDITIONS = {"PWD", "OLDPWD", "SHLVL", "_"}
STUB = (
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "record = {'executable': sys.executable, 'argv': sys.argv, 'environ': dict(os.environ)}\n"
    "Path(__file__).with_name('record.json').write_text(json.dumps(record), encoding='utf-8')\n"
)
PROBE = (
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
)


def known_env(bindir="/usr/local/bin"):
    """The fixed environment given to make; it holds the names a Makefile could abuse."""
    return {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": "/known/home",
        "TMPDIR": "/known/tmp",
        "USER": "known-user",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONPATH": "/known/pythonpath",
        "PYTHONUSERBASE": "/known/userbase",
        "VIRTUAL_ENV": "/known/venv",
        "PIP_INDEX_URL": "http://known.invalid/simple",
        "PIP_CONFIG_FILE": "/known/pip.conf",
        "UV_INDEX_URL": "http://known.invalid/uv",
        "UV_CACHE_DIR": "/known/uv-cache",
        "XDG_CACHE_HOME": "/known/cache",
    }


def run_make(root, args, env):
    return subprocess.run(
        [MAKE, "--no-print-directory", *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )


def make_variables(database):
    """Return (name, origin) for each variable in the `make -p` database."""
    section = database.split("# Variables\n", 1)[1].split("# variable set hash-table stats", 1)[0]
    origin = None
    found = []
    for line in section.splitlines():
        if line.startswith("# "):
            origin = line[2:]
        elif origin is not None:
            match = re.match(r"(?:define\s+)?([^\s:=?+!]+)", line)
            if match:
                found.append((match.group(1), origin))
    return found


def pattern_variables(database, target):
    """Return the names of pattern-specific variables whose pattern matches target."""
    if "# Pattern-specific Variable Values\n" not in database:
        return []
    section = database.split("# Pattern-specific Variable Values\n", 1)[1].split(
        "# Directories", 1
    )[0]
    names = []
    applies = False
    for line in section.splitlines():
        header = re.fullmatch(r"(\S+) :", line)
        if header:
            prefix, _, suffix = header.group(1).partition("%")
            applies = (
                target.startswith(prefix)
                and target.endswith(suffix)
                and len(target) >= len(prefix + suffix)
            )
        elif applies:
            name = re.match(r"# (\S+) (?::{0,3}|\?|\+|!)= ", line)
            if name:
                names.append(name.group(1))
    return names


def assert_make_target(root, env=None):
    if not MAKE:
        pytest.skip("GNU Make is optional; the source contract is checked on every platform")
    env = known_env() if env is None else env
    base = ["-rRp", "--always-make", "--dry-run"]
    result = run_make(root, [*base, "pre-push-ruff"], env)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.split("# GNU Make", 1)[0] == "python3 scripts/ci_ruff.py\n"
    assert re.findall(r"(?m)^pre-push-ruff:.*$", result.stdout) == ["pre-push-ruff:"]
    # Compare effective shell settings with Make's own platform defaults, not
    # just literal assignments: variable-expanded names can override these too.
    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / "plain.mk"
        plain.write_text("PYTHON := python3\npre-push-ruff:\n", encoding="utf-8")
        defaults = run_make(root, [*base, "-f", str(plain), "pre-push-ruff"], env)
    assert defaults.returncode == 0, defaults.stderr
    shell_settings = r"(?m)^(?:SHELL|\.SHELLFLAGS|\.RECIPEPREFIX|PYTHON|MAKEFLAGS|GNUMAKEFLAGS|MAKEFILES)\s*:?=.*$"
    assert sorted(re.findall(shell_settings, result.stdout)) == sorted(
        re.findall(shell_settings, defaults.stdout)
    )
    assert not re.search(
        r"(?m)^\.(?:IGNORE|ONESHELL|SILENT|POSIX|SECONDEXPANSION|EXPORT_ALL_VARIABLES):",
        result.stdout,
    )
    # A variable that the Makefile sets and the environment also gives to make
    # reaches the recipe with the Makefile's value, so the Makefile may not
    # assign any such name, in any form or at any indentation.
    assigned = [
        name
        for name, origin in make_variables(result.stdout)
        if not origin.startswith(("default", "automatic", "environment")) and name in env
    ]
    assert assigned == []
    # No pattern-specific variable may apply to the target ("pre-push-ruff:"
    # lines with a variable were refused above).
    assert pattern_variables(result.stdout, "pre-push-ruff") == []
    assert_recipe_environment(root, env)


def assert_recipe_environment(root, env):
    """The recipe environment is the given one plus Make's own additions.

    Make does not record `export` and `unexport` in its database, so ask it
    through a probe target of a second makefile that runs in the same Make.
    """
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "probe.py"
        out = Path(tmp) / "environ.json"
        probe.write_text(PROBE, encoding="utf-8")
        probe_mk = Path(tmp) / "probe.mk"
        recipe = f'"{sys.executable}" -I "{probe}" "{out}"'.replace("$", "$$")
        probe_mk.write_text(f"tokenpak-env-probe:\n\t@{recipe}\n", encoding="utf-8")
        result = run_make(root, ["-f", "Makefile", "-f", str(probe_mk), "tokenpak-env-probe"], env)
        assert result.returncode == 0, result.stderr
        assert_environment(json.loads(out.read_text(encoding="utf-8")), env)


def assert_environment(recipe_env, env):
    extra = {
        name
        for name in recipe_env
        if name not in env and not MAKE_ADDITIONS.fullmatch(name) and name not in SHELL_ADDITIONS
    }
    assert extra == set()
    for name, value in env.items():
        assert recipe_env.get(name) == value


def assert_make_execution(root, tmp):
    """Run the real `make pre-push-ruff` on a copy of the Makefile with a stub runner."""
    if not MAKE:
        pytest.skip("GNU Make is optional; the source contract is checked on every platform")
    tree = Path(tmp) / "tree"
    (tree / "scripts").mkdir(parents=True)
    shutil.copyfile(Path(root) / "Makefile", tree / "Makefile")
    (tree / "scripts" / "ci_ruff.py").write_text(STUB, encoding="utf-8")
    bindir = Path(tmp) / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    env = known_env(bindir)
    result = run_make(tree, ["pre-push-ruff"], env)
    assert result.returncode == 0, result.stderr
    assert (tree / "scripts" / "record.json").is_file(), "the stub runner did not run"
    record = json.loads((tree / "scripts" / "record.json").read_text(encoding="utf-8"))
    resolved = shutil.which("python3", path=env["PATH"])
    assert resolved == str(bindir / "python3")
    assert os.path.samefile(record["executable"], resolved)
    assert record["executable"] == resolved
    assert record["argv"] == ["scripts/ci_ruff.py"]
    assert_environment(record["environ"], env)


def test_make_effective_target():
    assert_make_target(ROOT)


def test_make_execution_runs_shared_runner(tmp_path):
    assert_make_execution(ROOT, tmp_path)


@pytest.mark.parametrize("event", ["push", "pull_request"])
@pytest.mark.parametrize("path", sorted(PIN_PATHS))
def test_lint_rejects_omitted_trigger_path(event, path):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    workflow[True][event]["paths"].remove(path)
    with pytest.raises(AssertionError):
        assert_lint_workflow(workflow)


WORKFLOW_DRIFTS = [
    (("env",), {"PATH": "/tmp", "PYTEST_ADDOPTS": "--ignore=tests/ci"}),
    (("defaults",), {"run": {"shell": "bash", "working-directory": "elsewhere"}}),
    (("concurrency", "cancel-in-progress"), False),
    (("concurrency", "cancel-in-progress"), 1),
    (("concurrency", "group"), "unrelated"),
    (("permissions", "contents"), "none"),
    (("name",), "Renamed CI"),
    ((True, "schedule"), [{"cron": "0 0 * * *"}]),
    ((True, "workflow_dispatch"), {"inputs": {}}),
    *[
        ((True, event, key), value)
        for event in ("push", "pull_request")
        for key, value in (
            ("branches", ["elsewhere"]),
            ("paths", [*sorted(PIN_PATHS), "!pyproject.toml"]),
            ("paths-ignore", ["pyproject.toml"]),
            ("types", ["closed"]),
            ("paths", "pyproject.toml"),
            ("paths", set(PIN_PATHS)),
        )
    ],
    *[
        (("jobs", "lint", key), value)
        for key, value in (
            ("name", "Renamed lint"),
            ("runs-on", "windows-latest"),
            ("if", "false"),
            ("env", {"PATH": "/tmp"}),
            ("defaults", {"run": {"working-directory": "elsewhere"}}),
            ("container", {"image": "python", "env": {"PATH": "/tmp"}}),
            ("strategy", {"matrix": {"skip": [True]}}),
            ("concurrency", "other"),
            ("continue-on-error", True),
        )
    ],
    *[
        (("jobs", "lint", "steps", step, key), value)
        for step in (0, 1, 2)
        for key, value in (
            ("env", {"PATH": "/tmp", "PYTEST_ADDOPTS": "-k nothing"}),
            ("shell", "bash"),
            ("working-directory", "elsewhere"),
            ("if", "false"),
            ("continue-on-error", True),
        )
    ],
    (("jobs", "lint", "steps", 0, "with"), {"ref": "old-branch"}),
    (("jobs", "lint", "steps", 0, "uses"), "actions/checkout@main"),
    (("jobs", "lint", "steps", 0, "name"), "Different checkout"),
    (("jobs", "lint", "steps", 1, "uses"), "actions/setup-python@main"),
    (("jobs", "lint", "steps", 1, "with", "python-version"), "3.10"),
    (("jobs", "lint", "steps", 1, "with", "cache"), "poetry"),
    (("jobs", "lint", "steps", 1, "with", "architecture"), "arm64"),
    *[
        (("jobs", "lint", "steps", 2, "run"), COMMAND + suffix)
        for suffix in (
            " || true",
            "; exit 0",
            " --no-cov",
            " -k nothing",
            " -m nothing",
            " --deselect=tests/ci",
            " --ignore=tests/ci",
            " check tokenpak/",
        )
    ],
    (("jobs", "lint", "steps", 2, "name"), "Different command"),
]


@pytest.mark.parametrize("path,value", WORKFLOW_DRIFTS)
def test_lint_rejects_context_drift(path, value):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    target = workflow
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(AssertionError):
        assert_lint_workflow(workflow)


@pytest.mark.parametrize(
    "step",
    [
        {"run": 'echo PATH=/tmp >> "$GITHUB_ENV"'},
        {"run": 'echo /tmp >> "$GITHUB_PATH"'},
        {"uses": "example/other@" + "a" * 40},
        {"run": 'echo "[tool.ruff]" > pyproject.toml'},
    ],
)
def test_lint_rejects_added_preceding_step(step):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    workflow["jobs"]["lint"]["steps"].insert(2, step)
    with pytest.raises(AssertionError):
        assert_lint_workflow(workflow)


def test_action_pin_updates_remain_supported():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    for step in workflow["jobs"]["lint"]["steps"][:2]:
        step["uses"] = step["uses"].split("@")[0] + "@" + "a" * 40
    assert_lint_workflow(workflow)


@pytest.mark.parametrize(
    "key,value",
    [
        ("files", r"\.txt$"),
        ("exclude", r"\.pyi?$"),
        ("default_stages", ["manual"]),
        ("default_language_version", {"python": "python2"}),
        ("fail_fast", True),
    ],
)
def test_hooks_reject_global_context(key, value):
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    config[key] = value
    with pytest.raises(AssertionError):
        assert_hook_config(config)


@pytest.mark.parametrize("repos", [None, [], {}, "local", 1, True])
def test_hooks_reject_malformed_repos(repos):
    with pytest.raises(AssertionError):
        assert_hook_config({"exclude": EXCLUDE, "repos": repos})


@pytest.mark.parametrize("hook", [0, 1])
@pytest.mark.parametrize(
    "key,value",
    [
        ("entry", "ruff check"),
        ("name", "other"),
        ("id", "other"),
        ("language", "python"),
        ("require_serial", False),
        ("require_serial", 1),
        ("types_or", ["text"]),
        ("types", ["text"]),
        ("exclude_types", ["python"]),
        ("files", r"\.txt$"),
        ("exclude", r"\.pyi?$"),
        ("stages", ["manual"]),
        ("pass_filenames", False),
        ("args", ["--config", "other.toml"]),
        ("additional_dependencies", ["ruff==0.4.4"]),
        ("always_run", False),
        ("language_version", "python2"),
    ],
)
def test_hooks_reject_hook_context(hook, key, value):
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    config["repos"][0]["hooks"][hook][key] = value
    with pytest.raises(AssertionError):
        assert_hook_config(config)


@pytest.mark.parametrize("change", ["repo", "rev", "extra-hook", "extra-repo", "dependency"])
def test_hooks_reject_independent_pin_under_any_id(change):
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    extra = {
        "id": "other-lint",
        "name": "other",
        "language": "system",
        "entry": "uvx --from ruff==0.4.4 ruff check",
    }
    if change == "repo":
        config["repos"][0]["repo"] = "https://github.com/astral-sh/ruff-pre-commit"
    elif change == "rev":
        config["repos"][0]["rev"] = "v0.4.4"
    elif change == "extra-hook":
        config["repos"][0]["hooks"].append(extra)
    elif change == "extra-repo":
        config["repos"].append({"repo": "local", "hooks": [extra]})
    else:
        config["repos"][1]["hooks"][0]["additional_dependencies"] = ["ruff==0.4.4"]
    with pytest.raises(AssertionError):
        assert_hook_config(config)


MAKE_DRIFTS = [
    (".PHONY: pre-push-ruff\n", ""),
    ("pre-push-ruff:", "pre-push-ruff: lint"),
    ("pre-push-ruff:", "pre-push-ruff::"),
    (
        "\t$(PYTHON) scripts/ci_ruff.py",
        "\t$(PYTHON) scripts/ci_ruff.py\n\tuvx ruff==0.4.4 check tokenpak/",
    ),
    ("\t$(PYTHON) scripts/ci_ruff.py", "\t$(PYTHON) scripts/ci_ruff.py || true"),
    ("\t$(PYTHON) scripts/ci_ruff.py", "\t$(PYTHON) scripts/ci_ruff.py; exit 0"),
    ("\t$(PYTHON) scripts/ci_ruff.py", "\t-$(PYTHON) scripts/ci_ruff.py"),
    ("\t$(PYTHON) scripts/ci_ruff.py", "\t$(PYTHON) scripts/ci_ruff.py check tokenpak/"),
    ("PYTHON      := python3", "PYTHON      := false"),
]


@pytest.mark.parametrize("old,new", MAKE_DRIFTS)
def test_make_rejects_target_drift(old, new):
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert old in makefile
    with pytest.raises(AssertionError):
        assert_makefile(makefile.replace(old, new))


@pytest.mark.parametrize(
    "addition",
    [
        "pre-push-ruff:\n\tuvx ruff==0.4.4 check tokenpak/\n",
        "pre-push-ruff: PYTHON=false\n",
        "include other.mk\n",
        "$(eval pre-push-ruff: lint)\n",
        "SHELL := /bin/false\n",
        ".SHELLFLAGS := -c -i\n",
        ".IGNORE: pre-push-ruff\n",
        ".ONESHELL:\n",
        ".RECIPEPREFIX := >\n",
        "MAKEFLAGS := -i\n",
        "export PATH := /tmp\n",
        "override PYTHON := false\n",
    ],
)
def test_make_rejects_second_definition_and_context(addition):
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_makefile(makefile + "\n" + addition)


@pytest.mark.parametrize(
    "addition",
    [
        "name := pre-push-ruff\n$(name): silent\nsilent:\n",
        "name := pre-push-ruff\n$(name):\n\ttrue\n",
        "extra: ;\n$(warning changed make context)\n",
        "PYTHON := false\n",
        "context := SHELL\n$(context) := /bin/false\n",
        "context := .SHELLFLAGS\n$(context) := -c -i\n",
        "context := .IGNORE\n$(context): pre-push-ruff\n",
        "context := PYTHON\n$(context) := -python3\n",
        "context := MAKEFLAGS\n$(context) := -i\n",
        "context := .EXPORT_ALL_VARIABLES\n$(context):\n",
    ],
)
def test_make_rejects_effective_context(tmp_path, addition):
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    (tmp_path / "Makefile").write_text(makefile + "\n" + addition, encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_make_target(tmp_path)


def environment_cases(planted):
    """Makefile additions that change what the recipe sees (None when the case needs the planted dir)."""
    lines = (Path(ROOT / "Makefile").read_text(encoding="utf-8")).splitlines(keepends=True)
    after_line_8 = "".join(lines[:8]) + "PATH := /nonexistent\n" + "".join(lines[8:])
    return {
        "path-append": ("append", "PATH := /nonexistent\n"),
        "path-after-line-8": ("replace", after_line_8),
        "path-recursive": ("append", "PATH = /nonexistent\n"),
        "path-planted-python": ("append", f"PATH := {planted}:$(PATH)\n"),
        "path-computed-name": ("append", "context := PATH\n$(context) := /nonexistent\n"),
        "indented-export-path": ("append", " export PATH := /nonexistent\n"),
        "indented-export-index": (
            "append",
            " export PIP_INDEX_URL := http://127.0.0.1:9/simple\n",
        ),
        "home": ("append", "HOME := /nonexistent\n"),
        "target-specific-computed-name": (
            "append",
            "name := pre-push-ruff\n$(name): PATH := /nonexistent\n",
        ),
        "override-home": ("append", "override HOME := /nonexistent\n"),
        "home-append": ("append", "HOME += x\n"),
        "pattern-specific": ("append", "%: PATH := /nonexistent\n"),
        "indented-unexport": ("append", " unexport PATH\n"),
        "tab-export-between-rules": (
            "replace",
            "".join(lines).replace(
                "\nlint:", "\nfoo := bar\n\texport PATH := /nonexistent\nlint:", 1
            ),
        ),
        "export-new-name": ("append", "export EXTRA := 1\n"),
        "export-all": ("append", ".EXPORT_ALL_VARIABLES:\n"),
        "define-path": ("append", "define PATH\n/nonexistent\nendef\n"),
        "shell-assign": ("append", "PATH != echo /nonexistent\n"),
        "double-colon-home": ("append", "HOME ::= /nonexistent\n"),
        "triple-colon-home": ("append", "HOME :::= /nonexistent\n"),
    }


ENVIRONMENT_CASES = sorted(environment_cases("/planted"))


def write_case(tmp_path, name):
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "python3").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (planted / "python3").chmod(0o755)
    mode, text = environment_cases(planted)[name]
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    tree = tmp_path / "case"
    (tree / "scripts").mkdir(parents=True)
    (tree / "Makefile").write_text(
        makefile + "\n" + text if mode == "append" else text, encoding="utf-8"
    )
    return tree


@pytest.mark.parametrize("name", ENVIRONMENT_CASES)
def test_make_rejects_recipe_environment_change(tmp_path, name):
    tree = write_case(tmp_path, name)
    with pytest.raises(AssertionError):
        assert_make_target(tree)


@pytest.mark.parametrize("name", ENVIRONMENT_CASES)
def test_make_execution_rejects_recipe_environment_change(tmp_path, name):
    tree = write_case(tmp_path, name)
    with pytest.raises(AssertionError):
        assert_make_execution(tree, tmp_path / "run")


@pytest.mark.parametrize(
    "addition",
    [
        "",
        "FOO := bar\n",
        "FOO = bar\nBAR := $(FOO)\n",
        "other:\n\t@PATH=/nonexistent:$$PATH true\n",
        "other: FOO := bar\nother:\n\t@true\n",
    ],
)
def test_make_accepts_unexported_new_names_and_recipe_local_path(tmp_path, addition):
    tree = write_case(tmp_path, "export-new-name")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    (tree / "Makefile").write_text(makefile + "\n" + addition, encoding="utf-8")
    assert_make_target(tree)
    assert_make_execution(tree, tmp_path / "run")


@pytest.mark.parametrize("args", [[], ["check", "example.py"], ["format", "example.py"]])
@pytest.mark.parametrize("uvx", [False, True])
def test_runner_passes_dev_pin_to_ruff(tmp_path, monkeypatch, args, uvx):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project.optional-dependencies]\ndev = ["ruff==99.98.97"]\n', encoding="utf-8"
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(ci_ruff, "ROOT", tmp_path)
    monkeypatch.setattr(ci_ruff.shutil, "which", lambda name: name if uvx else None)
    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["ci_ruff.py", *args])

    assert ci_ruff.main() == 0
    if uvx:
        assert len(calls) == (2 if args else 3)
        assert all(command[:4] == ["uvx", "--from", "ruff==99.98.97", "ruff"] for command in calls)
    else:
        venv, install, *checks = calls
        assert venv[:3] == [sys.executable, "-m", "venv"]
        assert install[1:] == [
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "ruff==99.98.97",
        ]
        assert len(checks) == (1 if args else 2)
        assert all(command[:4] == [install[0], "-I", "-m", "ruff"] for command in checks)
    if args:
        command, filename = args
        flags = ["--fix", "--exit-non-zero-on-fix"] if command == "check" else []
        assert calls[-1][4:] == [command, "--force-exclude", *flags, "--", filename]


def test_project_has_exact_dev_pin():
    ci_ruff.ruff_pin(ROOT / "pyproject.toml")


@pytest.mark.parametrize("args", [[], ["check", "example.py"], ["format", "example.pyi"]])
@pytest.mark.parametrize("result", [0, 1, 2])
def test_clean_python_bootstraps_tomli_and_preserves_arguments(tmp_path, monkeypatch, args, result):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return CompletedProcess(command, result if len(calls) == 3 else 0)

    monkeypatch.setattr(ci_ruff, "tomllib", None)
    monkeypatch.setattr(ci_ruff, "ROOT", tmp_path)
    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["ci_ruff.py", *args])
    assert ci_ruff.main() == result
    venv, install, retry = [command for command, _ in calls]
    assert venv[:3] == [sys.executable, "-m", "venv"]
    assert install[1:] == ["-m", "pip", "install", "--disable-pip-version-check", "tomli"]
    assert retry == [install[0], "-I", str(Path(ci_ruff.__file__).resolve()), *args]
    assert all(kwargs["cwd"] == tmp_path for _, kwargs in calls)
    assert calls[0][1]["check"] is True and calls[1][1]["check"] is True
    assert not Path(venv[-1]).exists()


@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize("failure", ["temporary-directory", "venv", "install"])
def test_bootstrap_failure_propagates_and_cleans_up(tmp_path, monkeypatch, bootstrap, failure):
    (tmp_path / "pyproject.toml").write_text(
        '[project.optional-dependencies]\ndev = ["ruff==99.98.97"]\n'
    )
    monkeypatch.setattr(ci_ruff, "ROOT", tmp_path)
    monkeypatch.setattr(ci_ruff.shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["ci_ruff.py"])
    if bootstrap:
        monkeypatch.setattr(ci_ruff, "tomllib", None)
    directories = []

    def run(command, **kwargs):
        if command[1:3] == ["-m", "venv"]:
            directories.append(Path(command[-1]))
            if failure == "venv":
                raise subprocess.CalledProcessError(1, command)
        elif failure == "install":
            raise subprocess.CalledProcessError(1, command)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    if failure == "temporary-directory":

        def denied(**kwargs):
            raise PermissionError("temporary directory denied")

        monkeypatch.setattr(ci_ruff.tempfile, "TemporaryDirectory", denied)
    with pytest.raises(
        PermissionError if failure == "temporary-directory" else subprocess.CalledProcessError
    ):
        ci_ruff.main()
    assert all(not directory.exists() for directory in directories)


@pytest.mark.parametrize("codes,expected", [([0, 0], 0), ([1, 0], 1), ([0, 2], 2), ([2, 1], 2)])
def test_both_checks_run_and_preserve_failure(monkeypatch, codes, expected):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return CompletedProcess(command, codes[len(calls) - 1])

    monkeypatch.setattr(ci_ruff.subprocess, "run", run)
    assert ci_ruff.run_checks(["ruff"], ci_ruff.CHECKS) == expected
    assert calls == [["ruff", *check] for check in ci_ruff.CHECKS]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        "ruff==0.17.6",
        0,
        -1,
        0.5,
        True,
        float("nan"),
        float("inf"),
        10**400,
        [None],
        [False],
        [1],
        [{}],
        [[]],
        [""],
        ["ruff"],
        ["ruff>=0.17.6"],
        ["ruff==0.17.6", "ruff==0.16.0"],
        ["ruff==0.17.6", "ruff[extra]==0.16.0"],
        ["ruff==\ud800"],
        ["ruff==0.17.6; python_version > '3.10'"],
    ],
)
def test_invalid_dev_pin_is_reported(tmp_path, monkeypatch, value):
    project = tmp_path / "pyproject.toml"
    project.write_bytes(b"")
    monkeypatch.setattr(
        ci_ruff.tomllib,
        "load",
        lambda stream: {"project": {"optional-dependencies": {"dev": value}}},
    )
    with pytest.raises(SystemExit, match="pyproject.toml dev extra"):
        ci_ruff.ruff_pin(project)


@pytest.mark.parametrize(
    "contents",
    [
        b"",
        b"\xef\xbb\xbf",
        b"[project]\n",
        b"[project.optional-dependencies]\n",
        b"[project.optional-dependencies]\ndev = [",
        b"\xff",
    ],
)
def test_unreadable_or_missing_dev_extra_is_reported(tmp_path, contents):
    project = tmp_path / "pyproject.toml"
    project.write_bytes(contents)
    with pytest.raises(SystemExit, match="pyproject.toml"):
        ci_ruff.ruff_pin(project)
    project.unlink()
    with pytest.raises(SystemExit, match="pyproject.toml"):
        ci_ruff.ruff_pin(project)


@pytest.mark.parametrize("pin", ["ruff==0.0.0", "ruff==99.98.97"])
def test_dev_pin_updates_and_unrelated_packages(tmp_path, pin):
    project = tmp_path / "pyproject.toml"
    project.write_text(
        f'[project.optional-dependencies]\ndev = ["ruff-extra==1", "ruff.other==1", "{pin}"]\n'
    )
    assert ci_ruff.ruff_pin(project) == pin


@pytest.mark.parametrize(
    "args",
    [
        ["check"],
        ["format"],
        ["unknown"],
        ["unknown", "example.py"],
        ["check", "\ud800.py"],
        ["format", "\ud800.pyi"],
    ],
)
def test_invalid_hook_arguments_are_reported(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["ci_ruff.py", *args])
    monkeypatch.setattr(
        ci_ruff, "ruff_pin", lambda _: pytest.fail("invalid arguments reached Ruff selection")
    )
    with pytest.raises(SystemExit) as error:
        ci_ruff.main()
    assert error.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_output_failure_is_not_reported_as_success(monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sys, "argv", ["ci_ruff.py"])
    monkeypatch.setattr("builtins.print", full)
    with pytest.raises(OSError, match="No space left"):
        ci_ruff.main()
