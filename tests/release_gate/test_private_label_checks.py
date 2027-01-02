"""Run the public-text checks of the workflows and the hook on a small repository.

The checks must find what the private term list names, must keep their generic
patterns when the list is missing, and must then not look complete. All terms
here are invented.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import zipfile
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import runner_env, workflow_bash
from tests.ci._steps import NO_OUTPUTS, refusing_step

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
HOOK = REPO_ROOT / ".github" / "hooks" / "pre-commit"
TERMS = "name: Zorblax\nname: Zorb\u00e9a\nagent: Zorbot\nhost: zorbnode\nticket: ZRB\n"
HOME = "/home" + "/"
# One line with a private name and something that each general check finds.
MIXED = " ".join(
    (
        "zorbnode",
        ".".join(("192", "168", "44", "5")),
        f"{HOME}zorbnode/x",
        "https://tokenpak.ai/" + "schema/x",
        "sub" + "space",
        "license: GPL-3.0",
    )
)
# A name of each kind that a file name can hold.
PRIVATE_NAME = "zorbot-zorbnode"
SUMMARY = "Display selection summary"
SCAN_REPORT = "Mask private terms in the secret scan report"
# A step that masks a JSON file for an upload. The file has the last name with an escape.
UPLOADS = {SUMMARY: "ci-selection.json", SCAN_REPORT: "gitleaks-report.sarif"}
IN_JSON = {"paths": {f"docs/{PRIVATE_NAME}.md": 1, "docs/Zorb\u00e9a.md": 2}}
BASH = workflow_bash()
SECRET = "${{ secrets.PRIVATE_TERMS }}"
# The values of the event that a step can use. A test gives the two commits.
EVENT = {
    "github.event_name": "pull_request",
    "github.event.pull_request.base.ref": "main",
    "github.event.pull_request.base.sha": "",
    "github.event.pull_request.head.sha": "",
    "github.event.before": "",
    "github.event.after": "",
    "needs.changes.outputs.base": "",
    "needs.changes.outputs.head": "",
}

pytestmark = pytest.mark.skipif(BASH is None, reason="needs Bash")


# The steps of a job that installs packages.
WITH_PACKAGES = set()


def _all_steps() -> dict[tuple[str, str], dict]:
    """Each run step of all workflows by its file and name."""
    steps = {}
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
        for job in jobs:
            own = {
                (path.name, step.get("name", step["run"])): step
                for step in jobs[job].get("steps", ())
                if "run" in step
            }
            if re.search(r"\b(pip install|npm ci)\b", str(own.values())):
                WITH_PACKAGES.update(own)
            # The same name in two jobs of a file is the same check.
            steps = own | steps
    return steps


STEPS = _all_steps()


def _step(workflow: str, job: str, name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    return next(s for s in data["jobs"][job]["steps"] if s.get("name") == name)


HOSTS = _step("repo-hygiene.yml", "hygiene", "Check for internal hostnames")
ADDRESSES = _step("repo-hygiene.yml", "hygiene", "Check for hardcoded internal IPs")
APEX = _step("repo-hygiene.yml", "hygiene", "Check for apex-host schema $id URLs")
FILE_NAMES = _step("repo-hygiene.yml", "hygiene", "Check for internal filenames")
LANGUAGE = _step(
    "identity-language-check.yml",
    "identity-language",
    "Scan for forbidden identity / language",
)
BRANCH = _step(
    "identity-language-check.yml",
    "branch-name-identity",
    "Scan PR head / base branch names for forbidden identifiers",
)
# The commit hook gets the list from the same variable or from the local file.
HOOK_STEP = {
    "run": HOOK.read_text(encoding="utf-8"),
    "env": {"PRIVATE_TERMS": SECRET},
    "shell": "bash",
}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    scripts = root / "scripts" / "release_gate"
    scripts.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "release_gate" / "private_terms.py", scripts)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".git" / "info" / "exclude").write_text("changed-files.txt\n", encoding="utf-8")
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    return root


def _run(
    repo: Path, step: dict, text: str, terms: str = TERMS, name: str = "notes.md", **runner: str
):
    (repo / name).write_text(text + "\n", encoding="utf-8", newline="\n")
    (repo / "changed-files.txt").write_text(f"{name}\0", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    return _run_step(repo, step, terms, **runner)


def _run_step(
    repo: Path,
    step: dict,
    terms: str = TERMS,
    folder: str = ".",
    options: str | None = None,
    **runner: str,
):
    """Run a step as GitHub does: only its own ``env`` gives it the private list."""

    def filled(text: str) -> str:
        for name, value in {"secrets.PRIVATE_TERMS": terms, **EVENT}.items():
            text = text.replace("${{ " + name + " }}", runner.get(name, value))
        assert "${{" not in text, text
        return text

    # Not with -c: the language check is longer than a Windows command line.
    script = repo.parent / "step.sh"
    script.write_text(filled(step["run"]), encoding="utf-8", newline="\n")
    if options is None:
        options = "-eo pipefail" if step.get("shell") == "bash" else "-e"
    own = {name: filled(value) for name, value in step.get("env", {}).items()}
    variables = {k: v for k, v in runner.items() if k not in EVENT} | own
    return subprocess.run(
        [str(BASH), *options.split(), script.as_posix()],
        cwd=repo / folder,
        env=runner_env(repo.parent / "bin", GITHUB_WORKSPACE=repo.as_posix(), **variables),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )


# Commands that can print the name of a file of the repository, and each of its scripts.
PRINTS_NAMES = re.compile(
    r"git (-c \S+ )?(ls-files|diff|status|grep|show|log(?! -1 --format=%ct))\b"
    r"|grep -\w*r|\bfind |unzip -l|tar -t|\bls -|\bdiff -u"
    r"|changed-files\.txt|ci-selection\.json|actionlint|mkdocs build|sha256sum"
    r"|audit-docs|trust_baseline\.py|release_check\.py|release_gate/(private_terms|\w+_scan)\.py"
    r"|patch_checks\.py|ci_ruff\.py|\bruff (check|format)|lint-imports|\bbandit -|\bmypy (?!-)"
    r"|scripts/\S+\.(py|sh)\b|-m scripts\.|make \S+-(check|diff)"
)
WITHOUT_LIST = {
    ("identity-language-check.yml", "Compute changed files"): "prints only the number",
    ("license-check.yml", "Compute changed files"): "prints only the number",
    ("risk-selected-ci.yml", "Detect uv.lock changes"): "looks only at uv.lock",
    ("risk-selected-ci.yml", "Classify changed surfaces"): "writes the names to a file",
    ("risk-selected-ci.yml", "Install gitleaks"): "a fixed download",
    ("secret-scan.yml", "Install gitleaks"): "a fixed download",
    ("release.yml", "Install gitleaks"): "a fixed download",
    ("release-rehearsal.yml", "Install gitleaks"): "a fixed download",
    ("secret-scan.yml", "Check that the scan finds each key form"): "names of key forms",
    # The mask is a file of the change, so this step before the scan cannot use it.
    ("secret-scan.yml", "Name the changes of the rules and exceptions"): "a number, fixed names",
    # The coverage reports of the same workflow name each file of the package.
    ("integration.yml", "Require coverage of every changed executable package line"): "package",
    ("integration.yml", "Require strict typing on changes and no new diagnostics"): "package",
    ("benchmarks.yml", "Verify governed health benchmark contract"): "fixed names",
    ("release.yml", "telemetry-check (Std 30 §7 R7)"): "fixed text",
    ("release-rehearsal.yml", "telemetry-check (Std 30 §7 R7)"): "fixed text",
    ("integration.yml", "Check config schema version"): "numbers only, see the test below",
    # Two lists of these scripts, and the error when Python cannot import the package.
    ("integration.yml", "Detect required config field additions (migration check)"): "fixed keys",
    ("integration.yml", "Detect CLI command renames (deprecation check)"): "fixed commands",
    ("benchmarks.yml", "Check latency thresholds"): "names of benchmarks",
    ("pricing-catalog-age.yml", "Check seed pricing catalog age"): "a date and a fixed name",
    ("benchmarks.yml", "Generate benchmark report"): "fixed text",
    ("benchmarks.yml", "Regression detection vs baseline"): "names of benchmarks",
    ("benchmarks.yml", "Format PR comment"): "names of benchmarks",
    ("ci.yml", "Run slim install smoke"): "packages",
    ("integration.yml", "Replay the fixed corpus and run the parser properties"): "fixed text",
    ("macos-smoke.yml", "Rehearse the upgrade and the downgrade"): "output of the package",
    ("python-unit.yml", "Check changed tests in a clean slim install"): "tests, as pytest below",
    (
        "risk-selected-ci.yml",
        "Refuse a change that contains an output file of this job",
    ): "fixed names",
    ("risk-selected-ci.yml", "Verify every selected job"): "fixed names of jobs",
    ("risk-selected-ci.yml", "Trust conformance"): "fixed text, see the test below",
    ("trust-conformance.yml", "Run trust-conformance gate (enforcing)"): "fixed text, as above",
    # The pull request shows its description itself.
    ("pull-request-policy.yml", "Check change scope and regression evidence"): "description",
    ("pull-request-policy.yml", "Replay the changed test on the base and proposed merge"): "tests",
    ("release.yml", "Normalize sdist for byte-reproducibility"): "the built archives",
    ("release.yml", "Normalize wheel for byte-reproducibility"): "the built archives",
    ("release.yml", "Verify byte-reproducibility across a different umask"): "the built archives",
    ("release-rehearsal.yml", "Normalize sdist for byte-reproducibility"): "the built archives",
    ("release-rehearsal.yml", "Normalize wheel for byte-reproducibility"): "the built archives",
    ("release-rehearsal.yml", "Verify byte-reproducibility across a different umask"): "archives",
    ("release.yml", "Assert dist/ purity (only .whl + .tar.gz)"): "the built archives",
    ("release.yml", "Pre-publish dist/ purity guard"): "the built archives",
    ("release.yml", "Generate checksums (outside dist/)"): "the built archives",
    ("release-rehearsal.yml", "Generate checksums (outside dist/)"): "the built archives",
    ("release.yml", "Compare the files with the digests of the build"): "fixed text",
    ("release-rehearsal.yml", "Compare the files with the digests of the build"): "fixed text",
}
# These tools name files too. Their output is the reason of a failure, so it stays as it is.
TOOLS = {
    r"\bpytest\b": "tests and their reports",
    r"\bcoverage \w|--cov\b": "files of the package",
    r"\bnpm (ci|test|run|audit)\b|\bnpx\b": "files of the SDK",
    r"\bpip install\b|\bpip_audit\b|\buv lock\b": "packages",
    r"-m build\b|\btwine check\b": "files of the package",
}
# What a workflow uploads. Only a release and the SDK have files with other names.
PUBLIC_UPLOADS = {
    "health-contract-inputs.sha256": "fixed names",
    "benchmark.json": "names of benchmarks",
    "benchmark_output.txt": "names of benchmarks",
    "artifacts/benchmark-summary.json": "names of benchmarks",
    "docs/BENCHMARKS.md": "names of benchmarks",
    "comparison/": "names of benchmarks",
    "comparison/reference.json": "names of benchmarks",
    "test-results/": "names of tests",
    "coverage-integration.xml": "files of the package",
    "coverage-chaos.xml": "files of the package",
    "coverage-combined.xml": "files of the package",
    "coverage.xml": "files of the package",
    "coverage-tier1.xml": "files of the package",
    "reports/test-results-py${{ matrix.python-version }}.xml": "names of tests",
    "reports/test-results-phase2-py${{ matrix.python-version }}.xml": "names of tests",
    "upgrade-rehearsal.json": "fixed names",
    "release-readiness/${{ github.ref_name }}/test-chaos/": "names of tests",
    "tests/chaos/output/*.json": "names of tests",
    "dist/": "the built archives",
    "dist/*": "the built archives",
    "SHA256SUMS": "the built archives",
    "artifact-docs-manifest.json": "files of the built archives",
    "trust-baseline.json": "the script masks its findings",
    "trust-conformance.json": "fixed text, see test_the_trust_report_has_fixed_text_only",
}
LISTED = {key: step for key, step in STEPS.items() if "PRIVATE_TERMS" in step.get("env", {})}


def test_each_step_that_can_print_a_file_name_has_the_list():
    assert {step["env"]["PRIVATE_TERMS"] for step in LISTED.values()} == {SECRET}
    printing = {key for key, step in STEPS.items() if PRINTS_NAMES.search(step["run"])}
    assert printing - set(LISTED) == set(WITHOUT_LIST)
    others = [step["run"] for key, step in STEPS.items() if key not in printing]
    for tool in TOOLS:
        assert any(re.search(tool, run) for run in others), tool


def test_each_uploaded_file_is_masked_or_public():
    uploads = set()
    for path in WORKFLOWS.glob("*.y*ml"):
        for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
            for step in job.get("steps", ()):
                if "upload-artifact" in step.get("uses", ""):
                    uploads |= {(path.name, file) for file in step["with"]["path"].splitlines()}
    masked = {(key[0], UPLOADS[key[1]]) for key in LISTED if key[1] in UPLOADS}
    assert {file for _, file in masked} == set(UPLOADS.values())
    public = {row for row in uploads if row[1] in PUBLIC_UPLOADS}
    assert uploads == masked | public
    assert {file for _, file in public} == set(PUBLIC_UPLOADS)


def _jobs_with_uploads():
    """Each job that uploads files, with the paths of these files."""
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            files = []
            for step in job.get("steps", ()):
                if "upload-artifact" in step.get("uses", ""):
                    files += step["with"]["path"].split()
            if files:
                yield path.name, name, job["steps"], " ".join(files)


UPLOADING = list(_jobs_with_uploads())
# Files of the repository that a job writes again. Each of them is public without the upload.
COMMITTED = {"docs/BENCHMARKS.md"}


@pytest.mark.parametrize(
    ("workflow", "steps", "files"),
    [(workflow, steps, files) for workflow, _, steps, files in UPLOADING],
    ids=[f"{workflow} {job}" for workflow, job, *_ in UPLOADING],
)
def test_an_upload_has_no_file_of_the_change(repo, workflow, steps, files):
    """A step that writes a report can be skipped. Then the upload could take a file of the change."""
    checkout, refuse = steps[:2]
    assert "actions/checkout" in checkout["uses"]
    names = re.match(r"for name in (.*); do\n", refuse["run"])[1]
    shell = {"shell": "bash"} if "windows" in workflow else {}
    assert refuse == refusing_step(names, **shell)

    def filled(text: str) -> str:
        text = text.replace("${{ matrix.python-version }}", "3.12")
        return text.replace("${{ github.ref_name }}", "v1.0.0")

    step = {**refuse, "run": filled(refuse["run"]), "shell": "bash"}
    assert _run_step(repo, step).returncode == 0
    for file in filled(files).split():
        if file in COMMITTED:
            continue
        file = file.replace("*", "x")
        place = repo / file if Path(file).suffix else repo / file / "x"
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_text("zorbnode", encoding="utf-8")
        ran = _run_step(repo, step)
        assert ran.returncode == 1, file
        (line,) = ran.stdout.splitlines()
        (name,) = re.findall(r"^::error::The change contains (.*)\. Remove it, because", line)
        assert name in filled(names).split() and Path(name) in (Path(file), *Path(file).parents)
        assert place.read_text(encoding="utf-8") == "zorbnode"
        clean = ["git", "-C", str(repo), "clean", "-fdxq", "-e", "/scripts"]
        subprocess.run(clean, check=True, capture_output=True)


def test_no_step_runs_with_a_refused_file():
    """After the refusal, a step that runs in spite of a failure could take the file as a result."""
    status_only = set()
    for workflow, job, steps, _ in UPLOADING:
        ran = {step["id"] for step in steps[1:] if "id" in step}
        for step in steps[2:]:
            condition = step.get("if", "")
            if not re.search(r"always\(\)|cancelled\(\)|failure\(\)", condition):
                continue
            needs = re.findall(r"steps\.([\w-]+)\.outcome == '(?:success|failure)'", condition)
            if "||" in condition or not ran & set(needs):
                status_only.add((workflow, job, step["name"]))
                assert not re.search(r"\.(json|txt|xml|sarif)|python|\bcat\b|<", step["run"])
    # These two read only the status that an earlier step has set.
    assert status_only == {
        ("benchmarks.yml", "benchmark", "Fail on a failed benchmark run"),
        ("risk-selected-ci.yml", "trust_baseline", "Fail on enforcing trust conformance errors"),
    }


@pytest.mark.skipif(os.name == "nt", reason="needs a right on Windows")
def test_a_link_without_a_target_is_an_output_too(repo):
    (repo / "dist").symlink_to("missing")
    assert _run_step(repo, refusing_step("dist")).returncode == 1


def test_the_repository_has_no_output_file():
    tracked = subprocess.check_output(["git", "-C", str(REPO_ROOT), "ls-files", "-z"], text=True)
    tracked = {
        part for name in tracked.split("\0") for part in (name, *map(str, Path(name).parents))
    }
    for workflow, _, steps, files in UPLOADING:
        names = re.match(r"for name in (.*); do\n", steps[1]["run"])[1]
        assert not tracked & set(names.split()), workflow
        assert {file for file in files.split() if file in tracked} <= set(COMMITTED), workflow


def test_the_schema_check_prints_no_text_of_the_change(repo):
    shutil.copy(REPO_ROOT / "scripts" / "check_schema_version.py", repo / "scripts")
    (repo / "tokenpak").mkdir()
    schema = repo / "tokenpak" / "state_schema.json"
    for line, shown in (
        ('__version__ = "1.42.0"  # on zorbnode', "Current version: 1.42.0"),
        ("__version__ = '2.0.0rc1'", "Current version: 2.0.0rc1"),
        ('__version__ = "1.0+zorbnode"', "Current version: not a plain version number"),
    ):
        (repo / "tokenpak" / "__init__.py").write_text(f"# __version__\n{line}\n", "utf-8")
        for fields, status in ([], 0), (["zorbnode"], 1):
            schema.write_text(json.dumps({"required": fields}), encoding="utf-8")
            ran = _python(repo, "scripts/check_schema_version.py")
            assert ran.returncode == status, ran.stdout + ran.stderr
            assert "zorbnode" not in ran.stdout + ran.stderr
            expected = "entry 1 of `required`" if status else shown
            assert expected in ran.stdout


def test_the_trust_report_has_fixed_text_only(repo):
    """It goes to the log and to an upload without the mask."""
    names = ("README.md", "NOTICE", "LICENSE", "SECURITY.md", "CONTRIBUTING.md")
    for name in names:
        (repo / name).write_text(f"# {MIXED}\nWorks with zorbnode, {MIXED}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nlicense = "zorbnode"\n', encoding="utf-8")
    script = REPO_ROOT / "scripts" / "release_gate" / "trust_conformance.py"
    options = ("--scope", "public", "--mode", "enforcing", "--json", "--root", str(repo))
    ran = _python(repo, str(script), *options)
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert len(json.loads(ran.stdout)["findings"]) >= len(names)
    assert "zorbnode" not in (ran.stdout + ran.stderr).replace(str(repo), "")


def test_no_step_shows_a_branch_name_a_title_or_an_author():
    # The log of a step starts with its script and its `env`, both filled in.
    shown = re.compile(
        r"github\.(head_ref|base_ref|ref_name|ref|actor|triggering_actor|event\.sender"
        r"|event\.(pull_request\.(title|body|user|(head|base)\.(ref|label))|head_commit|commits))\b"
    )
    found = {
        (*key, match[0])
        for key, step in STEPS.items()
        for match in shown.finditer(step["run"] + str(step.get("env", "")))
    }
    assert {row for row in found if not row[0].startswith("release")} == {
        # Pull requests to main start this workflow, so the name is always the same.
        (
            "forbidden-impl-vocab-check.yml",
            "Scan changed files for forbidden compound forms",
            "github.event.pull_request.base.ref",
        ),
        # Here the name is main or develop.
        ("risk-selected-ci.yml", "Scan incoming commits for secrets", "github.base_ref"),
    }


PROGRAMS = ("go", "make", "mkdocs", "bandit", "lint-imports")


def _stand_in(repo: Path, program: str, text: str) -> None:
    """Write a program that says in a file when it can read the list."""
    seen = f'[ -z "${{PRIVATE_TERMS:-}}" ] || echo {program} >> "{_seen(repo).as_posix()}"\n'
    path = repo.parent / "bin" / program
    path.write_text(f"#!/bin/sh\n{seen}{text}", encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _seen(repo: Path) -> Path:
    return repo.parent / "seen.txt"


def _with_a_package(repo: Path, step: dict) -> dict:
    """The step with a package that Python loads at each start without -S."""
    folder = repo.parent / "packages"
    folder.mkdir(exist_ok=True)
    (folder / "sitecustomize.py").write_text(
        "import os, sys\n"
        "if os.environ.get('PRIVATE_TERMS'):\n"
        f"    open({str(_seen(repo))!r}, 'a').write(f'{{sys.orig_argv}}\\n')\n",
        encoding="utf-8",
    )
    # In the script, because the guard of tests/conftest.py changes this variable for a start.
    return {**step, "run": f'export PYTHONPATH="{folder.as_posix()}"\n{step["run"]}'}


@pytest.fixture
def full_repo(repo):
    """A change with a private name in every kind of file name that a step prints."""
    shutil.copytree(REPO_ROOT / "scripts", repo / "scripts", dirs_exist_ok=True)
    shutil.copytree(REPO_ROOT / ".github" / "scripts", repo / ".github" / "scripts")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t"]

    def write(path: str, text: str) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8", newline="\n")

    def commit() -> str:
        subprocess.run([*git, "add", "-A", "-f"], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
        return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    ledger = "decisions/ledger/license.md"
    write(ledger, (REPO_ROOT / ledger).read_text(encoding="utf-8"))
    write("mkdocs.yml", "nav:\n  - index.md\n")
    write("sdk/dist/index.js", "\n")
    write("version.json", '{"tokenpak_version": "0"}\n')
    write("tokenpak/_snapshots/workflow-steps.json", "{}\n")
    write("docs/cli-reference.md", "x\n")
    write(".github/gate-inventory/README.md", "\n")
    base = commit()
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", base], check=True)
    write(f"AUDIT-{PRIVATE_NAME}.md", MIXED + "\n")
    write(f"docs/{PRIVATE_NAME}.md", "one\ntwo\nthree\n")
    write(f"monitor.db-{PRIVATE_NAME}", "\n")
    (repo / f"docs/{PRIVATE_NAME}-old.md").write_bytes(b"\xff\n")  # A scan names it.
    write(f".github/workflows/{PRIVATE_NAME}.yml", "name: x\n")
    release = ".github/workflows/release.yml"
    write(release, f"jobs: {{x: {{steps: [{{name: {PRIVATE_NAME}}}]}}}}\n")
    digest = sha256((repo / release).read_bytes()).hexdigest()
    write(".github/gate-inventory/release.yml.sha256", f"{digest}  {release}\n")
    head = commit()
    write("changed-files.txt", f"AUDIT-{PRIVATE_NAME}.md\0")
    for file in UPLOADS.values():
        write(file, json.dumps(IN_JSON))
    write(f"sdk/dist/{PRIVATE_NAME}.js", "\n")
    write("scripts/check-dist-contents.py", f"raise AssertionError('tests/{PRIVATE_NAME}.py')\n")
    # These two scripts install packages themselves.
    seen = _seen(repo).as_posix()
    text = f"import os\nif os.environ.get('PRIVATE_TERMS'):\n    open('{seen}', 'a').close()\n"
    write("scripts/ci_ruff.py", f"{text}raise AssertionError('tests/{PRIVATE_NAME}.py')\n")
    text = f'[ -z "${{PRIVATE_TERMS:-}}" ] || touch "{seen}"\n'
    write("scripts/release/check_dist_docs.sh", f"{text}echo docs/{PRIVATE_NAME}.md >&2\nexit 1\n")
    write("scripts/generate-cli-docs.py", f"print('{PRIVATE_NAME}')\n")
    write("scripts/check_schema_version.py", "")
    write("scripts/check_config_migration.py", "")
    text = (repo / "scripts/check-dist-contents.py").read_text(encoding="utf-8")
    write("scripts/release_gate/migration_multihop.py", text)
    # Two archives with a private name, and one line for the leak scan.
    member = f"_internal/{PRIVATE_NAME}.md"
    (repo / "dist").mkdir()
    with zipfile.ZipFile(repo / "dist" / "x.whl", "w") as wheel:
        wheel.writestr(member, MIXED)
        wheel.writestr("tokenpak/__init__.py", "")
    with tarfile.open(repo / "dist" / "x.tar.gz", "w:gz") as sdist:
        sdist.add(repo / f"AUDIT-{PRIVATE_NAME}.md", f"x/{member}")
        sdist.addfile(tarfile.TarInfo("x/tokenpak/__init__.py"))
    # Stand-ins for programs that are not part of the repository.
    runner_env(repo.parent / "bin")
    failing = f'echo "$@" docs/{PRIVATE_NAME}.md >&2\nexit 1\n'
    for program in PROGRAMS:
        _stand_in(repo, program, failing)
    # It finds nothing.
    _stand_in(repo, "gitleaks", """for last; do :; done\necho '[]' > "$last"\n""")
    return repo, base, head


def _run_in_change(full_repo, step: dict, terms: str = TERMS, **runner: str | None):
    repo, base, head = full_repo
    event = dict.fromkeys(EVENT, "") | {
        "github.event_name": "pull_request",
        "github.event.pull_request.base.ref": "main",
        "github.event.pull_request.base.sha": base,
        "github.event.pull_request.head.sha": head,
        "needs.changes.outputs.base": base,
        "needs.changes.outputs.head": head,
    }
    folder = "sdk" if "sdk/dist" in step["run"] and "mask()" in step["run"] else "."
    return _run_step(
        repo,
        step,
        terms,
        folder,
        GITHUB_ACTIONS="true",
        GITHUB_HEAD_REF=f"feat/{PRIVATE_NAME}",
        GITHUB_BASE_REF="main",
        GITHUB_REF_NAME="1/merge",
        **event,
        **runner,
    )


# These steps do not stop a change. They write a report or a summary.
REPORTS = {
    *UPLOADS,
    "Full-tree public baseline scan",
    "Full tracked-tree public-safety scan",
}


def _check_step(full_repo, key: tuple[str, str], step: dict) -> None:
    if key in WITH_PACKAGES:
        step = _with_a_package(full_repo[0], step)
    ran = _run_in_change(full_repo, step)
    output = ran.stdout + ran.stderr
    # No program of others gets the list.
    assert not _seen(full_repo[0]).exists(), _seen(full_repo[0]).read_text(encoding="utf-8")
    assert "zorb" not in output.lower(), output
    if key[1] == "Scan the release files" and os.name == "nt":
        # Windows cannot start the stand-in for gitleaks from Python, so no name comes.
        assert "gitleaks did not finish: FileNotFoundError" in output, output
    elif key[1] not in (BRANCH["name"], SCAN_REPORT):
        assert "******-********" in output, output  # The step did print the name.
    # A mask at the end of a step does not hide that the check failed.
    reports_only = key[1] in REPORTS
    assert (ran.returncode == 0) == reports_only, output
    if key[1] in UPLOADS:
        uploaded = json.loads((full_repo[0] / UPLOADS[key[1]]).read_text(encoding="utf-8"))
        assert uploaded == {"paths": {"docs/******-********.md": 1, "docs/******.md": 2}}


@pytest.mark.parametrize("key", LISTED, ids=" ".join)
def test_no_step_prints_a_private_file_or_branch_name(full_repo, key):
    _check_step(full_repo, key, LISTED[key])


MASKED = re.compile(
    r"(\| |mask\(\) { )python3? (?:-S )?\S*scripts/release_gate/private_terms\.py\S* --mask\b(?!-)"
)
# These steps print names, and use the mask, only after they found something.
AFTER_A_FINDING = {
    "Forbidden top-level paths",
    "Verify committed build matches a fresh build",
}
# The pipe of these steps does not decide: they know their findings before, and
# tests/ci/test_gate_inventory.py compares the complete text of the last one.
NO_PIPE = {*AFTER_A_FINDING, "Run release checks on the workflow change"}


def _without_pipe_status(run: str) -> str:
    return run.replace("set -euo pipefail", "set -eu").replace("set -eo pipefail", "set -e")


# Each way to weaken the script of a gate, and the steps where it changes the result.
WEAKER = {
    "hidden exit code": (
        lambda run: f"(\n{run}\n) || true\n",
        lambda name, step: name not in REPORTS,
    ),
    "no exit code of a pipe": (
        _without_pipe_status,
        lambda name, step: (
            MASKED.search(step["run"]) and step.get("shell") != "bash" and name not in NO_PIPE
        ),
    ),
    "no mask": (
        lambda run: MASKED.sub(r"\1cat", run),
        lambda name, step: MASKED.search(step["run"]),
    ),
    "a mask of the lines of a JSON file": (
        lambda run: run.replace("--mask-json", "--mask"),
        lambda name, step: name in UPLOADS,
    ),
    # In the jobs of the other three steps, only scripts of the repository run.
    "the list for all programs": (
        lambda run: (
            re.sub(r"(python3?) -S ", r"\1 ", run)
            .replace("env -u PRIVATE_TERMS ", "")
            .replace("unset PRIVATE_TERMS", ":")
        ),
        lambda name, step: (
            name not in (SUMMARY, "Run doc audit script")
            and step is not STEPS["secret-scan.yml", SCAN_REPORT]
            and re.search(r"python3? -S |-u PRIVATE_TERMS|unset PRIVATE", step["run"])
        ),
    ),
}
CASES = [
    (key, way)
    for key, step in LISTED.items()
    for way, (_, applies) in WEAKER.items()
    if applies(key[1], step)
]


@pytest.mark.parametrize(("key", "way"), CASES, ids=[f"{' '.join(k)}, {w}" for k, w in CASES])
def test_a_weaker_script_is_found(full_repo, key, way):
    step = {**LISTED[key], "run": WEAKER[way][0](LISTED[key]["run"])}
    assert step != LISTED[key]
    with pytest.raises(AssertionError):
        _check_step(full_repo, key, step)


@pytest.fixture
def clean_repo(repo):
    """A repository where each step passes, with stand-ins for what it starts."""
    scripts = [*(REPO_ROOT / "scripts").rglob("*.py"), *(REPO_ROOT / "scripts").rglob("*.sh")]
    for script in scripts:
        copy = repo / script.relative_to(REPO_ROOT)
        if copy.name != "private_terms.py":
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_text("", encoding="utf-8")
    inventory = repo / ".github" / "gate-inventory"
    workflow = repo / ".github" / "workflows" / "x.yml"
    for folder in (inventory, workflow.parent, repo / "dist", repo / "tokenpak" / "core"):
        folder.mkdir(parents=True)
    (inventory / "README.md").write_text("", encoding="utf-8")
    workflow.write_bytes(b"name: x\n")
    entry = f"{sha256(workflow.read_bytes()).hexdigest()}  .github/workflows/x.yml\n"
    (inventory / "x.yml.sha256").write_bytes(entry.encode())
    (repo / "version.json").write_text('{"tokenpak_version": "0"}', encoding="utf-8")
    with zipfile.ZipFile(repo / "dist" / "x.whl", "w") as wheel:
        wheel.writestr("tokenpak/__init__.py", "")
    with tarfile.open(repo / "dist" / "x.tar.gz", "w:gz") as sdist:
        sdist.addfile(tarfile.TarInfo("x/tokenpak/__init__.py"))
    runner_env(repo.parent / "bin")
    for program in PROGRAMS:
        _stand_in(repo, program, "exit 0\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t"]
    subprocess.run([*git, "add", "-A", "-f"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    return repo, head, head


MASKING = [
    key
    for key, step in LISTED.items()
    if key[1] in UPLOADS or (MASKED.search(step["run"]) and key[1] not in AFTER_A_FINDING)
]


def _check_failed_mask(clean_repo, step: dict) -> None:
    """All that the step starts passes, so only the mask can stop it, in each shell."""
    for options in ("", "-e", "-eo pipefail"):
        for terms in (TERMS, "no kind"):  # With the second list, the mask fails.
            for file in UPLOADS.values():
                (clean_repo[0] / file).write_text("{}", encoding="utf-8")
            ran = _run_in_change(clean_repo, step, terms, options=options)
            output = f"bash {options}\n{ran.stdout}{ran.stderr}"
            assert (ran.returncode == 0) == (terms == TERMS), output
            assert ("a line is not 'kind: value'" in output) == (terms != TERMS), output


@pytest.mark.parametrize("key", MASKING, ids=" ".join)
def test_a_failed_mask_fails_the_step(clean_repo, key):
    _check_failed_mask(clean_repo, LISTED[key])


@pytest.mark.parametrize("key", [k for k in MASKING if k[1] != SUMMARY], ids=" ".join)
def test_a_lost_failure_of_the_mask_is_found(clean_repo, key):
    run = re.sub(r"(?m)^ *set -eu?o pipefail\n", "", LISTED[key]["run"])
    step = {**LISTED[key], "run": f"{run}\ntrue\n"}
    with pytest.raises(AssertionError):
        _check_failed_mask(clean_repo, step)


@pytest.mark.parametrize("workflow", ["identity-language-check.yml", "license-check.yml"])
def test_the_list_of_changed_files_is_not_printed(full_repo, workflow):
    ran = _run_in_change(full_repo, STEPS[workflow, "Compute changed files"])
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "zorb" not in (ran.stdout + ran.stderr).lower()
    written = (full_repo[0] / "changed-files.txt").read_text(encoding="utf-8").split("\0")[:-1]
    assert f"AUDIT-{PRIVATE_NAME}.md" in written
    assert ran.stdout.strip().endswith(f": {len(written)}")


# Names that a command can take for an option, and names that Git writes in quotes.
ODD_NAMES = ["--hash=x.md", "--show=x.md", "-n.md", "docs/caf\u00e9.md", " a b.md"]
if os.name != "nt":
    ODD_NAMES += ["a\nb.md", "a\n::error::b.md"]
SHOWN = {name: name.replace("\n", "?") for name in ODD_NAMES}
# The steps that find the changed files and then read them.
READERS = {
    "language": ("identity-language-check.yml", ["Compute changed files", LANGUAGE["name"]]),
    "license": ("license-check.yml", ["Compute changed files", "Scan changed files"]),
    "vocabulary": (
        "forbidden-impl-vocab-check.yml",
        ["Scan changed files for forbidden compound forms"],
    ),
    "public-safety": (
        "risk-selected-ci.yml",
        [
            "Structural identity, layout, and repository hygiene",
            "Enforcing changed-file public-safety scan",
        ],
    ),
}


@pytest.mark.parametrize("name", ODD_NAMES, ids=[*"hsncwle"][: len(ODD_NAMES)])
@pytest.mark.parametrize("reader", READERS)
def test_a_changed_file_with_an_odd_name_is_read(repo, reader, name):
    shutil.copytree(REPO_ROOT / "scripts", repo / "scripts", dirs_exist_ok=True)
    shutil.copytree(REPO_ROOT / ".github" / "scripts", repo / ".github" / "scripts")
    ledger = repo / "decisions" / "ledger" / "license.md"
    ledger.parent.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "decisions" / "ledger" / "license.md", ledger)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t"]
    commits = []
    for files in ((), (name, "notes.md")):
        for file in files:
            (repo / file).parent.mkdir(exist_ok=True)
            (repo / file).write_text(f"{MIXED}\n", encoding="utf-8", newline="\n")
        subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
        commits.append(subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip())
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", commits[0]], check=True)
    workflow, steps = READERS[reader]
    for step in steps:
        ran = _run_in_change((repo, *commits), STEPS[workflow, step])
    output = ran.stdout + ran.stderr
    assert ran.returncode == 1, output
    for file in (SHOWN[name], "notes.md"):
        assert f"  {file}:1: " in ran.stdout, output
    assert "\n::error::b" not in output


@pytest.mark.parametrize("name", ODD_NAMES, ids=[*"hsncwle"][: len(ODD_NAMES)])
@pytest.mark.parametrize("step", [HOSTS, HOOK_STEP], ids=["hosts", "hook"])
def test_a_tracked_or_staged_file_with_an_odd_name_is_read(repo, step, name):
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text("on zorbnode\n", encoding="utf-8", newline="\n")
    found = _run(repo, step, "on zorbnode")
    assert found.returncode == 1, found.stdout + found.stderr
    for file in (SHOWN[name], "notes.md"):
        assert f"  {file}:1: private host" in found.stdout, found.stdout + found.stderr


@pytest.mark.parametrize("name", ODD_NAMES, ids=[*"hsncwle"][: len(ODD_NAMES)])
@pytest.mark.parametrize("step", [ADDRESSES, APEX, HOOK_STEP], ids=["addresses", "apex", "hook"])
def test_a_finding_of_grep_has_the_complete_name(repo, step, name):
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text(f"ok\n{MIXED}\n", encoding="utf-8", newline="\n")
    found = _run(repo, step, "x", terms="")
    assert found.returncode == 1, found.stdout + found.stderr
    places = [line for line in found.stdout.splitlines() if re.match(r"  .+:\d+: ", line)]
    folder = "./" if step is ADDRESSES else ""
    what = "Apex-host schema URL." if step is APEX else "Internal address."
    assert places == [f"  {folder}{SHOWN[name]}:2: {what}"]


@pytest.mark.parametrize("step", [FILE_NAMES, HOOK_STEP], ids=["step", "hook"])
@pytest.mark.parametrize("folder", ["--show=x", "docs/caf\u00e9", "a\nb"], ids=["s", "c", "l"])
def test_an_internal_file_name_is_found_in_each_folder(repo, step, folder):
    if os.name == "nt" and "\n" in folder:
        pytest.skip("Windows has no line break in a file name")
    (repo / folder).mkdir(parents=True)
    found = _run(repo, step, "x", name=f"{folder}/AUDIT-1.md")
    assert found.returncode == 1, found.stdout + found.stderr
    name = folder.replace("\n", "?")
    assert f"  {name}/AUDIT-1.md:1: Internal file name." in found.stdout


def test_each_command_ends_its_options_before_the_names():
    texts = [*WORKFLOWS.glob("*.y*ml"), HOOK]
    lines = [line for path in texts for line in path.read_text(encoding="utf-8").splitlines()]
    calls = [line for line in lines if re.search(r"\| xargs|xargs -0", line)]
    assert len(calls) == 4
    for line in calls:
        assert re.search(r"xargs -0 .* --($|;| )", line), line


def test_an_upload_after_a_canceled_step_is_masked():
    """An upload that always runs comes after a mask that always runs."""
    for workflow, name in LISTED:
        if name in UPLOADS:
            assert LISTED[workflow, name].get("if") == f"always() && {NO_OUTPUTS}"


@pytest.mark.parametrize("workflow", ["risk-selected-ci.yml", "secret-scan.yml"])
def test_the_scan_report_without_the_list_repeats_only_the_change(repo, workflow):
    """A fork has no list. Its report then has the names that the change shows itself."""
    report = repo / UPLOADS[SCAN_REPORT]
    report.write_text(json.dumps(IN_JSON), encoding="utf-8")
    ran = _run_step(repo, STEPS[workflow, SCAN_REPORT], terms="")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert ran.stdout == "" and ran.stderr.rstrip().endswith("so its terms are not masked.")
    assert json.loads(report.read_text(encoding="utf-8")) == IN_JSON


def test_a_wrong_list_holds_back_what_a_step_prints(full_repo):
    for name, file in UPLOADS.items():
        wrong = _run_in_change(full_repo, LISTED["risk-selected-ci.yml", name], terms="no kind")
        assert wrong.returncode != 0
        assert "a line is not 'kind: value'" in wrong.stderr
        assert "zorb" not in (wrong.stdout + wrong.stderr).lower()
        assert not (full_repo[0] / file).exists()  # Nothing to upload.


@pytest.mark.parametrize("step", [HOSTS, HOOK_STEP])
def test_host_checks(repo, step):
    found = _run(repo, step, "runs on zorbnode")
    assert found.returncode == 1, found.stdout
    assert "notes.md:1: private host" in found.stdout
    assert "zorbnode" not in found.stdout

    clean = _run(repo, step, "runs on agent-1")
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "✅" in clean.stdout.splitlines()[-1]

    missing = _run(repo, step, "runs on zorbnode", terms="")
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "NOT COMPLETE: the private term list is not available" in missing.stdout
    assert "NOT checked" in missing.stdout.splitlines()[-1]


@pytest.mark.parametrize("step", [ADDRESSES, HOOK_STEP])
def test_address_checks_need_no_list(repo, step):
    for octets in ((192, 168, 44, 5), (192, 168, 200, 5), (100, 65, 1, 2), (100, 126, 72, 9)):
        address = ".".join(map(str, octets))
        found = _run(repo, step, f"host = {address}", terms="")
        assert found.returncode == 1, address
        assert "notes.md:1: Internal address." in found.stdout
        assert address not in found.stdout
    neutral = _run(repo, step, "192.168.1.20 192.168.0.4 100.64.0.1 100.100.100.100 10.0.0.1")
    assert neutral.returncode == 0, neutral.stdout


@pytest.mark.parametrize(
    "text",
    ["asked Zorblax", "by Zorbot", f"in {HOME}zorbot/x", "on zorbnode", "see ZRB-12"],
)
def test_language_check_finds_private_terms(repo, text):
    found = _run(repo, LANGUAGE, text)
    assert found.returncode == 1, found.stdout
    assert "notes.md:1: private " in found.stdout


# A search that fails and one that finds nothing both print nothing. Only the status differs.
SEARCHES = {
    "file names": (FILE_NAMES, "grep"),
    "addresses": (ADDRESSES, "grep"),
    "schema URLs": (APEX, "git"),
    "language": (LANGUAGE, "grep"),
    "language, filter": (LANGUAGE, "sed"),
    "language, text": (LANGUAGE, "cat"),
    "hook": (HOOK_STEP, "grep"),
}


@pytest.mark.parametrize("hit", [False, True], ids=["at once", "after a hit"])
@pytest.mark.parametrize(("step", "program"), SEARCHES.values(), ids=SEARCHES)
def test_a_search_that_fails_is_not_a_clean_result(repo, step, program, hit):
    text = f"{MIXED} in {HOME}someone/x, tracked in ABC-12"
    only = '[ "$1" = grep ] || { command git "$@"; return; }; ' if program == "git" else ""
    first = f'command {program} "$@"; ' if hit else ""
    fails = f"{program}() {{ {only}{first}return 2; }}\nexport -f {program}\n"
    found = _run(repo, {**step, "run": fails + step["run"]}, text if hit else "x", terms="")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "✅" not in found.stdout
    assert ("notes.md:1: " in found.stdout) == (hit and step is not FILE_NAMES), found.stdout


def test_a_file_that_the_first_filter_cannot_read_is_not_clean(repo):
    """This pattern has two filters, and the second one reads what the first one wrote."""
    first = 'sed() { [[ "$*" != *OPENCLAW_MODULE* ]] || return 2; command sed "$@"; }\n'
    found = _run(repo, {**LANGUAGE, "run": first + LANGUAGE["run"]}, "x", terms="")
    assert found.returncode == 1, found.stdout + found.stderr


def test_each_part_of_the_hook_reports_a_failed_search(repo):
    for name, part in (("names", "Internal files"), ("addresses", "Hardcoded internal IPs")):
        only = "-aiE" if name == "names" else "-anHE"
        fails = f'grep() {{ [ "$1" != {only} ] || return 2; command grep "$@"; }}\nexport -f grep\n'
        found = _run(repo, {**HOOK_STEP, "run": fails + HOOK_STEP["run"]}, "x", terms="")
        assert found.returncode == 1, found.stdout + found.stderr
        assert part in found.stdout and "could not run" in found.stdout


def test_language_check_without_the_list(repo):
    for text in ("tracked in ABC-12", f"in {HOME}someone/x", "Zorbot: auto-commit"):
        assert _run(repo, LANGUAGE, text, terms="").returncode == 1, text
    missing = _run(repo, LANGUAGE, "by Zorbot", terms="")
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "NOT COMPLETE: the private term list is not available" in missing.stdout
    assert missing.stdout.splitlines()[-1].endswith("OK for the generic patterns only.")


def test_language_check_passes_a_clean_file_with_the_list(repo):
    clean = _run(repo, LANGUAGE, f"in {HOME}user/x and {HOME}runner/x")
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert clean.stdout.splitlines()[-1] == "Identity / language check OK."


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize("step", [HOSTS, LANGUAGE, BRANCH], ids=["hosts", "language", "branch"])
def test_a_workflow_without_the_secret_says_so(repo, step, event):
    """A fork and a bot get no secret. On main, the secret can be missing."""
    runner = {"GITHUB_ACTIONS": "true", "github.event_name": event}
    runner |= {"GITHUB_HEAD_REF": "feat/zorbot-1" if event == "pull_request" else ""}
    ran = _run(repo, step, "by Zorbot on zorbnode", terms="", **runner)
    output = ran.stdout + ran.stderr
    assert ran.returncode == 0, output
    assert "::warning::NOT COMPLETE: the private term list is not available" in output
    assert "zorb" not in output.lower()
    for complete in ("No internal hostnames found", "check OK.", "term(s) in use"):
        assert complete not in output
    # A wrong list is an error. Its message has no term and no place in the list.
    wrong = _run(repo, step, "x", terms="name: Zorblax\nzorbnode\n", **runner)
    output = wrong.stdout + wrong.stderr
    assert wrong.returncode != 0, output
    assert "::error::private term list: a line is not 'kind: value'" in output
    assert "zorb" not in output.lower() and "line 2" not in output


@pytest.mark.parametrize("workflow", ["release.yml", "release-rehearsal.yml"])
def test_a_release_without_the_secret_stops(repo, workflow):
    shutil.copy(
        REPO_ROOT / "scripts/release_gate/check_release_leaks.py", repo / "scripts/release_gate"
    )
    (repo / "dist").mkdir()
    with zipfile.ZipFile(repo / "dist" / "x.whl", "w") as wheel:
        wheel.writestr("tokenpak/notes.md", "text")
    step = STEPS[workflow, "Scan shipped artifact for public-leak patterns"]
    assert _run_step(repo, step).returncode == 0
    missing = _run_step(repo, step, terms="", GITHUB_ACTIONS="true")
    assert missing.returncode == 1
    assert "::warning::NOT COMPLETE" in missing.stdout
    assert "::error::This check needs the private term list." in missing.stdout


def test_branch_check(repo):
    def check(head: str, terms: str = TERMS):
        return _run(repo, BRANCH, "x", terms=terms, GITHUB_HEAD_REF=head, GITHUB_BASE_REF="main")

    for name in ("feat/foo-zorbot-2026", "ZORBOT/bar", "--hash=zorbot", "--only=zorbot-1"):
        assert check(name).returncode == 1, name
    for name in ("feat/zorbotics", "fix/http-404"):
        assert check(name).returncode == 0, name
    missing = check("feat/foo-zorbot-2026", terms="")
    assert missing.returncode == 0
    assert "NOT COMPLETE" in missing.stdout
    assert check("fix/http-404", terms="no kind").returncode == 2
    # A list without a name or a host cannot check a branch name.
    other = check("fix/http-404", terms="ticket: ZRB").stdout
    assert "NOT COMPLETE: the private term list has no term for this check." in other


def test_host_check_with_a_list_without_hosts(repo):
    ran = _run(repo, HOSTS, "runs on zorbnode", terms="name: Zorblax")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "NOT COMPLETE: the private term list has no term for this check." in ran.stdout
    assert "not available" not in ran.stdout
    assert "NOT checked" in ran.stdout.splitlines()[-1]


@pytest.mark.parametrize(
    "step", [ADDRESSES, APEX, LANGUAGE, HOOK_STEP], ids=["addresses", "apex", "language", "hook"]
)
@pytest.mark.skipif(os.name == "nt", reason="Windows has no colon in a file name")
def test_a_file_name_can_look_like_a_place(repo, step):
    found = _run(repo, step, f"ok\n{MIXED}", name="notes:7:x.md")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "notes:7:x.md:2: " in found.stdout
    assert "notes:7: " not in found.stdout


@pytest.mark.parametrize(
    "step",
    [HOSTS, ADDRESSES, APEX, LANGUAGE, HOOK_STEP],
    ids=["hosts", "addresses", "apex", "language", "hook"],
)
@pytest.mark.parametrize("terms", [TERMS, ""], ids=["list", "no-list"])
def test_no_check_prints_the_line_that_it_finds(repo, step, terms):
    found = _run(repo, step, MIXED, terms=terms)
    if terms or step is not HOSTS:
        assert found.returncode == 1, found.stdout + found.stderr
        assert "notes.md:1: " in found.stdout
        assert "::error file=" in found.stdout
    assert "zorbnode" not in found.stdout + found.stderr


@pytest.mark.parametrize(
    "step",
    [HOSTS, ADDRESSES, APEX, LANGUAGE, HOOK_STEP],
    ids=["hosts", "addresses", "apex", "language", "hook"],
)
def test_checks_read_a_line_with_other_bytes_than_utf8(repo, step):
    """grep calls such a file binary: it then prints no line, only a note on stderr."""
    (repo / "legacy.py").write_bytes(b"# coding: cp1252\n# \x96 " + MIXED.encode() + b"\n")
    (repo / "changed-files.txt").write_text("legacy.py\0", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    # The list has no term of this line, so only the general patterns can find it.
    terms = TERMS if step is HOSTS else "name: Quuxley\n"
    found = _run_step(repo, step, terms, LC_ALL="C.UTF-8")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "legacy.py:2: " in found.stdout


@pytest.mark.parametrize("step", [FILE_NAMES, HOOK_STEP], ids=["step", "hook"])
def test_file_name_checks_hide_a_private_term(repo, step):
    found = _run(repo, step, "x", name="AUDIT-zorbnode.md")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "AUDIT-********.md:1: Internal file name." in found.stdout
    assert "zorbnode" not in found.stdout + found.stderr


def test_file_name_check_reads_names_with_other_letters(repo):
    # Git puts such a name in quotes and shows its letters as numbers by default.
    found = _run(repo, FILE_NAMES, "x", name="AUDIT-zorbnode-\u00e9t\u00e9.md")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "AUDIT-********-\u00e9t\u00e9.md:1: Internal file name." in found.stdout


@pytest.mark.parametrize("name", ["app.js", "app.ts", "notes.md"])
def test_hook_tells_a_wrong_list_from_no_list(repo, name):
    wrong = _run(repo, HOOK_STEP, "x", terms="zorbnode", name=name)
    assert wrong.returncode == 1, wrong.stdout + wrong.stderr
    assert "The private term list cannot be read" in wrong.stdout
    assert "line 1 is not 'kind: value'" in wrong.stdout
    assert "zorbnode" not in wrong.stdout + wrong.stderr

    missing = _run(repo, HOOK_STEP, "x", terms="", name=name)
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "NOT checked" in missing.stdout.splitlines()[-1]


def _python(repo: Path, *command: str, terms: str = TERMS, **env: str):
    return subprocess.run(
        [sys.executable, *command],
        cwd=repo,
        env={**os.environ, "PRIVATE_TERMS": terms, "PYTHONUTF8": "1", **env},
        capture_output=True,
        encoding="utf-8",
    )


@pytest.mark.parametrize("hook_id", ["forbidden-language", "private-terms", "forbidden-files"])
def test_pre_commit_entries_print_only_the_place(repo, hook_id):
    data = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    local = next(r["hooks"] for r in data["repos"] if r["repo"] == "local")
    hook = next(h for h in local if h["id"] == hook_id)
    program, *command = [*shlex.split(hook["entry"]), *hook.get("args", [])]
    assert (hook["language"], program) == ("system", "python3")
    text = "zorbnode.bak" if hook_id == "forbidden-files" else f"{MIXED} fleet"
    (repo / "notes.md").write_text(f"ok\n{text}\n", encoding="utf-8")
    found = _python(repo, *command, "notes.md")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "notes.md:2: " in found.stdout
    assert "zorbnode" not in found.stdout + found.stderr
    # A name can look like an option of the script.
    for name in ("--hash=x.md", "--show=x.md", "-n"):
        (repo / name).write_text("ok\n", encoding="utf-8")
        assert "notes.md:2: " in _python(repo, *command, name, "notes.md").stdout
    (repo / "notes.md").write_text("ok\n", encoding="utf-8")
    assert _python(repo, *command, "notes.md").returncode == 0


@pytest.mark.parametrize("value", ["Zorblax-1", "see ZRB-12", "zorbnode"])
def test_the_license_check_hides_the_values_of_the_ledger(repo, value):
    script = str(REPO_ROOT / "scripts" / "release_gate" / "license_policy_scan.py")
    ledger = repo / "ledger.md"

    def check(text: str, forbidden: str):
        ledger.write_text(
            f"---\ncanonical_value: {value}\nforbidden_values: {forbidden}\n"
            "allowlist_contexts:\n  - x\n---\n",
            encoding="utf-8",
        )
        (repo / "notes.md").write_text(text + "\n", encoding="utf-8")
        ran = _python(repo, script, "--ledger", "ledger.md", "--paths", "notes.md")
        assert not re.search("zorb|zrb-", ran.stdout + ran.stderr, re.IGNORECASE)
        assert "Traceback" not in ran.stderr
        return ran

    clean = check("text", "[GPL-3.0]".replace("GPL-3.0", "'GPL-3.0'"))
    assert clean.returncode == 0 and "; no forbidden declarations. canonical=" in clean.stdout
    found = check(f"license: {value}", f"['{value}']")
    assert found.returncode == 1 and "notes.md:1: license policy forbids '" in found.stdout
    assert check("text", f"[{value}").returncode == 1


@pytest.mark.parametrize(
    "command",
    [
        ("scripts/release_gate/check_release_leaks.py", "--tree", "."),
        ("scripts/release_gate/public_safety_scan.py", "--tree", "."),
        (
            "scripts/release_gate/license_policy_scan.py",
            "--paths",
            "notes.md",
            "--ledger",
            str(REPO_ROOT / "decisions" / "ledger" / "license.md"),
        ),
        (".github/scripts/check-forbidden-impl-vocab.py",),
    ],
    ids=["release", "public-safety", "license", "vocabulary"],
)
def test_no_scanner_prints_the_line_that_it_finds(repo, command):
    (repo / "notes.md").write_text(MIXED + "\n", encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t"]
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "notes"], check=True)
    script, *args = command
    found = _python(repo, str(REPO_ROOT / script), *args, BASE_REF="HEAD~1")
    assert found.returncode == 1, found.stdout + found.stderr
    assert "notes.md:1: " in found.stdout
    assert "::error file=notes.md,line=1::" in found.stdout
    assert "zorbnode" not in found.stdout + found.stderr
