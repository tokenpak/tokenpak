"""Keep every Ruff entry point on the dev extra's pin."""

import os
import re
import shutil
import subprocess
import sys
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


def test_make_effective_target():
    assert_make_target(ROOT)


def assert_make_target(root):
    if not shutil.which("make"):
        pytest.skip("GNU Make is optional; the source contract is checked on every platform")
    result = subprocess.run(
        ["make", "-rRp", "--no-print-directory", "--always-make", "--dry-run", "pre-push-ruff"],
        cwd=root,
        env={
            key: value
            for key, value in os.environ.items()
            if key not in {"MAKEFLAGS", "MAKEFILES", "GNUMAKEFLAGS"}
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert result.stdout.split("# GNU Make", 1)[0] == "python3 scripts/ci_ruff.py\n"
    assert re.findall(r"(?m)^pre-push-ruff:.*$", result.stdout) == ["pre-push-ruff:"]
    # Compare effective shell settings with Make's own platform defaults, not
    # just literal assignments: variable-expanded names can override these too.
    defaults = subprocess.run(
        [
            "make",
            "-rRp",
            "--no-print-directory",
            "--always-make",
            "--dry-run",
            "-f",
            "-",
            "pre-push-ruff",
        ],
        input="PYTHON := python3\npre-push-ruff:\n",
        cwd=root,
        env={
            key: value
            for key, value in os.environ.items()
            if key not in {"MAKEFLAGS", "MAKEFILES", "GNUMAKEFLAGS"}
        },
        capture_output=True,
        text=True,
        check=True,
    )
    shell_settings = r"(?m)^(?:SHELL|\.SHELLFLAGS|\.RECIPEPREFIX|PYTHON|MAKEFLAGS|GNUMAKEFLAGS|MAKEFILES)\s*:?=.*$"
    assert sorted(re.findall(shell_settings, result.stdout)) == sorted(
        re.findall(shell_settings, defaults.stdout)
    )
    assert not re.search(
        r"(?m)^\.(?:IGNORE|ONESHELL|SILENT|POSIX|SECONDEXPANSION|EXPORT_ALL_VARIABLES):",
        result.stdout,
    )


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
