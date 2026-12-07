# SPDX-License-Identifier: Apache-2.0
"""CI must run the pull request template link tests when a guidance source changes.

tests/docs/test_pr_template_changelog_links.py fails when a changelog guidance
link of the pull request template stops opening its heading. Pull requests run
it in the docs_claims job of the risk-selected workflow. The change classifier
selects that job for AGENTS.md and CONTRIBUTING.md, and for the template
through its full-conservative fallback for unclassified paths.

These tests pin that path:

- The classifier selects docs_claims for each guidance source.
- The workflow's top-level keys, the changes job that resolves the commit
  range and runs the classifier, and the docs_claims job have exactly the shape
  below, apart from the commit that each action is pinned to. An added env,
  shell, working directory, default, container, condition, step, action input
  or masked exit code, a narrower pytest command, or a changed selection or
  head commit fails here.
- The job's pytest command, run with the repository's pytest settings and
  environment, collects the link tests, and they pass when run by node id. A
  conftest.py, pytest.ini, addopts, PYTEST_ADDOPTS or collection setting that
  deselects, skips or stops collecting them fails here, as long as it leaves
  this module running. A setting that also drops this module, or a pull
  request that only adds one, is beyond what a test can catch.

The workflow is read with PyYAML's BaseLoader, as tests/ci/test_workflow_topology.py
reads it, except that a key repeated in one mapping is refused.
"""

from __future__ import annotations

import copy
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "risk-selected-ci.yml"
LINK_TEST = "tests/docs/test_pr_template_changelog_links.py"
# The files whose edits can move a changelog guidance link or its heading.
GUIDANCE_SOURCES = (".github/PULL_REQUEST_TEMPLATE.md", "AGENTS.md", "CONTRIBUTING.md")
LINK_TESTS = (
    f"{LINK_TEST}::test_changelog_guidance_link_opens_its_heading"
    "[CONTRIBUTING.md#submitting-changes]",
    f"{LINK_TEST}::test_changelog_guidance_link_opens_its_heading[AGENTS.md#changelog-entries]",
    f"{LINK_TEST}::test_every_same_repository_link_in_the_template_resolves",
)
# The arguments of the docs_claims job's pytest command.
CI_ARGS = (
    "tests/docs/",
    "tests/benchmarks/test_headline_claim.py",
    "-q",
    "--tb=short",
    "--continue-on-collection-errors",
)

EXPECTED_WORKFLOW = {
    "name": "Risk-selected CI",
    "on": {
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
    },
    "concurrency": {
        "group": "risk-selected-${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": "true",
    },
    "permissions": {"contents": "read"},
}
_PINNED = "<commit>"
EXPECTED_DOCS_JOB = {
    "name": "Documentation, links, and public claims",
    "needs": "changes",
    "if": "${{ always() && needs.changes.outputs.run_docs_claims == 'true' }}",
    "runs-on": "ubuntu-latest",
    "timeout-minutes": "45",
    "steps": [
        {
            "uses": f"actions/checkout@{_PINNED}",
            "with": {"ref": "${{ needs.changes.outputs.head }}"},
        },
        {
            "uses": f"actions/setup-python@{_PINNED}",
            "with": {"python-version": "3.12", "cache": "pip"},
        },
        {"name": "Install documentation shape", "run": 'python -m pip install -e ".[dev,docs]"'},
        {
            "name": "Build documentation strictly",
            "run": (
                "bash scripts/audit-docs.sh --release-gate\n"
                "mkdocs build --strict\n"
                "bash scripts/check-cli-docs.sh\n"
            ),
        },
        {
            "name": "Run docs and headline-claim tests",
            "run": (
                "python -m pytest \\\n"
                "  tests/docs/ tests/benchmarks/test_headline_claim.py \\\n"
                "  -q --tb=short --continue-on-collection-errors\n"
            ),
        },
    ],
}
_ACTION_PIN = re.compile(r"(?P<action>[^@\s]+)@[0-9a-f]{40}")


