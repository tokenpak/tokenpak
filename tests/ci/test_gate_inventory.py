"""Check workflow inventory coverage and checksums before pushing."""

import os
import re
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from scripts.ci.verify_selected_jobs import JOB_NAMES
from tests.ci._bash import runner_env, workflow_bash

if sys.version_info < (3, 11):
    import tomli as tomllib
else:
    import tomllib

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
INVENTORY = GITHUB / "gate-inventory"
WORKFLOWS = GITHUB / "workflows"
BASH = workflow_bash()


def keep_workflow(workflow: Path, entry: Path) -> None:
    kept = workflow.with_name("kept.yml")
    contents = b"name: Kept\n"
    kept.write_bytes(contents)
    entry.with_name("kept.yml.sha256").write_bytes(
        f"{sha256(contents).hexdigest()}  .github/workflows/kept.yml\n".encode()
    )


def replace_with_symlink(path: Path, target: Path) -> None:
    path.rename(target)
    try:
        path.symlink_to(target)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        pytest.skip("Creating symlinks requires Windows Developer Mode or symlink privilege")


def test_workflows_have_matching_inventory_entries() -> None:
    autocrlf = False
    if os.name == "nt":
        setting = subprocess.run(
            ["git", "config", "--get", "core.autocrlf"], cwd=ROOT, capture_output=True, check=False
        )
        autocrlf = setting.stdout.strip().lower() in {b"true", b"on", b"yes", b"1"}
    assert_workflow_entries(WORKFLOWS, INVENTORY, autocrlf_root=ROOT if autocrlf else None)


def checkout_bytes(path: Path, autocrlf_root: Path | None) -> bytes:
    data = path.read_bytes()
    if autocrlf_root is None or b"\r\n" not in data:
        return data
    indexed = subprocess.run(
        ["git", "show", f":{path.relative_to(autocrlf_root).as_posix()}"],
        cwd=autocrlf_root,
        capture_output=True,
        check=False,
    )
    # Use the index only when Git's complete LF-to-CRLF conversion explains the
    # checkout bytes. This preserves staged CRLF and actual worktree changes.
    if indexed.returncode == 0 and indexed.stdout.replace(b"\n", b"\r\n") == data:
        return indexed.stdout
    return data


def assert_workflow_entries(
    workflows: Path, inventory: Path, *, autocrlf_root: Path | None = None
) -> None:
    for workflow in sorted((*workflows.glob("*.yml"), *workflows.glob("*.yaml"))):
        entry = inventory / f"{workflow.name}.sha256"
        assert entry.is_file() and not entry.is_symlink(), f"Missing inventory entry {entry}"
        digest = sha256(checkout_bytes(workflow, autocrlf_root)).hexdigest()
        expected = f"{digest}  .github/workflows/{workflow.name}\n".encode()
        assert checkout_bytes(entry, autocrlf_root) == expected, (
            f"Hash mismatch or invalid entry in {entry}"
        )


def test_inventory_has_only_workflow_entries_and_readme() -> None:
    assert_inventory_entries(WORKFLOWS, INVENTORY)


def assert_inventory_entries(workflows: Path, inventory: Path) -> None:
    for entry in sorted(inventory.iterdir()):
        assert entry.is_file() and not entry.is_symlink(), f"Unexpected inventory file {entry}"
        if entry.name == "README.md":
            continue
        assert entry.name.endswith((".yml.sha256", ".yaml.sha256")), (
            f"Unexpected inventory file {entry}"
        )
        workflow = workflows / entry.name.removesuffix(".sha256")
        assert workflow.is_file(), f"Inventory entry {entry} has no workflow"


