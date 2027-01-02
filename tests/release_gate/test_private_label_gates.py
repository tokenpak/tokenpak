"""The gates that use the private term list cannot be skipped or lose the list unseen.

``test_private_label_checks.py`` runs the scripts of these steps. This file checks what is
around them: the events, the settings of the workflow, the job and the step, and the steps
before. Each way to weaken a gate in this manner has a case here.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

from tests.ci._steps import NO_OUTPUTS

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
LIST = {"PRIVATE_TERMS": "${{ secrets.PRIVATE_TERMS }}"}
MAIN = {"branches": ["main"]}
BOTH = {"branches": ["main", "develop"]}
SUMS = {"SUMS": "${{ needs.build.outputs.sha256sums }}"}

# Each job with such a gate and the names of its gates, in this order.
GATES = {
    ("ci.yml", "cli-docs-check"): ["Check CLI docs are current"],
    ("ci.yml", "docs-audit"): ["Run doc audit script"],
    ("ci.yml", "lint"): ["Lint and format with pinned Ruff"],
    ("ci.yml", "lint-imports"): ["Run architecture-layering gate (blocking)"],
    ("forbidden-impl-vocab-check.yml", "forbidden-impl-vocab"): [
        "Scan changed files for forbidden compound forms"
    ],
    ("gate-inventory-check.yml", "gate-inventory"): ["Verify manifest coverage and checksums"],
    ("identity-language-check.yml", "identity-language"): [
        "Scan for forbidden identity / language"
    ],
    ("identity-language-check.yml", "branch-name-identity"): [
        "Scan PR head / base branch names for forbidden identifiers"
    ],
    ("license-check.yml", "license-policy"): ["Scan changed files"],
    ("public-baseline-scan.yml", "public-baseline"): ["Full tracked-tree public-safety scan"],
    ("public-layout-check.yml", "layout"): ["Forbidden top-level paths"],
    ("release-rehearsal.yml", "release-gate-snapshots"): [
        "api-snapshot-check (Std 30 §7 R7)",
        "workflow-steps-check (Std 30 §13.3 R11)",
        "taxonomy-check (Std 30 §5 R5)",
    ],
    ("release-rehearsal.yml", "leak-scan"): ["Scan shipped artifact for public-leak patterns"],
    ("release-rehearsal.yml", "build-artifacts"): [
        "Sdist / wheel purity (Std 30 §13.1 R9)",
        "Scan the release files",
        "Check the archives against their guides and the last public wheel",
    ],
    ("release.yml", "release-gate-snapshots"): [
        "api-snapshot-check (Std 30 §7 R7)",
        "workflow-steps-check (Std 30 §13.3 R11)",
        "taxonomy-check (Std 30 §5 R5)",
    ],
    ("release.yml", "leak-scan"): ["Scan shipped artifact for public-leak patterns"],
    ("release.yml", "build"): [
        "Assert sdist / wheel content purity (Std 30 §13.1 R9)",
        "Scan the release files",
    ],
    ("release.yml", "docs-gate"): [
        "Check the archives against their guides and the last public wheel"
    ],
    ("secret-scan.yml", "gitleaks"): ["Mask private terms in the secret scan report"],
    ("repo-hygiene.yml", "hygiene"): [
        "Check for internal filenames",
        "Check for hardcoded internal IPs",
        "Check for internal hostnames",
        "Check for apex-host schema $id URLs",
    ],
    ("risk-selected-ci.yml", "changes"): ["Display selection summary"],
    ("risk-selected-ci.yml", "trust_baseline"): [
        "Structural identity, layout, and repository hygiene",
        "Always-on release trust gates",
        "Enforcing changed-file public-safety scan",
        "Full-tree public baseline scan",
        "License declaration policy",
        "Mask private terms in the secret scan report",
    ],
    ("risk-selected-ci.yml", "packaging_dependencies"): [
        "Verify artifact contents and slim install"
    ],
    ("risk-selected-ci.yml", "migration_storage"): ["Run migration guards"],
    ("risk-selected-ci.yml", "pricing_billing"): ["Run release trust baseline"],
    ("risk-selected-ci.yml", "docs_claims"): ["Build documentation strictly"],
    ("risk-selected-ci.yml", "javascript_sdk"): ["Verify committed build matches a fresh build"],
    ("risk-selected-ci.yml", "workflow_release"): [
        "Validate workflow syntax and action pins",
        "Verify workflow inventory",
        "Run release checks on the workflow change",
    ],
}
EVENTS = {
    "forbidden-impl-vocab-check.yml": {"pull_request": MAIN},
    "gate-inventory-check.yml": {"pull_request": {"paths": [".github/**"]}},
    "identity-language-check.yml": {"pull_request": MAIN, "push": MAIN},
    "license-check.yml": {"pull_request": MAIN, "push": MAIN},
    "public-baseline-scan.yml": {"schedule": [{"cron": "37 8 * * *"}], "workflow_dispatch": ""},
    "public-layout-check.yml": {"pull_request": MAIN, "push": MAIN},
    "release.yml": {"workflow_dispatch": "", "push": {"tags": ["v*"]}},
    "repo-hygiene.yml": {"pull_request": BOTH, "push": BOTH},
    "secret-scan.yml": {"pull_request": BOTH, "push": BOTH},
}
TAG = "${{ github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') }}"
STABLE = TAG.removesuffix(" }}") + "".join(
    f" && !contains(github.ref, '{word}')" for word in ("rc", "alpha", "beta")
)
SNAPSHOT = {"env": {"TOKENPAK_SNAPSHOT_GEN": "1"}}
# A setting that can skip a job or change its commands. All other jobs have none.
JOB_SETTINGS = {
    ("release-rehearsal.yml", "release-gate-snapshots"): SNAPSHOT,
    ("release.yml", "release-gate-snapshots"): SNAPSHOT,
    ("release.yml", "build"): {"if": TAG},
    ("release.yml", "docs-gate"): {"if": STABLE + " }}"},
    ("risk-selected-ci.yml", "trust_baseline"): {"if": "${{ always() }}"},
    **{
        ("risk-selected-ci.yml", job): {
            "if": f"${{{{ always() && needs.changes.outputs.run_{job} == 'true' }}}}"
        }
        for job in (
            "packaging_dependencies",
            "migration_storage",
            "pricing_billing",
            "docs_claims",
            "workflow_release",
        )
    },
    ("risk-selected-ci.yml", "javascript_sdk"): {
        "if": "${{ always() && needs.changes.outputs.run_javascript_sdk == 'true' }}",
        "defaults": {"run": {"working-directory": "${{ matrix.package-directory }}"}},
        "strategy": {
            "fail-fast": "false",
            "matrix": {
                "include": [
                    {
                        "package-name": name,
                        "package-directory": folder,
                        "lockfile": f"{folder}/package-lock.json",
                    }
                    for name, folder in (("sdk", "sdk"), ("tokenpak-js", "packages/tokenpak-js"))
                ]
            },
        },
    },
}
# Settings of a gate besides its name, its script and the list. These reports never blocked.
STEP_SETTINGS = {
    "Run doc audit script": {"continue-on-error": "true"},
    "Scan changed files for forbidden compound forms": {"continue-on-error": "true"},
    "Full tracked-tree public-safety scan": {"continue-on-error": "true"},
    "Verify committed build matches a fresh build": {
        "if": "${{ matrix.package-directory == 'sdk' }}"
    },
    "Display selection summary": {"if": f"always() && {NO_OUTPUTS}"},
    "Mask private terms in the secret scan report": {"if": f"always() && {NO_OUTPUTS}"},
    "Validate workflow syntax and action pins": {"shell": "bash"},
    "Verify workflow inventory": {"shell": "bash"},
}
STEP_ENV = {
    "Scan changed files for forbidden compound forms": {
        "GITHUB_BASE_REF": "${{ github.event.pull_request.base.ref }}"
    },
}
# What the steps before a gate can have. The commit ids are those of the event.
ACTIONS = {
    "actions/checkout": {
        "fetch-depth": {"0"},
        "persist-credentials": {"false"},
        "ref": {
            "${{ github.sha }}",
            "${{ needs.changes.outputs.head }}",
            "${{ needs.changes.outputs.head || github.sha }}",
            "${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha"
            " || github.sha }}",
        },
    },
    "actions/setup-python": {"python-version": {"3.11", "3.12"}, "cache": {"pip"}},
    "actions/setup-node": {
        "node-version": {"22.18.0"},
        "cache": {"npm"},
        "cache-dependency-path": {"${{ matrix.lockfile }}"},
    },
    "actions/setup-go": {"go-version": {"1.25.x"}, "cache": {"false"}},
    "actions/download-artifact": {"name": {"dist", "checksums"}, "path": {"dist/", "."}},
}
BEFORE_SETTINGS = {
    "Remove committed build before rebuilding": {"if": "${{ matrix.package-directory == 'sdk' }}"},
    "Resolve exact comparison range": {"shell": "bash"},
    "Scan incoming commits for secrets": {
        "env": {"PR_RULES_REF": "refs/remotes/origin/${{ github.base_ref }}"}
    },
    "Name the changes of the rules and exceptions": {"if": "github.event_name == 'pull_request'"},
    "Classify changed surfaces": {"shell": "bash"},
    "Detect uv.lock changes": {
        "shell": "bash",
        "env": {
            "BASE": "${{ steps.range.outputs.base }}",
            "HEAD": "${{ steps.range.outputs.head }}",
        },
    },
    "Compare the files with the digests of the build": {"env": SUMS},
}
EPOCH = 'echo "SOURCE_DATE_EPOCH=$(git log -1 --format=%ct HEAD)" >> "$GITHUB_ENV"'


def _load() -> dict[str, dict]:
    # BaseLoader keeps the key `on` and each value as it is written.
    return {
        name: yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for name in {name for name, _ in GATES}
    }


WORKFLOW_FILES = _load()


def _rest(settings: dict, *known: str) -> dict:
    return {key: value for key, value in settings.items() if key not in known}


def _check_step_before(step: dict) -> None:
    if "uses" in step:
        action, _, commit = step["uses"].partition("@")
        assert action in ACTIONS and re.fullmatch(r"[0-9a-f]{40}", commit), step
        assert _rest(step, "name", "uses", "with") == {}
        for key, value in step.get("with", {}).items():
            assert value in ACTIONS[action].get(key, ()), (action, key)
        return
    name = step["name"]
    if name == "Install gitleaks":
        assert set(step["env"]) == {"GITLEAKS_VERSION", "GITLEAKS_SHA256"}
        assert _rest(step, "name", "run", "env") == {}
        return
    assert _rest(step, "name", "run", "id") == BEFORE_SETTINGS.get(name, {}), name
    # A later step gets what an earlier one writes there.
    assert "GITHUB_PATH" not in step["run"], name
    assert "GITHUB_ENV" not in step["run"] or step["run"] == EPOCH, name


def check_gates(workflows: dict[str, dict]) -> None:
    for name, events in EVENTS.items():
        assert workflows[name]["on"] == events, name
    # Nobody can start the workflows of a release from a fork, so these need the list.
    assert set(workflows["release-rehearsal.yml"]["on"]) == {"workflow_dispatch", "schedule"}
    ci, risk = workflows["ci.yml"]["on"], workflows["risk-selected-ci.yml"]["on"]
    for event in ("pull_request", "push"):
        assert risk[event] == BOTH
        assert _rest(ci[event], "paths") == BOTH
        assert {"tokenpak/**", "tests/**", "docs/cli-reference.md"} <= set(ci[event]["paths"])
    for workflow in workflows.values():
        assert set(workflow) <= {"name", "on", "concurrency", "permissions", "jobs"}
    for (name, job_id), gates in GATES.items():
        job = workflows[name]["jobs"][job_id]
        assert job["runs-on"] == "ubuntu-latest"
        known = ("name", "runs-on", "needs", "timeout-minutes", "permissions", "outputs", "steps")
        assert _rest(job, *known) == JOB_SETTINGS.get((name, job_id), {}), job_id
        found = [step for step in job["steps"] if "PRIVATE_TERMS" in step.get("env", {})]
        assert [step["name"] for step in found] == gates
        for step in job["steps"][: job["steps"].index(found[-1])]:
            if step not in found:
                _check_step_before(step)
        for step in found:
            assert step["env"] == {**LIST, **STEP_ENV.get(step["name"], {})}, step["name"]
            assert _rest(step, "name", "run", "env") == STEP_SETTINGS.get(step["name"], {})


def test_the_gates_have_the_expected_settings() -> None:
    check_gates(WORKFLOW_FILES)


def _step(**settings):
    return lambda workflow, job, steps, index: steps[index].update(settings)


def _job(**settings):
    return lambda workflow, job, steps, index: job.update(settings)


def _workflow(**settings):
    return lambda workflow, job, steps, index: workflow.update(settings)


def _before(step: dict):
    return lambda workflow, job, steps, index: steps.insert(index, step)


def _without_events(workflow, job, steps, index) -> None:
    workflow["on"] = {"workflow_dispatch": ""}


def _other_paths(workflow, job, steps, index) -> None:
    workflow["on"] = {**workflow["on"], "pull_request": {**MAIN, "paths-ignore": ["docs/**"]}}


def _one_more_variable(workflow, job, steps, index) -> None:
    steps[index]["env"]["PRIVATE_TERMS_FILE"] = "/dev/null"


WAYS = {
    "left out": lambda workflow, job, steps, index: steps.pop(index),
    "without the list": lambda workflow, job, steps, index: steps[index].pop("env"),
    "an empty list": _step(env={"PRIVATE_TERMS": ""}),
    "another secret": _step(env={"PRIVATE_TERMS": "${{ secrets.OTHER }}"}),
    "one more variable": _one_more_variable,
    "never runs": _step(**{"if": "false"}),
    "may fail": _step(**{"continue-on-error": "yes"}),
    "other shell": _step(shell="bash {0} || true"),
    "other folder": _step(**{"working-directory": "docs"}),
    "the job never runs": _job(**{"if": "false"}),
    "the job may fail": _job(**{"continue-on-error": "true"}),
    "variables of the job": _job(env={"PRIVATE_TERMS": "x"}),
    "defaults of the job": _job(defaults={"run": {"shell": "sh"}}),
    "another computer": _job(**{"runs-on": "self-hosted"}),
    "a container": _job(container="example"),
    "no rows": _job(strategy={"matrix": {"include": []}}),
    "variables of the workflow": _workflow(env={"PYTHONPATH": "/tmp"}),
    "defaults of the workflow": _workflow(defaults={"run": {"shell": "sh"}}),
    "other events": _without_events,
    "some paths do not count": _other_paths,
    "a program before": _before({"name": "x", "run": 'echo /tmp >> "$GITHUB_PATH"'}),
    "a variable before": _before({"name": "x", "run": 'echo BASH_ENV=x >> "$GITHUB_ENV"'}),
    "another action before": _before({"uses": f"a/b@{'0' * 40}"}),
    "a moving action before": _before({"uses": "actions/checkout@v7"}),
    "another commit": _before(
        {"uses": f"actions/checkout@{'0' * 40}", "with": {"ref": "refs/heads/main"}}
    ),
    "another repository": _before(
        {"uses": f"actions/checkout@{'0' * 40}", "with": {"repository": "a/b"}}
    ),
}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("gate", GATES, ids=" ".join)
def test_a_way_round_a_gate_is_found(gate, way) -> None:
    name, job_id = gate
    workflows = {**WORKFLOW_FILES, name: copy.deepcopy(WORKFLOW_FILES[name])}
    job = workflows[name]["jobs"][job_id]
    index = [step.get("name") for step in job["steps"]].index(GATES[gate][-1])
    WAYS[way](workflows[name], job, job["steps"], index)
    assert workflows != WORKFLOW_FILES
    with pytest.raises((AssertionError, KeyError, ValueError)):
        check_gates(workflows)