class _UniqueKeyLoader(yaml.BaseLoader):
    """BaseLoader that refuses a key repeated in one mapping."""


def _construct_mapping(loader: yaml.BaseLoader, node: yaml.MappingNode) -> dict:
    keys = [loader.construct_object(key) for key, _ in node.value]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise yaml.constructor.ConstructorError(
            None, None, f"repeated keys {repeated}", node.start_mark
        )
    return yaml.BaseLoader.construct_mapping(loader, node, deep=True)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_workflow(text: str) -> dict:
    return yaml.load(text, Loader=_UniqueKeyLoader)


# The changes job, as it stands in the workflow, with each action's commit
# replaced by the placeholder.
EXPECTED_CHANGES_JOB = load_workflow(
    r"""name: Changed-surface classifier
runs-on: ubuntu-latest
timeout-minutes: 10
outputs:
  base: ${{ steps.range.outputs.base }}
  head: ${{ steps.range.outputs.head }}
  uv_lock_changed: ${{ steps.lock.outputs.changed }}
  classifier_ok: ${{ steps.classify.outputs.classifier_ok }}
  python_proxy: ${{ steps.classify.outputs.python_proxy }}
  packaging_dependencies: ${{ steps.classify.outputs.packaging_dependencies }}
  migration_storage: ${{ steps.classify.outputs.migration_storage }}
  pricing_billing: ${{ steps.classify.outputs.pricing_billing }}
  docs_claims: ${{ steps.classify.outputs.docs_claims }}
  javascript_sdk: ${{ steps.classify.outputs.javascript_sdk }}
  workflow_release: ${{ steps.classify.outputs.workflow_release }}
  unknown: ${{ steps.classify.outputs.unknown }}
  shared_core: ${{ steps.classify.outputs.shared_core }}
  large_diff: ${{ steps.classify.outputs.large_diff }}
  multi_surface: ${{ steps.classify.outputs.multi_surface }}
  full_conservative: ${{ steps.classify.outputs.full_conservative }}
  run_python_proxy: ${{ steps.classify.outputs.run_python_proxy }}
  run_full_python: ${{ steps.classify.outputs.run_full_python }}
  run_integration_chaos: ${{ steps.classify.outputs.run_integration_chaos }}
  run_determinism_benchmarks: ${{ steps.classify.outputs.run_determinism_benchmarks }}
  run_packaging_dependencies: ${{ steps.classify.outputs.run_packaging_dependencies }}
  run_migration_storage: ${{ steps.classify.outputs.run_migration_storage }}
  run_pricing_billing: ${{ steps.classify.outputs.run_pricing_billing }}
  run_docs_claims: ${{ steps.classify.outputs.run_docs_claims }}
  run_javascript_sdk: ${{ steps.classify.outputs.run_javascript_sdk }}
  run_workflow_release: ${{ steps.classify.outputs.run_workflow_release }}
steps:
  - name: Checkout exact change head
    uses: actions/checkout@<commit>
    with:
      fetch-depth: 0
      ref: ${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}

  - name: Set up Python
    uses: actions/setup-python@<commit>
    with:
      python-version: "3.11"

  - name: Resolve exact comparison range
    id: range
    shell: bash
    run: |
      set -euo pipefail
      event="${{ github.event_name }}"
      head="${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}"
      if [[ "$event" == "pull_request" ]]; then
        # A PR base tip can advance without being present in the feature
        # head.  The merge base is the exact ancestor that owns the PR
        # delta; comparing the two tips would also pull unrelated base-side
        # commits into classification and trust scans.
        base_tip="${{ github.event.pull_request.base.sha }}"
        base="$(git merge-base "$base_tip" "$head")"
      elif [[ "$event" == "push" ]]; then
        base="${{ github.event.before }}"
        if [[ -z "$base" || "$base" == "0000000000000000000000000000000000000000" ]]; then
          base="$(git rev-parse "${head}^")"
        fi
      else
        # Manual dispatches must name their exact audit range.  Guessing a
        # base (or using base == head) would make the enforcing delta
        # public-safety, license, and secret scans silently inspect zero
        # incoming commits.
        base="${{ inputs.base_sha }}"
        if [[ -z "$base" || "$base" == "$head" ]]; then
          echo "manual dispatch requires base_sha to name a distinct ancestor of $head" >&2
          exit 1
        fi
        if [[ ! "$base" =~ ^[0-9a-fA-F]{40}$ ]]; then
          echo "manual dispatch base_sha must be one full commit SHA" >&2
          exit 1
        fi
      fi
      git cat-file -e "${base}^{commit}"
      git cat-file -e "${head}^{commit}"
      if ! git merge-base --is-ancestor "$base" "$head"; then
        echo "comparison base $base is not an ancestor of head $head" >&2
        exit 1
      fi
      echo "base=$base" >> "$GITHUB_OUTPUT"
      echo "head=$head" >> "$GITHUB_OUTPUT"

  - name: Detect uv.lock changes
    id: lock
    shell: bash
    env:
      BASE: ${{ steps.range.outputs.base }}
      HEAD: ${{ steps.range.outputs.head }}
    run: |
      changed_paths=$(git diff --name-only --no-renames "$BASE" "$HEAD" -- uv.lock)
      if [[ -n "$changed_paths" ]]; then
        echo 'changed=true' >> "$GITHUB_OUTPUT"
      else
        echo 'changed=false' >> "$GITHUB_OUTPUT"
      fi

  - name: Classify changed surfaces
    id: classify
    shell: bash
    run: |
      set +e
      classifier_args=()
      if [[ "${{ github.event_name }}" == "workflow_dispatch" ]]; then
        classifier_args+=(--force-full-conservative)
      fi
      python3 scripts/ci/classify_changes.py \
        --base "${{ steps.range.outputs.base }}" \
        --head "${{ steps.range.outputs.head }}" \
        --output-json ci-selection.json \
        --github-output "$GITHUB_OUTPUT" \
        "${classifier_args[@]}"
      rc=$?
      if [[ $rc -ne 0 ]]; then
        python3 scripts/ci/classify_changes.py \
          --base "${{ steps.range.outputs.base }}" \
          --head "${{ steps.range.outputs.head }}" \
          --output-json ci-selection.json \
          --github-output "$GITHUB_OUTPUT" \
          --fallback-error "classifier exited with status $rc"
      fi
      exit 0

  - name: Display selection summary
    run: python3 -m json.tool ci-selection.json

  - name: Upload selection contract
    if: always()
    uses: actions/upload-artifact@<commit>
    with:
      name: risk-selected-ci-contract
      path: ci-selection.json
      retention-days: 30
"""
)