@pytest.fixture(params=["yml", "yaml"])
def inventory_checkout(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Path]:
    workflow = tmp_path / ".github/workflows" / f"sample.{request.param}"
    workflow_path = workflow.relative_to(tmp_path).as_posix()
    entry = tmp_path / ".github/gate-inventory" / f"{workflow.name}.sha256"
    workflow.parent.mkdir(parents=True)
    entry.parent.mkdir()
    (entry.parent / "README.md").touch()
    workflow.write_bytes(b"name: Sample\n")
    digest = sha256(workflow.read_bytes()).hexdigest()
    entry.write_bytes(f"{digest}  {workflow_path}\n".encode())
    return workflow, entry


def test_local_inventory_checks(inventory_checkout: tuple[Path, Path]) -> None:
    workflow, entry = inventory_checkout
    assert_workflow_entries(workflow.parent, entry.parent)
    assert_inventory_entries(workflow.parent, entry.parent)

    workflow.write_bytes(b"name: Changed\n")
    with pytest.raises(AssertionError, match="Hash mismatch"):
        assert_workflow_entries(workflow.parent, entry.parent)

    keep_workflow(workflow, entry)
    workflow.unlink()
    with pytest.raises(AssertionError, match="has no workflow"):
        assert_inventory_entries(workflow.parent, entry.parent)

    workflow.touch()
    entry.unlink()
    with pytest.raises(AssertionError, match="Missing inventory entry"):
        assert_workflow_entries(workflow.parent, entry.parent)


def test_local_inventory_rejects_symlinked_entry(
    tmp_path: Path, inventory_checkout: tuple[Path, Path]
) -> None:
    workflow, entry = inventory_checkout
    replace_with_symlink(entry, tmp_path / "matching-entry")
    with pytest.raises(AssertionError, match="Missing inventory entry"):
        assert_workflow_entries(workflow.parent, entry.parent)
    with pytest.raises(AssertionError, match="Unexpected inventory file"):
        assert_inventory_entries(workflow.parent, entry.parent)


def test_local_inventory_checks_hidden_workflows(inventory_checkout: tuple[Path, Path]) -> None:
    workflow, entry = inventory_checkout
    hidden_workflow = workflow.with_name(f".{workflow.name}")
    hidden_entry = entry.with_name(f".{entry.name}")
    hidden_workflow.write_bytes(workflow.read_bytes())
    with pytest.raises(
        AssertionError, match=rf"Missing inventory entry.*{re.escape(hidden_entry.name)}"
    ):
        assert_workflow_entries(workflow.parent, entry.parent)

    hidden_entry.write_bytes(entry.read_bytes().replace(b"/sample.", b"/.sample."))
    assert_workflow_entries(workflow.parent, entry.parent)
    hidden_workflow.unlink()
    with pytest.raises(AssertionError, match=rf"{re.escape(hidden_entry.name)} has no workflow"):
        assert_inventory_entries(workflow.parent, entry.parent)


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_local_inventory_requires_regular_readme(
    tmp_path: Path, inventory_checkout: tuple[Path, Path], kind: str
) -> None:
    workflow, entry = inventory_checkout
    readme = entry.with_name("README.md")
    if kind == "directory":
        readme.unlink()
        readme.mkdir()
    else:
        replace_with_symlink(readme, tmp_path / "readme-target")
    with pytest.raises(AssertionError, match="Unexpected inventory file.*README[.]md"):
        assert_inventory_entries(workflow.parent, entry.parent)


def test_git_checkout_conversion(inventory_checkout: tuple[Path, Path], tmp_path: Path) -> None:
    workflow, entry = inventory_checkout

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    git("config", "core.autocrlf", "true")
    expected = {path: path.read_bytes() for path in (workflow, entry)}
    git("add", "--", *(path.relative_to(tmp_path).as_posix() for path in expected))
    for path in expected:
        path.unlink()
    git("checkout-index", "--all")
    for path, data in expected.items():
        assert path.read_bytes() == data.replace(b"\n", b"\r\n")
        assert checkout_bytes(path, tmp_path) == data
    assert_workflow_entries(workflow.parent, entry.parent, autocrlf_root=tmp_path)
    with pytest.raises(AssertionError, match="Hash mismatch"):
        assert_workflow_entries(workflow.parent, entry.parent)

    workflow.write_bytes(b"name: Changed\r\n")
    with pytest.raises(AssertionError, match="Hash mismatch"):
        assert_workflow_entries(workflow.parent, entry.parent, autocrlf_root=tmp_path)

    git("config", "core.autocrlf", "false")
    git("add", "--", workflow.relative_to(tmp_path).as_posix())
    assert checkout_bytes(workflow, tmp_path) == b"name: Changed\r\n"


