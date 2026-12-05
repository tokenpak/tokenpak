"""Check workflow inventory coverage and checksums before pushing."""

import shutil
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

GITHUB = Path(__file__).resolve().parents[2] / ".github"
INVENTORY = GITHUB / "gate-inventory"
WORKFLOWS = GITHUB / "workflows"


def test_workflows_have_matching_inventory_entries() -> None:
    assert_workflow_entries(WORKFLOWS, INVENTORY)


def assert_workflow_entries(workflows: Path, inventory: Path) -> None:
    for workflow in sorted((*workflows.glob("*.yml"), *workflows.glob("*.yaml"))):
        entry = inventory / f"{workflow.name}.sha256"
        assert entry.is_file() and not entry.is_symlink(), f"Missing inventory entry {entry}"
        digest = sha256(workflow.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        expected = f"{digest}  .github/workflows/{workflow.name}\n".encode()
        assert entry.read_bytes().replace(b"\r\n", b"\n") == expected, (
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

    # Windows checkouts may use CRLF in both files.
    workflow.write_bytes(workflow.read_bytes().replace(b"\n", b"\r\n"))
    entry.write_bytes(entry.read_bytes().replace(b"\n", b"\r\n"))
    assert_workflow_entries(workflow.parent, entry.parent)

    workflow.write_bytes(b"name: Changed\n")
    with pytest.raises(AssertionError, match="Hash mismatch"):
        assert_workflow_entries(workflow.parent, entry.parent)

    workflow.unlink()
    with pytest.raises(AssertionError, match="has no workflow"):
        assert_inventory_entries(workflow.parent, entry.parent)

    workflow.touch()
    entry.unlink()
    with pytest.raises(AssertionError, match="Missing inventory entry"):
        assert_workflow_entries(workflow.parent, entry.parent)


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


@pytest.mark.skipif(shutil.which("bash") is None, reason="Workflow steps require Bash")
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing",
        "missing-inventory",
        "changed-workflow",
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
    rejected = entry
    if case == "missing-inventory":
        shutil.rmtree(entry.parent)
        if standalone:
            rejected = entry.parent
    elif case == "missing":
        entry.unlink()
    elif case == "changed-workflow":
        workflow.write_bytes(b"name: Changed\n")
    elif case == "orphan":
        workflow.unlink()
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
            }[case]
        )
    result = subprocess.run(
        ["bash", "-e", "-s"],
        input=command.encode(),
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    if case == "valid" or (not standalone and case in {"unexpected", "hidden", "directory"}):
        assert result.returncode == 0, result
    else:
        assert result.returncode == 1, result
        assert rejected.relative_to(tmp_path).as_posix().encode() in result.stdout
        if case == "missing-inventory" and standalone:
            assert b"Inventory directory" in result.stdout
        elif case in {"missing", "missing-inventory"}:
            assert b"Missing inventory entry" in result.stdout
        elif case == "orphan":
            assert b"has no workflow" in result.stdout
        elif case in {"unexpected", "hidden", "directory"}:
            assert b"Unexpected inventory file" in result.stdout
        else:
            assert b"Hash mismatch or invalid entry" in result.stdout