def _without_pins(value):
    """*value* with each full-commit action pin replaced by a placeholder."""
    if isinstance(value, dict):
        return {
            key: (
                _ACTION_PIN.sub(rf"\g<action>@{_PINNED}", item)
                if key == "uses" and isinstance(item, str) and _ACTION_PIN.fullmatch(item)
                else _without_pins(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_pins(item) for item in value]
    return value


def workflow_problems(workflow: object) -> list[str]:
    """Explain how *workflow* departs from the pinned docs_claims path."""
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        return ["the workflow has no mapping of jobs"]
    problems = []
    top = {key: value for key, value in workflow.items() if key != "jobs"}
    if top != EXPECTED_WORKFLOW:
        problems.append(f"the workflow's top-level keys changed: {top!r}")
    jobs = workflow["jobs"]
    job = _without_pins(jobs.get("docs_claims"))
    if job != EXPECTED_DOCS_JOB:
        problems.append(f"the docs_claims job changed: {job!r}")
    changes = _without_pins(jobs.get("changes"))
    if changes != EXPECTED_CHANGES_JOB:
        problems.append(f"the changes job changed: {changes!r}")
    return problems


def _classifier():
    path = REPO_ROOT / "scripts" / "ci" / "classify_changes.py"
    spec = importlib.util.spec_from_file_location("_classify_changes_for_docs", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _pytest(root: Path, args: tuple[str, ...], env: dict[str, str] | None) -> str:
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args]
    result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=120)
    return result.stdout + result.stderr


def run_problems(root: Path, env: dict[str, str] | None = None) -> list[str]:
    """Check that the docs job's command collects the link tests and that they pass."""
    collected = set(_pytest(root, (*CI_ARGS, "--collect-only"), env).split())
    problems = [f"the docs job's pytest command does not collect {node}" for node in LINK_TESTS]
    problems = [problem for node, problem in zip(LINK_TESTS, problems) if node not in collected]
    output = _pytest(root, ("-rA", *LINK_TESTS), env)
    passed = {line.split(" ", 1)[1] for line in output.splitlines() if line.startswith("PASSED ")}
    return problems + [
        f"{node} does not pass when run by node id" for node in LINK_TESTS if node not in passed
    ]


def test_workflow_runs_the_docs_tests_unchanged():
    problems = workflow_problems(load_workflow(WORKFLOW.read_text(encoding="utf-8")))
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("status", ["M", "A", "D", "R"])
@pytest.mark.parametrize("path", GUIDANCE_SOURCES)
def test_a_change_to_a_guidance_source_selects_the_docs_job(path, status):
    classifier = _classifier()
    # The new path of a rename selects no docs job by itself.
    old_path = path if status == "R" else None
    new_path = "tokenpak/agents_notes.py" if status == "R" else path
    change = classifier.ChangedPath(status, new_path, old_path)
    assert classifier.classify_changes([change])["selections"]["docs_claims"] is True


def test_docs_job_command_collects_and_passes_the_link_tests():
    problems = run_problems(REPO_ROOT)
    assert not problems, "\n".join(problems)


# Each way below gets past a weaker check; the tests confirm that this one
# reports it.


def _test_step(workflow: dict) -> dict:
    return workflow["jobs"]["docs_claims"]["steps"][-1]


def _append_to_run(text: str):
    def change(workflow: dict) -> None:
        step = _test_step(workflow)
        step["run"] = step["run"].rstrip("\n") + f" {text}\n"

    return change


def _set(*path: str | int, value: object):
    def change(workflow: dict) -> None:
        target = workflow
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return change


def _replace_in_run(old: str, new: str):
    def change(workflow: dict) -> None:
        step = _test_step(workflow)
        step["run"] = step["run"].replace(old, new)

    return change


def _earlier_step_appends(line: str):
    def change(workflow: dict) -> None:
        step = workflow["jobs"]["docs_claims"]["steps"][3]
        step["run"] += f"{line}\n"

    return change


def _insert_step(workflow: dict) -> None:
    steps = workflow["jobs"]["docs_claims"]["steps"]
    steps.insert(4, {"run": 'echo "PYTEST_ADDOPTS=-k none" >> "$GITHUB_ENV"'})


def _insert_action(workflow: dict) -> None:
    steps = workflow["jobs"]["docs_claims"]["steps"]
    steps.insert(
        2, {"uses": f"example/configure-pytest@{'0' * 40}", "with": {"addopts": "-k none"}}
    )


def _add_input(index: int, name: str, value: str):
    def change(workflow: dict) -> None:
        workflow["jobs"]["docs_claims"]["steps"][index]["with"][name] = value

    return change


def _change_classifier_step(workflow: dict) -> None:
    step = workflow["jobs"]["changes"]["steps"][4]
    rewrite = "sed -i 's/^run_docs_claims=true$/run_docs_claims=false/' \"$GITHUB_OUTPUT\""
    step["run"] = step["run"].replace("exit 0\n", f"{rewrite}\nexit 0\n")


def _report_base_as_head(workflow: dict) -> None:
    step = workflow["jobs"]["changes"]["steps"][2]
    step["run"] = step["run"].replace('echo "head=$head"', 'echo "head=$base"')


def _remove_trigger(workflow: dict) -> None:
    del workflow["on"]["pull_request"]


def _remove_job(workflow: dict) -> None:
    del workflow["jobs"]["docs_claims"]


_JOB = ("jobs", "docs_claims")
_STEP = (*_JOB, "steps", 4)
WORKFLOW_DEFEATS = {
    "or-true": _append_to_run("|| true"),
    "exit-0": _append_to_run("; exit 0"),
    "select-k": _append_to_run("-k 'not changelog'"),
    "select-m": _append_to_run("-m 'not oss'"),
    "deselect": _append_to_run(f"--deselect {LINK_TEST}"),
    "ignore": _append_to_run(f"--ignore {LINK_TEST}"),
    "no-cov": _append_to_run("--no-cov"),
    "extra-argument": _append_to_run("-x"),
    "path-left-out": _replace_in_run("tests/docs/ ", ""),
    "step-continue-on-error": _set(*_STEP, "continue-on-error", value="true"),
    "step-env": _set(*_STEP, "env", value={"PYTEST_ADDOPTS": "-k none"}),
    "step-shell": _set(*_STEP, "shell", value="bash --noprofile --norc {0} || true"),
    "step-working-directory": _set(*_STEP, "working-directory", value="docs"),
    "step-if": _set(*_STEP, "if", value="${{ false }}"),
    "job-env": _set(*_JOB, "env", value={"PYTEST_ADDOPTS": "-k none"}),
    "job-defaults": _set(*_JOB, "defaults", value={"run": {"working-directory": "docs"}}),
    "job-continue-on-error": _set(*_JOB, "continue-on-error", value="true"),
    "job-container": _set(*_JOB, "container", value={"image": "python:3.12", "env": {"X": "1"}}),
    "job-condition": _set(*_JOB, "if", value="${{ false }}"),
    "job-needs": _set(*_JOB, "needs", value="trust_baseline"),
    "job-strategy": _set(*_JOB, "strategy", value={"matrix": {"python": ["3.12"]}}),
    "workflow-env": _set("env", value={"PYTEST_ADDOPTS": "-k none"}),
    "workflow-defaults": _set("defaults", value={"run": {"shell": "bash {0} || true"}}),
    "no-pull-request-trigger": _remove_trigger,
    "earlier-step-writes-github-env": _earlier_step_appends(
        'echo "PYTEST_ADDOPTS=-k none" >> "$GITHUB_ENV"'
    ),
    "earlier-step-writes-github-path": _earlier_step_appends('echo "$PWD/bin" >> "$GITHUB_PATH"'),
    "added-step": _insert_step,
    "added-action": _insert_action,
    "checkout-input": _add_input(0, "path", "other"),
    "checkout-ref": _add_input(0, "ref", "main"),
    "setup-input": _add_input(1, "python-version", "3.8"),
    "setup-extra-input": _add_input(1, "allow-prereleases", "true"),
    "action-by-tag": _set(*_JOB, "steps", 0, "uses", value="actions/checkout@v4"),
    "selection-rewired": _set(
        "jobs",
        "changes",
        "outputs",
        "run_docs_claims",
        value="${{ steps.classify.outputs.run_javascript_sdk }}",
    ),
    "selection-forced-off": _set("jobs", "changes", "outputs", "run_docs_claims", value="false"),
    "classifier-output-rewritten": _change_classifier_step,
    "base-reported-as-head": _report_base_as_head,
    "head-output-is-base": _set(
        "jobs", "changes", "outputs", "head", value="${{ steps.range.outputs.base }}"
    ),
    "changes-job-env": _set("jobs", "changes", "env", value={"X": "1"}),
    "changes-checkout-input": _set(
        "jobs", "changes", "steps", 0, "with", "ref", value="${{ github.sha }}"
    ),
    "job-removed": _remove_job,
    "jobs-not-a-mapping": _set("jobs", value="docs_claims"),
}


@pytest.mark.parametrize("defeat", list(WORKFLOW_DEFEATS))
def test_each_way_past_the_docs_job_is_reported(defeat):
    workflow = load_workflow(WORKFLOW.read_text(encoding="utf-8"))
    WORKFLOW_DEFEATS[defeat](workflow)
    assert workflow_problems(workflow)


@pytest.mark.parametrize("workflow", [None, [], "jobs", {"name": "x"}])
def test_workflow_of_another_shape_is_reported(workflow):
    assert workflow_problems(workflow) == ["the workflow has no mapping of jobs"]


def test_repeated_key_is_refused():
    text = WORKFLOW.read_text(encoding="utf-8")
    step = "      - name: Run docs and headline-claim tests\n"
    assert text.count(step) == 1
    with pytest.raises(yaml.constructor.ConstructorError, match="repeated keys"):
        load_workflow(text.replace(step, step + "        run: echo skipped\n"))


_STUB = """import pytest


@pytest.mark.parametrize(
    "target",
    ["CONTRIBUTING.md#submitting-changes", "AGENTS.md#changelog-entries"],
    ids=["CONTRIBUTING.md#submitting-changes", "AGENTS.md#changelog-entries"],
)
def test_changelog_guidance_link_opens_its_heading(target):
    pass


def test_every_same_repository_link_in_the_template_resolves():
    pass
"""


def _stub_repo(root: Path) -> Path:
    (root / "tests" / "docs").mkdir(parents=True)
    (root / "tests" / "benchmarks").mkdir()
    (root / LINK_TEST).write_text(_STUB, encoding="utf-8")
    (root / "tests" / "benchmarks" / "test_headline_claim.py").write_text(
        "def test_claim():\n    pass\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    return root


_DESELECT_HOOK = (
    "def pytest_collection_modifyitems(config, items):\n"
    "    items[:] = [item for item in items if 'changelog' not in item.nodeid]\n"
)
_SKIP_HOOK = (
    "import pytest\n\n\n"
    "def pytest_collection_modifyitems(config, items):\n"
    "    for item in items:\n"
    "        item.add_marker(pytest.mark.skip)\n"
)
CONFIG_DEFEATS = {
    "conftest-deselects": ({"tests/docs/conftest.py": _DESELECT_HOOK}, {}),
    "conftest-skips": ({"tests/conftest.py": _SKIP_HOOK}, {}),
    "conftest-ignores-the-file": (
        {"tests/docs/conftest.py": "collect_ignore = ['test_pr_template_changelog_links.py']\n"},
        {},
    ),
    "pytest-ini-addopts": ({"pytest.ini": "[pytest]\naddopts = -k 'not changelog'\n"}, {}),
    "hidden-pytest-ini-addopts": ({".pytest.ini": "[pytest]\naddopts = -k 'not changelog'\n"}, {}),
    "root-conftest-deselects": ({"conftest.py": _DESELECT_HOOK}, {}),
    "pyproject-addopts": (
        {"pyproject.toml": f'[tool.pytest.ini_options]\naddopts = "--deselect {LINK_TEST}"\n'},
        {},
    ),
    "pyproject-python-files": (
        {"pyproject.toml": '[tool.pytest.ini_options]\npython_files = ["check_*.py"]\n'},
        {},
    ),
    "pyproject-python-functions": (
        {"pyproject.toml": '[tool.pytest.ini_options]\npython_functions = ["check_*"]\n'},
        {},
    ),
    "pytest-addopts-variable": ({}, {"PYTEST_ADDOPTS": "-k 'not changelog'"}),
}


def _stub_environment(**variables: str) -> dict[str, str]:
    # The stub needs no plugins, and loading none keeps each run short.
    environment = {**os.environ, "PYTEST_ADDOPTS": "", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    return {**environment, **variables}


def test_stub_repository_passes_the_run_check(tmp_path):
    assert run_problems(_stub_repo(tmp_path), _stub_environment()) == []


@pytest.mark.parametrize("defeat", list(CONFIG_DEFEATS))
def test_each_way_to_drop_the_link_tests_is_reported(tmp_path, defeat):
    root = _stub_repo(tmp_path)
    files, variables = CONFIG_DEFEATS[defeat]
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    assert run_problems(root, _stub_environment(**variables))