def test_secret_scan_keeps_all_paths_in_scope() -> None:
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    # A rule with the ID of a default rule would replace it, and a rule can have
    # its own exceptions. tests/ci/test_secret_rules.py checks what the rules find.
    rules = config.pop("rules")
    assert [rule["id"] for rule in rules] == [
        "anthropic-value",
        "openai-value",
        "google-value",
        "service-value",
        "aws-secret-value",
        "private-key-base64",
    ]
    for rule in rules:
        assert set(rule) - {"entropy"} == {"id", "description", "regex", "keywords"}
    assert config == {
        "extend": {"useDefault": True},
        "allowlist": {
            "description": "Public digest for a locked wheel.",
            "regexes": ["eaaaef47c2406277181d2086484c317bf7fc433e2d5d03ff94f56b0dcec87471"],
        },
    }


@pytest.fixture(params=["gate-inventory-check.yml", "risk-selected-ci.yml"])
def inventory_command(request: pytest.FixtureRequest) -> tuple[str, bool]:
    standalone = request.param == "gate-inventory-check.yml"
    job, name = (
        ("gate-inventory", "Verify manifest coverage and checksums")
        if standalone
        else ("workflow_release", "Verify workflow inventory")
    )
    doc = yaml.safe_load((WORKFLOWS / request.param).read_bytes())
    step = next(step for step in doc["jobs"][job]["steps"] if step.get("name") == name)
    return step["run"], standalone


