# SPDX-License-Identifier: Apache-2.0
"""The files that are published are the files that the build job checked.

The build job scans the final files, writes their digests and uploads the files.
Each job that uses them compares them with these digests first.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash
from tests.ci._steps import refusing_step

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
REHEARSAL = (WORKFLOWS / "release-rehearsal.yml").read_text(encoding="utf-8")
BASH = workflow_bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")

TERMS = {"PRIVATE_TERMS": "${{ secrets.PRIVATE_TERMS }}"}
SCAN = {
    "name": "Scan the release files",
    "env": TERMS,
    "run": "set -euo pipefail\n"
    "python -S scripts/release_gate/check_release_files.py dist/\n"
    "python -S scripts/release_gate/check_release_leaks.py --dist dist/ --require-private-list\n"
    "python -S scripts/release_gate/public_safety_scan.py --dist dist/ --profile release\n",
}
TAG_PUSH = "${{ github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') }}"
SUMS = "Generate checksums (outside dist/)"
WRITE_OUTPUT = '{ echo "text<<SUMS_END"; cat SHA256SUMS; echo "SUMS_END"; } >> "$GITHUB_OUTPUT"\n'
OUTPUTS = {"sha256sums": "${{ steps.sums.outputs.text }}"}


def _compare(job: str, extra: str = "") -> dict:
    return {
        "name": "Compare the files with the digests of the build",
        "env": {"SUMS": f"${{{{ needs.{job}.outputs.sha256sums }}}}"},
        "run": "set -euo pipefail\n"
        'found="$(cd dist && sha256sum -- *.whl *.tar.gz)"\n'
        f'if [ -z "$SUMS" ] || [ "$found" != "$SUMS" ]{extra}; then\n'
        '  echo "::error::These are not the files that the build job checked, '
        'or it gave no digests."\n'
        "  exit 1\n"
        "fi\n",
    }


COMPARE = _compare("build")
COMPARE_WITH_FILE = _compare("build", ' || [ "$(cat SHA256SUMS)" != "$SUMS" ]')
SCAN_NAME, COMPARE_NAME = SCAN["name"], COMPARE["name"]


def _load(source: str) -> dict:
    return yaml.load(source, Loader=yaml.BaseLoader)


def _named(job: dict, name: str) -> dict:
    (step,) = [step for step in job["steps"] if step.get("name") == name]
    return step


INSTALL = _named(
    _load((WORKFLOWS / "secret-scan.yml").read_text(encoding="utf-8"))["jobs"]["gitleaks"],
    "Install gitleaks",
)


def _action(step: dict, action: str, /, **values: str) -> None:
    assert re.fullmatch(rf"{action}@[0-9a-f]{{40}}", step["uses"])
    assert {key: value for key, value in step.items() if key not in ("uses", "name")} == (
        {"with": values} if values else {}
    )


def _without_terms(step: dict) -> dict:
    """A check may get the list of private words, and no other variable."""
    return {key: value for key, value in step.items() if (key, value) != ("env", TERMS)}


def _plain(steps: list, names: list[str]) -> None:
    """Steps before the check: known names, and no way to change a program or to go on."""
    assert [step["name"] for step in steps] == names
    for step in steps:
        assert set(_without_terms(step)) == {"name", "run"}, step["name"]
        for word in ("GITHUB_PATH", "GITHUB_OUTPUT", "gitleaks", "|| true", "set +e"):
            assert word not in step["run"], step["name"]
        epoch = 'echo "SOURCE_DATE_EPOCH=$(git log -1 --format=%ct HEAD)" >> "$GITHUB_ENV"'
        assert ("GITHUB_ENV" in step["run"]) == (step["run"] == epoch), step["name"]


def check_release(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    jobs = workflow["jobs"]

    build = jobs["build"]
    assert set(build) == {"name", "runs-on", "needs", "if", "outputs", "steps"}
    assert build["runs-on"] == "ubuntu-latest" and build["if"] == TAG_PUSH
    assert build["needs"] == ["test", "chaos-tests", "release-gate-snapshots", "leak-scan"]
    assert build["outputs"] == OUTPUTS
    steps = build["steps"]
    _action(steps[0], "actions/checkout")
    assert steps[1] == refusing_step("dist SHA256SUMS")
    _plain(steps[2:3], ["Validate tag source on origin/main"])
    _action(steps[3], "actions/setup-python", **{"python-version": "3.12"})
    _plain(
        steps[4:13],
        [
            "Install build tools",
            "Compute reproducible build timestamp",
            "Build wheel and sdist",
            "Normalize sdist for byte-reproducibility",
            "Normalize wheel for byte-reproducibility",
            "Verify package",
            "Assert dist/ purity (only .whl + .tar.gz)",
            "Assert sdist / wheel content purity (Std 30 §13.1 R9)",
            "Verify byte-reproducibility across a different umask",
        ],
    )
    install, scan, sums, files, checksums = steps[13:]
    assert install == INSTALL
    assert scan == SCAN
    assert sums == {
        "name": SUMS,
        "id": "sums",
        "run": "# SHA256SUMS lives at repo root, NEVER inside dist/.\n"
        "# See dist-purity contract on the build job.\n"
        "( cd dist && sha256sum -- *.whl *.tar.gz ) > SHA256SUMS\n"
        "cat SHA256SUMS\n" + WRITE_OUTPUT,
    }
    _action(files, "actions/upload-artifact", name="dist", path="dist/")
    _action(checksums, "actions/upload-artifact", name="checksums", path="SHA256SUMS")

    gate = jobs["docs-gate"]
    assert set(gate) == {"name", "runs-on", "needs", "if", "permissions", "steps"}
    assert gate["needs"] == "build" and gate["runs-on"] == "ubuntu-latest"
    assert gate["if"] == jobs["publish"]["if"]
    checkout, refuse, python, files, checksums, compare, guides, _ = gate["steps"]
    assert refuse == refusing_step("artifact-docs-manifest.json")
    _action(checkout, "actions/checkout")
    _action(python, "actions/setup-python", **{"python-version": "3.12"})
    _action(files, "actions/download-artifact", name="dist", path="dist/")
    _action(checksums, "actions/download-artifact", name="checksums", path=".")
    assert compare == COMPARE_WITH_FILE
    assert "check_dist_docs.sh" in guides["run"]

    publish = jobs["publish"]
    keys = {"name", "runs-on", "needs", "if", "environment", "permissions", "steps"}
    assert set(publish) == keys and publish["runs-on"] == "ubuntu-latest"
    assert publish["needs"] == ["build", "docs-gate"]
    assert publish["if"].startswith(TAG_PUSH.removesuffix(" }}"))
    assert not re.search(r"\|\||always|cancelled|failure", publish["if"])
    files, guard, compare, upload = publish["steps"]
    _action(files, "actions/download-artifact", name="dist", path="dist/")
    _plain([guard], ["Pre-publish dist/ purity guard"])
    assert compare == COMPARE
    _action(upload, "pypa/gh-action-pypi-publish")

    release = jobs["release"]
    assert set(release) == {"name", "runs-on", "permissions", "needs", "if", "steps"}
    assert release["needs"] == ["build", "publish"] and release["runs-on"] == "ubuntu-latest"
    assert "needs.build.result == 'success'" in release["if"]
    checkout, files, checksums, compare, version, notes, create = release["steps"]
    _action(checkout, "actions/checkout")
    _action(files, "actions/download-artifact", name="dist", path="dist/")
    _action(checksums, "actions/download-artifact", name="checksums", path=".")
    assert compare == COMPARE_WITH_FILE
    for step, name in ((version, "version"), (notes, "notes")):
        assert set(step) == {"name", "id", "run"} and step["id"] == name
        assert "dist" not in step["run"] and "> SHA256SUMS" not in step["run"]
    assert set(create) == {"name", "uses", "with", "env"}
    assert re.fullmatch(r"softprops/action-gh-release@[0-9a-f]{40}", create["uses"])


def check_rehearsal(workflow: dict) -> None:
    assert set(workflow) == {"name", "on", "concurrency", "permissions", "jobs"}
    build = workflow["jobs"]["build-artifacts"]
    assert set(build) == {"name", "needs", "runs-on", "outputs", "steps"}
    assert build["outputs"] == OUTPUTS
    assert build["steps"][1] == refusing_step("dist artifact-docs-manifest.json")
    first = build["steps"].index(_named(build, "Install gitleaks"))
    assert build["steps"][first : first + 3] == [
        INSTALL,
        SCAN,
        {
            "name": SUMS,
            "id": "sums",
            "run": "( cd dist && sha256sum -- *.whl *.tar.gz ) > SHA256SUMS\n" + WRITE_OUTPUT,
        },
    ]
    guides = "Check the archives against their guides and the last public wheel"
    assert build["steps"][first + 3].get("name") == guides
    blocked = workflow["jobs"]["publish-blocked"]
    assert set(blocked) == {"name", "needs", "runs-on", "steps"}
    files, compare, _ = blocked["steps"]
    name = "rehearsal-dist-${{ needs.preflight.outputs.rehearsal_tag }}"
    _action(files, "actions/download-artifact", name=name, path="dist/")
    assert compare == _compare("build-artifacts")


def test_the_workflows_check_and_compare_the_files() -> None:
    check_release(_load(RELEASE))
    check_rehearsal(_load(REHEARSAL))


def _set(**values):
    return lambda steps, index: steps[index].update(values)


def _append(text: str):
    return lambda steps, index: steps[index].update(run=steps[index]["run"] + text)


def _replace(old: str, new: str):
    def change(steps: list, index: int) -> None:
        assert old in steps[index]["run"]
        steps[index]["run"] = steps[index]["run"].replace(old, new)

    return change


def _insert(offset: int, step: dict):
    return lambda steps, index: steps.insert(index + offset, step)


# Ways round one step, whatever it does.
STEP_WAYS = {
    "left out": lambda steps, index: steps.pop(index),
    "never runs": _set(**{"if": "false"}),
    "may fail": _set(**{"continue-on-error": "true"}),
    "hidden exit code": _append("true\n"),
    "ends early": lambda steps, index: steps[index].update(run="exit 0\n" + steps[index]["run"]),
    "other shell": _set(shell="bash {0}"),
    "other folder": _set(**{"working-directory": "docs"}),
    "other environment": _set(env={"PATH": "/tmp", "SUMS": "x"}),
    "one more variable": lambda steps, index: steps[index].update(
        env={**steps[index].get("env", {}), "PYTHONPATH": "/tmp"}
    ),
    "after the use": lambda steps, index: steps.append(steps.pop(index)),
    "a command before": _insert(0, {"name": "x", "run": "true"}),
    "an action before": _insert(0, {"uses": f"a/b@{'0' * 40}"}),
    "a command after": _insert(1, {"name": "x", "run": "cp other.whl dist/"}),
}
JOB_WAYS = {
    "continue-on-error": "true",
    "container": "example",
    "defaults": {"run": {"shell": "bash {0}"}},
    "env": {"BASH_ENV": "x"},
    "runs-on": "self-hosted",
    "strategy": {},
    "if": "always()",
    "needs": [],
}
CHECKED = [("build", "Install gitleaks"), ("build", SCAN_NAME), ("build", SUMS)]
CHECKED += [(job, COMPARE_NAME) for job in ("docs-gate", "publish", "release")]
OTHER_WAYS = [
    ("build", SCAN_NAME, _replace("python -S scripts/release_gate/check_release_leaks.py", ": ")),
    ("build", SCAN_NAME, lambda steps, index: steps[index].pop("env")),
    ("build", SCAN_NAME, _set(env={"PRIVATE_TERMS": ""})),
    ("build", SCAN_NAME, _replace(" --require-private-list", "")),
    ("build", SCAN_NAME, _replace("--profile release", "--profile release --recommended")),
    ("build", "Verify package", _append('\necho /tmp >> "$GITHUB_PATH"')),
    ("build", "Verify package", _append('\necho "PYTHONPATH=/tmp" >> "$GITHUB_ENV"')),
    ("build", "Verify package", _append(" || true")),
    ("build", "Upload dist artifact (wheels + sdist only)", _set(**{"with": {"name": "dist"}})),
    ("publish", "Download dist artifact only", _set(**{"with": {"name": "x", "path": "dist/"}})),
    ("release", "Extract version from tag", _append("\nsha256sum x > SHA256SUMS")),
    ("docs-gate", COMPARE_NAME, _replace('[ -z "$SUMS" ] || ', "")),
    ("publish", COMPARE_NAME, _replace('[ -z "$SUMS" ] || ', "")),
    ("release", COMPARE_NAME, _replace(' || [ "$(cat SHA256SUMS)" != "$SUMS" ]', "")),
]


def _changed(source: str, job: str, name: str, change) -> dict:
    workflow = _load(source)
    steps = workflow["jobs"][job]["steps"]
    change(steps, steps.index(_named(workflow["jobs"][job], name)))
    assert workflow != _load(source)
    return workflow


@pytest.mark.parametrize("way", STEP_WAYS)
@pytest.mark.parametrize("job, name", CHECKED)
def test_a_way_round_a_step_is_found(job, name, way) -> None:
    workflow = _changed(RELEASE, job, name, STEP_WAYS[way])
    with pytest.raises((AssertionError, ValueError, KeyError)):
        check_release(workflow)


@pytest.mark.parametrize("number", range(len(OTHER_WAYS)))
def test_a_weaker_step_is_found(number) -> None:
    workflow = _changed(RELEASE, *OTHER_WAYS[number])
    with pytest.raises(AssertionError):
        check_release(workflow)


@pytest.mark.parametrize("key", JOB_WAYS)
@pytest.mark.parametrize("job", ["build", "docs-gate", "publish", "release"])
def test_a_way_round_a_job_is_found(job, key) -> None:
    workflow = _load(RELEASE)
    workflow["jobs"][job][key] = JOB_WAYS[key]
    with pytest.raises(AssertionError):
        check_release(workflow)


@pytest.mark.parametrize("outputs", [None, {"sha256sums": "x"}, {}])
def test_a_build_without_digests_is_found(outputs) -> None:
    workflow = _load(RELEASE)
    workflow["jobs"]["build"]["outputs"] = outputs
    with pytest.raises(AssertionError):
        check_release(workflow)


@pytest.mark.parametrize("key", ["env", "defaults"])
def test_a_setting_of_the_whole_workflow_is_found(key) -> None:
    with pytest.raises(AssertionError):
        check_release({**_load(RELEASE), key: {}})


@pytest.mark.parametrize("way", STEP_WAYS)
@pytest.mark.parametrize("name", [SCAN_NAME, SUMS, COMPARE_NAME])
def test_the_rehearsal_runs_the_same_checks(name, way) -> None:
    job = "publish-blocked" if name == COMPARE_NAME else "build-artifacts"
    workflow = _changed(REHEARSAL, job, name, STEP_WAYS[way])
    with pytest.raises((AssertionError, ValueError, KeyError)):
        check_rehearsal(workflow)


def _bash(folder: Path, step: dict, **env: str) -> subprocess.CompletedProcess:
    # As the runner starts a step without `shell`.
    return subprocess.run(
        [BASH, "-e", "-c", step["run"]],
        cwd=folder,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
    )


def _digests(folder: Path, source: str = RELEASE, job: str = "build") -> str | None:
    """Run the real step of the build job and read its output as GitHub does."""
    output = folder / "output"
    output.touch()
    step = _named(_load(source)["jobs"][job], SUMS)
    if _bash(folder, step, GITHUB_OUTPUT=output.as_posix()).returncode:
        return None
    first, *lines, last = output.read_text(encoding="utf-8").splitlines()
    assert first == "text<<SUMS_END" and last == "SUMS_END" and len(lines) == 2
    return "\n".join(lines)


def _files(folder: Path) -> Path:
    dist = folder / "dist"
    dist.mkdir()
    (dist / "tokenpak-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
    (dist / "tokenpak-1.0.0.tar.gz").write_bytes(b"source")
    return dist


CHANGES = {
    "nothing": lambda dist: None,
    "wheel": lambda dist: next(dist.glob("*.whl")).write_bytes(b"other"),
    "source": lambda dist: next(dist.glob("*.tar.gz")).write_bytes(b"other"),
    "one more wheel": lambda dist: (dist / "tokenpak-2.0.0-py3-none-any.whl").write_bytes(b"x"),
    "no wheel": lambda dist: next(dist.glob("*.whl")).unlink(),
    "no source": lambda dist: next(dist.glob("*.tar.gz")).unlink(),
}
USERS = {name: _load(RELEASE)["jobs"][name] for name in ("docs-gate", "publish", "release")}
USERS["publish-blocked"] = _load(REHEARSAL)["jobs"]["publish-blocked"]


@needs_bash
@pytest.mark.parametrize("job", USERS)
@pytest.mark.parametrize("change", CHANGES)
def test_changed_files_stop_the_job(tmp_path, job, change) -> None:
    dist = _files(tmp_path)
    digests = _digests(tmp_path)
    CHANGES[change](dist)
    result = _bash(tmp_path, _named(USERS[job], COMPARE_NAME), SUMS=digests)
    assert (result.returncode == 0) == (change == "nothing"), result.stdout + result.stderr


@needs_bash
@pytest.mark.parametrize("job", USERS)
@pytest.mark.parametrize("digests", ["", " ", "x", "one line"])
def test_missing_digests_stop_the_job(tmp_path, job, digests) -> None:
    _files(tmp_path)
    right = _digests(tmp_path)
    sums = right.splitlines()[0] if digests == "one line" else digests
    assert _bash(tmp_path, _named(USERS[job], COMPARE_NAME), SUMS=sums).returncode == 1


@needs_bash
@pytest.mark.parametrize("job", USERS)
def test_no_digest_and_no_file_stop_the_job(tmp_path, job) -> None:
    (tmp_path / "dist").mkdir()
    (tmp_path / "SHA256SUMS").touch()
    assert _bash(tmp_path, _named(USERS[job], COMPARE_NAME), SUMS="").returncode != 0


@needs_bash
@pytest.mark.parametrize("job", ["docs-gate", "release"])
@pytest.mark.parametrize("text", [None, "", "other\n"])
def test_a_changed_list_of_digests_stops_the_job(tmp_path, job, text) -> None:
    _files(tmp_path)
    digests = _digests(tmp_path)
    if text is None:
        (tmp_path / "SHA256SUMS").unlink()
    else:
        (tmp_path / "SHA256SUMS").write_text(text, encoding="utf-8")
    assert _bash(tmp_path, _named(USERS[job], COMPARE_NAME), SUMS=digests).returncode == 1


@needs_bash
@pytest.mark.parametrize("source, job", [(RELEASE, "build"), (REHEARSAL, "build-artifacts")])
def test_no_digest_without_both_files(tmp_path, source, job) -> None:
    next(_files(tmp_path).glob("*.tar.gz")).unlink()
    assert _digests(tmp_path, source, job) is None