@pytest.mark.skipif(BASH is None, reason="Workflow steps require Bash")
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing",
        "missing-inventory",
        "missing-workflows",
        "empty-workflows",
        "changed-workflow",
        "crlf-workflow",
        "matching-crlf-workflow",
        "crlf-entry",
        "wrong-path",
        "empty",
        "bom-only",
        "invalid-bytes",
        "bad-digest",
        "one-space",
        "three-spaces",
        "no-newline",
        "extra-line",
        "orphan",
        "hidden-workflow",
        "hidden-orphan",
        "symlink-entry",
        "directory-readme",
        "symlink-readme",
        "unexpected",
        "hidden",
        "directory",
    ],
)
def test_workflow_inventory_step(
    tmp_path: Path,
    inventory_checkout: tuple[Path, Path],
    inventory_command: tuple[str, bool],
    case: str,
) -> None:
    workflow, entry = inventory_checkout
    line = entry.read_bytes()
    command, standalone = inventory_command
    standalone_cases = {"unexpected", "hidden", "directory", "directory-readme", "symlink-readme"}
    rejected = entry
    if case == "missing-inventory":
        shutil.rmtree(entry.parent)
        if standalone:
            rejected = entry.parent
    elif case in {"missing-workflows", "empty-workflows"}:
        workflow.unlink()
        entry.unlink()
        rejected = workflow.parent
        if case == "missing-workflows":
            workflow.parent.rmdir()
    elif case == "missing":
        entry.unlink()
    elif case == "changed-workflow":
        workflow.write_bytes(b"name: Changed\n")
    elif case in {"crlf-workflow", "matching-crlf-workflow"}:
        workflow.write_bytes(workflow.read_bytes().replace(b"\n", b"\r\n"))
        if case == "matching-crlf-workflow":
            entry.write_bytes(sha256(workflow.read_bytes()).hexdigest().encode() + line[64:])
    elif case == "orphan":
        keep_workflow(workflow, entry)
        workflow.unlink()
    elif case == "hidden-workflow":
        hidden = workflow.with_name(f".{workflow.name}")
        hidden.write_bytes(workflow.read_bytes())
        rejected = entry.with_name(f".{entry.name}")
    elif case == "hidden-orphan":
        rejected = entry.with_name(f".{entry.name}")
        rejected.write_bytes(line.replace(b"/sample.", b"/.sample."))
    elif case == "symlink-entry":
        replace_with_symlink(entry, tmp_path / "matching-entry")
    elif case in {"directory-readme", "symlink-readme"}:
        rejected = entry.with_name("README.md")
        if case == "directory-readme":
            rejected.unlink()
            rejected.mkdir()
        else:
            replace_with_symlink(rejected, tmp_path / "readme-target")
    elif case in {"unexpected", "hidden", "directory"}:
        rejected = (
            entry.parent
            / {"unexpected": "extra.txt", "hidden": ".hidden", "directory": "subdir"}[case]
        )
        if case == "directory":
            rejected.mkdir()
        else:
            rejected.touch()
    elif case != "valid":
        entry.write_bytes(
            {
                "wrong-path": line.replace(b"/sample.", b"/other."),
                "empty": b"",
                "bom-only": b"\xef\xbb\xbf",
                "invalid-bytes": b"\xff",
                "bad-digest": b"g" + line[1:],
                "one-space": line.replace(b"  ", b" "),
                "three-spaces": line.replace(b"  ", b"   "),
                "no-newline": line.rstrip(b"\n"),
                "extra-line": line * 2,
                "crlf-entry": line.replace(b"\n", b"\r\n"),
            }[case]
        )
    assert BASH is not None
    result = subprocess.run(
        [BASH, "-e", "-s"],
        input=command.encode(),
        cwd=tmp_path,
        env=runner_env(tmp_path / "bin"),
        capture_output=True,
        check=False,
    )
    if case in {"valid", "matching-crlf-workflow"} or (not standalone and case in standalone_cases):
        assert result.returncode == 0, result
    else:
        assert result.returncode == 1, result
        assert rejected.relative_to(tmp_path).as_posix().encode() in result.stdout
        if case == "missing-inventory" and standalone:
            assert b"Inventory directory" in result.stdout
        elif case == "missing-workflows":
            assert b"Workflow directory" in result.stdout
        elif case == "empty-workflows":
            assert b"No .yml or .yaml workflows" in result.stdout
        elif case in {"missing", "missing-inventory", "symlink-entry", "hidden-workflow"}:
            assert b"Missing inventory entry" in result.stdout
        elif case in {"orphan", "hidden-orphan"}:
            assert b"has no workflow" in result.stdout
            assert b"No .yml or .yaml workflows" not in result.stdout
        elif case in standalone_cases:
            assert b"Unexpected inventory file" in result.stdout
        else:
            assert b"Hash mismatch or invalid entry" in result.stdout


STANDALONE = "gate-inventory-check.yml"
RISK_SELECTED = "risk-selected-ci.yml"
FULL_PIN = r"[0-9a-fA-F]{40}"
INVENTORY_STEPS = {
    STANDALONE: ("gate-inventory", "Verify manifest coverage and checksums"),
    RISK_SELECTED: ("workflow_release", "Verify workflow inventory"),
}
RISK_CHECKOUT = "${{ needs.changes.outputs.head }}"
RISK_CONDITION = "${{ always() && needs.changes.outputs.run_workflow_release == 'true' }}"
SYNTAX_AND_PINS = """\
set -euo pipefail
{
  unset PRIVATE_TERMS  # Only the mask needs it.
  mapfile -t changed_workflows < <(
    git -c core.quotePath=false diff --name-only --diff-filter=ACMRTUXB \\
      "${{ needs.changes.outputs.base }}" \\
      "${{ needs.changes.outputs.head }}" -- \\
      '.github/workflows/*.yml' '.github/workflows/*.yaml'
  )
  if [[ ${#changed_workflows[@]} -eq 0 ]]; then
    changed_workflows=(.github/workflows/risk-selected-ci.yml)
  fi
  go run github.com/rhysd/actionlint/cmd/actionlint@<commit> \\
    -no-color "${changed_workflows[@]}"
  bash scripts/check-action-pins.sh
} 2>&1 | python3 -S scripts/release_gate/private_terms.py --mask
"""
GUARD_TESTS = """\
python -m pytest tests/release_gate/ tests/release_check/ tests/ci/ \\
  -q --tb=short --continue-on-collection-errors
"""
RELEASE_CHECKS = """\
set -eo pipefail
env -u PRIVATE_TERMS python scripts/release_gate/gen_workflow_steps.py --check 2>&1 \\
  | python3 -S scripts/release_gate/private_terms.py --mask
python -S scripts/release_check/release_check.py
"""
PRIVATE_LIST = {"PRIVATE_TERMS": "${{ secrets.PRIVATE_TERMS }}"}


def inventory_workflow(filename: str) -> dict:
    return yaml.load((WORKFLOWS / filename).read_bytes(), Loader=yaml.BaseLoader)


def assert_inventory_job(filename: str, workflow: dict) -> None:
    standalone = filename == STANDALONE
    job_id, step_name = INVENTORY_STEPS[filename]
    expected_events = (
        {"pull_request": {"paths": [".github/**"]}}
        if standalone
        else {
            "pull_request": {"branches": ["main", "develop"]},
            "push": {"branches": ["main", "develop"]},
            "workflow_dispatch": {
                "inputs": {
                    "base_sha": {
                        "description": "Exact ancestor commit for delta trust and secret scans",
                        "required": "true",
                        "type": "string",
                    }
                }
            },
        }
    )
    expected_workflow = {
        "name": "Gate inventory check" if standalone else "Risk-selected CI",
        "on": expected_events,
        "permissions": {"contents": "read"},
    }
    if not standalone:
        expected_workflow["concurrency"] = {
            "group": "risk-selected-${{ github.workflow }}-${{ github.ref }}",
            "cancel-in-progress": "true",
        }
    assert {key: value for key, value in workflow.items() if key != "jobs"} == expected_workflow

    job = workflow["jobs"][job_id]
    expected_job = {
        "name": "Gate inventory matches workflows"
        if standalone
        else "Workflow and release self-tests",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": "5" if standalone else "45",
    }
    if not standalone:
        expected_job.update(needs="changes", **{"if": RISK_CONDITION})
    assert {key: value for key, value in job.items() if key != "steps"} == expected_job

    expected_steps = [{"uses": "actions/checkout"}]
    if not standalone:
        expected_steps[0]["with"] = {"ref": RISK_CHECKOUT, "fetch-depth": "0"}
        expected_steps.extend(
            [
                {
                    "uses": "actions/setup-python",
                    "with": {"python-version": "3.12", "cache": "pip"},
                },
                {"uses": "actions/setup-go", "with": {"go-version": "1.25.x", "cache": "false"}},
                {"name": "Install development shape", "run": 'python -m pip install -e ".[dev]"'},
                {
                    "name": "Validate workflow syntax and action pins",
                    "shell": "bash",
                    "env": PRIVATE_LIST,
                    "run": SYNTAX_AND_PINS,
                },
            ]
        )
    verify = {"name": step_name, "env": PRIVATE_LIST, "run": "<tested by execution>"}
    if not standalone:
        verify["shell"] = "bash"
    expected_steps.append(verify)
    if not standalone:
        expected_steps.append({"name": "Run workflow and release guard tests", "run": GUARD_TESTS})
        expected_steps.append(
            {
                "name": "Run release checks on the workflow change",
                "env": PRIVATE_LIST,
                "run": RELEASE_CHECKS,
            }
        )

    actual_steps = []
    for step in job["steps"]:
        step = step.copy()
        if "uses" in step:
            action, _, pin = step["uses"].partition("@")
            assert re.fullmatch(FULL_PIN, pin), step
            step["uses"] = action
        if step.get("name") == step_name:
            assert step["run"].startswith("set -euo pipefail\n")
            step["run"] = "<tested by execution>"
        if step.get("name") == "Validate workflow syntax and action pins":
            step["run"] = re.sub(
                rf"(?<=github\.com/rhysd/actionlint/cmd/actionlint@){FULL_PIN}(?=\s)",
                "<commit>",
                step["run"],
            )
        actual_steps.append(step)
    assert actual_steps == expected_steps


@pytest.mark.parametrize("filename", INVENTORY_STEPS)
def test_inventory_job_topology(filename: str) -> None:
    assert_inventory_job(filename, inventory_workflow(filename))


def assert_inventory_failure_propagates(workflow: dict) -> None:
    required = workflow["jobs"]["ci_required"]
    assert set(required) == {"name", "needs", "if", "runs-on", "timeout-minutes", "steps"}
    assert required["name"] == "Risk-selected CI required"
    assert required["runs-on"] == "ubuntu-latest"
    assert required["if"] == "${{ always() }}"
    assert set(required["needs"]) == {
        "changes",
        "trust_baseline",
        "frozen_root_dependencies",
        "frozen_optional_integrations",
        "pr_python",
        "push_python",
        *JOB_NAMES,
    }
    checkout, root_result, optional_result, final = required["steps"]
    assert set(checkout) == {"name", "uses", "with"}
    assert re.fullmatch(rf"actions/checkout@{FULL_PIN}", checkout["uses"])
    assert checkout["with"] == {"ref": "${{ needs.changes.outputs.head || github.sha }}"}
    assert root_result == {
        "name": "Verify frozen root dependencies result",
        "env": {
            "LOCK_CHANGED": "${{ needs.changes.outputs.uv_lock_changed }}",
            "RESULT": "${{ needs.frozen_root_dependencies.result }}",
        },
        "run": """\
case "$LOCK_CHANGED:$RESULT" in
  true:success|false:skipped) ;;
  *)
    echo "::error::Frozen root dependencies result '$RESULT' for uv.lock changed '$LOCK_CHANGED'"
    exit 1
    ;;
esac
""",
    }
    assert optional_result == {
        "name": "Verify frozen optional integrations result",
        "if": "${{ always() }}",
        "env": {
            "LOCK_CHANGED": "${{ needs.changes.outputs.uv_lock_changed }}",
            "RESULT": "${{ needs.frozen_optional_integrations.result }}",
        },
        "run": """\
case "$LOCK_CHANGED:$RESULT" in
  true:success|false:skipped) ;;
  *)
    echo "::error::Frozen optional integrations result '$RESULT' for uv.lock changed '$LOCK_CHANGED'"
    exit 1
    ;;
esac
""",
    }
    assert set(final) == {"name", "if", "env", "run"}
    assert final["if"] == "${{ always() }}"
    assert final["run"] == "python3 scripts/ci/verify_selected_jobs.py"
    expected_env = {
        "CLASSIFIER_OK": "${{ needs.changes.outputs.classifier_ok }}",
        "FULL_CONSERVATIVE": "${{ needs.changes.outputs.full_conservative }}",
        "UNKNOWN": "${{ needs.changes.outputs.unknown }}",
        "CHANGES_RESULT": "${{ needs.changes.result }}",
        "TRUST_BASELINE_RESULT": "${{ needs.trust_baseline.result }}",
    }
    for job in JOB_NAMES:
        expected_env[f"SELECTED_{job.upper()}"] = f"${{{{ needs.changes.outputs.run_{job} }}}}"
        expected_env[f"RESULT_{job.upper()}"] = f"${{{{ needs.{job}.result }}}}"
    expected_env["RESULT_FULL_PYTHON"] = (
        "${{ github.event_name == 'pull_request' && needs.pr_python.result || "
        "github.event_name == 'push' && needs.push_python.result || needs.full_python.result }}"
    )
    assert final["env"] == expected_env


def test_risk_selected_propagates_inventory_failure() -> None:
    assert_inventory_failure_propagates(inventory_workflow(RISK_SELECTED))


@pytest.mark.parametrize("target", ["job", "step", "result"])
def test_risk_selected_rejects_masked_inventory_result(target: str) -> None:
    workflow = inventory_workflow(RISK_SELECTED)
    required = workflow["jobs"]["ci_required"]
    final = required["steps"][-1]
    if target == "job":
        required["continue-on-error"] = "true"
    elif target == "step":
        final["run"] += " || true"
    else:
        final["env"]["RESULT_WORKFLOW_RELEASE"] = "success"
    with pytest.raises(AssertionError):
        assert_inventory_failure_propagates(workflow)


@pytest.mark.parametrize("filename", INVENTORY_STEPS)
@pytest.mark.parametrize(
    ("target", "key", "value"),
    [
        ("workflow", "on", {"workflow_dispatch": {}}),
        ("workflow", "env", {"PATH": "/tmp/bin"}),
        ("workflow", "defaults", {"run": {"working-directory": "other"}}),
        ("job", "continue-on-error", "true"),
        ("job", "env", {"BASH_ENV": "/tmp/config"}),
        ("job", "defaults", {"run": {"shell": "sh"}}),
        ("job", "container", {"image": "other"}),
        ("job", "if", "${{ false }}"),
        ("checkout", "uses", "actions/checkout@v7"),
        ("checkout", "with", {"ref": "main", "path": "other", "sparse-checkout": ".github"}),
        ("inventory", "if", "${{ false }}"),
        ("inventory", "continue-on-error", "true"),
        ("inventory", "env", {"PATH": "/tmp/bin"}),
        ("inventory", "shell", "bash {0} || true"),
        ("inventory", "working-directory", "other"),
        ("prefix", "run", 'echo "PATH=/tmp/bin" >> "$GITHUB_ENV"'),
        ("prefix", "run", 'echo "/tmp/bin" >> "$GITHUB_PATH"'),
        ("prefix", "run", "rm -rf .github/gate-inventory"),
        ("prefix", "uses", "actions/checkout@" + "a" * 40),
    ],
)
def test_inventory_job_topology_rejects_changes(
    filename: str, target: str, key: str, value: str | dict
) -> None:
    workflow = inventory_workflow(filename)
    job_id, step_name = INVENTORY_STEPS[filename]
    job = workflow["jobs"][job_id]
    step = next(step for step in job["steps"] if step.get("name") == step_name)
    if target == "prefix":
        job["steps"].insert(1, {key: value})
    else:
        {"workflow": workflow, "job": job, "checkout": job["steps"][0], "inventory": step}[target][
            key
        ] = value
    with pytest.raises(AssertionError):
        assert_inventory_job(filename, workflow)


@pytest.mark.parametrize(
    "skip_option",
    [
        "|| true",
        "; exit 0",
        "-k other",
        "-m other",
        "--deselect path",
        "--ignore tests/ci",
        "--no-cov",
    ],
)
def test_risk_selected_topology_rejects_guard_test_overrides(skip_option: str) -> None:
    workflow = inventory_workflow(RISK_SELECTED)
    guard_step = workflow["jobs"]["workflow_release"]["steps"][-2]
    guard_step["run"] = guard_step["run"].replace("--continue-on-collection-errors", skip_option)
    with pytest.raises(AssertionError):
        assert_inventory_job(RISK_SELECTED, workflow)
