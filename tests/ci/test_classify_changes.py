"""Deterministic fixtures for changed-surface CI classification."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.classify_changes import (
    CATEGORY_NAMES,
    JOB_NAMES,
    ChangedPath,
    categories_for_path,
    classify_changes,
    conservative_error_summary,
    github_outputs,
    main,
    parse_name_status,
)


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("tokenpak/proxy/server.py", "python_proxy"),
        ("pyproject.toml", "packaging_dependencies"),
        ("tokenpak/telemetry/storage/migrations/001.py", "migration_storage"),
        ("tokenpak/proxy/spend_guard/policy.py", "pricing_billing"),
        ("README.md", "docs_claims"),
        ("sdk/src/index.ts", "javascript_sdk"),
        ("packages/tokenpak-js/src/index.ts", "javascript_sdk"),
        (".github/workflows/ci.yml", "workflow_release"),
        (".github/gate-inventory/ci.yml.sha256", "workflow_release"),
        (".github/gate-inventory/ci.yaml.sha256", "workflow_release"),
        ("scripts/ci/classify_changes.py", "workflow_release"),
        ("tests/ci/test_classify_changes.py", "workflow_release"),
        ("tests/telemetry/test_storage.py", "migration_storage"),
        ("tests/cost/test_spend.py", "pricing_billing"),
    ],
)
def test_each_required_category_is_classified(path: str, category: str) -> None:
    assert category in categories_for_path(path)


def test_isolated_docs_change_selects_only_docs_job() -> None:
    summary = classify_changes([ChangedPath("M", "docs/usage.md")])

    assert summary["categories"]["docs_claims"] is True
    assert summary["signals"]["full_conservative"] is False
    assert summary["selections"]["docs_claims"] is True
    assert sum(summary["selections"].values()) == 1


def test_isolated_tokenpak_js_change_selects_javascript_without_unknown() -> None:
    summary = classify_changes([ChangedPath("M", "packages/tokenpak-js/src/index.ts")])

    assert summary["categories"]["javascript_sdk"] is True
    assert summary["categories"]["unknown"] is False
    assert summary["selections"]["javascript_sdk"] is True
    assert sum(summary["selections"].values()) == 1


def test_shared_core_change_is_full_conservative() -> None:
    summary = classify_changes([ChangedPath("M", "tokenpak/proxy/server.py")])

    assert summary["signals"]["shared_core"] is True
    assert summary["signals"]["full_conservative"] is True
    assert all(summary["selections"].values())


def test_combined_categories_are_multi_surface_and_full() -> None:
    summary = classify_changes(
        [
            ChangedPath("M", "docs/usage.md"),
            ChangedPath("M", "sdk/src/index.ts"),
        ]
    )

    assert summary["signals"]["multi_surface"] is True
    assert summary["signals"]["full_conservative"] is True


def test_explicit_full_conservative_keeps_a_real_delta_contract() -> None:
    summary = classify_changes(
        [ChangedPath("M", "docs/usage.md")],
        base="base-sha",
        head="head-sha",
        force_full_conservative=True,
    )

    assert summary["base"] == "base-sha"
    assert summary["head"] == "head-sha"
    assert summary["changes"]
    assert summary["reasons"] == ["forced_full_conservative"]
    assert summary["signals"]["full_conservative"] is True
    assert all(summary["selections"].values())


def test_rename_classifies_old_and_new_surfaces() -> None:
    summary = classify_changes(
        [ChangedPath("R100", "tokenpak/helpers/new_name.py", "sdk/src/old_name.ts")]
    )

    assert summary["categories"]["javascript_sdk"] is True
    assert summary["categories"]["python_proxy"] is True
    assert summary["signals"]["multi_surface"] is True


def test_deleted_file_keeps_its_surface_selection() -> None:
    summary = classify_changes([ChangedPath("D", "docs/retired.md")])

    assert summary["categories"]["docs_claims"] is True


def test_empty_diff_fails_conservative() -> None:
    summary = classify_changes([])

    assert summary["categories"]["unknown"] is True
    assert summary["signals"]["full_conservative"] is True
    assert all(summary["selections"][name] for name in JOB_NAMES)
    assert "empty_diff" in summary["reasons"]


def test_unknown_path_fails_conservative() -> None:
    summary = classify_changes([ChangedPath("A", "assets/product.bin")])

    assert summary["categories"]["unknown"] is True
    assert summary["unmatched_paths"] == ["assets/product.bin"]
    assert all(summary["selections"].values())


def test_large_diff_threshold_selects_full_coverage() -> None:
    summary = classify_changes(
        [ChangedPath("M", "docs/usage.md")],
        additions=400,
        deletions=100,
        large_diff_lines=500,
    )

    assert summary["signals"]["large_diff"] is True
    assert summary["signals"]["full_conservative"] is True


def test_classifier_error_selects_every_category_and_job() -> None:
    summary = conservative_error_summary("synthetic failure")

    assert summary["classifier_ok"] is False
    assert all(summary["categories"].values())
    assert all(summary["selections"].values())
    assert summary["error"] == "synthetic failure"


def test_name_status_parser_handles_modify_delete_and_rename() -> None:
    parsed = parse_name_status(
        b"M\0docs/usage.md\0D\0docs/old.md\0R100\0sdk/src/old.ts\0sdk/src/new.ts\0"
    )

    assert parsed == [
        ChangedPath("M", "docs/usage.md"),
        ChangedPath("D", "docs/old.md"),
        ChangedPath("R100", "sdk/src/new.ts", "sdk/src/old.ts"),
    ]


def test_github_outputs_are_strict_lowercase_booleans() -> None:
    outputs = github_outputs(classify_changes([ChangedPath("M", "docs/usage.md")]))

    assert set(outputs.values()) <= {"true", "false"}
    assert outputs["classifier_ok"] == "true"
    assert outputs["run_docs_claims"] == "true"
    assert outputs["run_full_python"] == "false"


def _git(repo, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _commit(repo, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=TokenPak",
            "-c",
            "user.email=hello@tokenpak.ai",
            "commit",
            "-q",
            "-m",
            message,
        ],
        cwd=repo,
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def test_cli_classifies_an_exact_git_range(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("baseline\n", encoding="utf-8")
    base = _commit(repo, "baseline")
    sdk = repo / "sdk" / "src"
    sdk.mkdir(parents=True)
    (sdk / "index.ts").write_text("export const ready = true;\n", encoding="utf-8")
    head = _commit(repo, "sdk change")
    output = tmp_path / "selection.json"
    github_output = tmp_path / "github-output.txt"
    monkeypatch.chdir(repo)

    assert (
        main(
            [
                "--base",
                base,
                "--head",
                head,
                "--output-json",
                str(output),
                "--github-output",
                str(github_output),
            ]
        )
        == 0
    )
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["base"] == base
    assert summary["head"] == head
    assert summary["categories"]["javascript_sdk"] is True
    assert "run_javascript_sdk=true" in github_output.read_text(encoding="utf-8")

    forced_output = tmp_path / "forced-selection.json"
    assert (
        main(
            [
                "--base",
                base,
                "--head",
                head,
                "--output-json",
                str(forced_output),
                "--force-full-conservative",
            ]
        )
        == 0
    )
    forced = json.loads(forced_output.read_text(encoding="utf-8"))
    assert forced["reasons"] == ["forced_full_conservative"]
    assert all(forced["selections"].values())


def test_cli_git_error_fails_visible_and_conservative(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    output = tmp_path / "selection.json"
    monkeypatch.chdir(repo)

    assert (
        main(["--base", "missing-base", "--head", "missing-head", "--output-json", str(output)])
        == 2
    )
    summary = json.loads(output.read_text(encoding="utf-8"))
    assert summary["classifier_ok"] is False
    assert summary["reasons"] == ["classifier_error"]
    assert all(summary["selections"].values())


@pytest.mark.parametrize(
    ("paths", "categories", "unmatched", "reasons"),
    [
        pytest.param(["AGENTS.md"], {"docs_claims"}, [], [], id="root-guidance"),
        pytest.param(
            ["AGENTS.md", "docs/usage.md"], {"docs_claims"}, [], [], id="guidance-and-docs"
        ),
        pytest.param(
            ["misc/AGENTS.md"],
            {"unknown"},
            ["misc/AGENTS.md"],
            ["unclassified_path", "unknown"],
            id="nested-guidance",
        ),
        pytest.param(
            ["AGENTS.md", "assets/product.bin"],
            {"docs_claims", "unknown"},
            ["assets/product.bin"],
            ["unclassified_path", "unknown"],
            id="guidance-and-unknown",
        ),
        pytest.param(
            ["AGENTS.md", "sdk/src/index.ts"],
            {"docs_claims", "javascript_sdk"},
            [],
            ["multi_surface"],
            id="guidance-and-sdk",
        ),
    ],
)
def test_cli_selects_jobs_for_guidance_changes(tmp_path, paths, categories, unmatched, reasons):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("baseline\n", encoding="utf-8")
    base = _commit(repo, "baseline")
    for path in paths:
        changed_file = repo / path
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.write_text(f"change {path}\n", encoding="utf-8")
    head = _commit(repo, "change")
    output = tmp_path / "selection.json"
    github_output = tmp_path / "github-output.txt"
    classifier = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "classify_changes.py"

    subprocess.run(
        [
            sys.executable,
            str(classifier),
            "--base",
            base,
            "--head",
            head,
            "--output-json",
            str(output),
            "--github-output",
            str(github_output),
        ],
        cwd=repo,
        check=True,
    )

    summary = json.loads(output.read_text(encoding="utf-8"))
    outputs = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
    full_conservative = bool(reasons)
    expected_jobs = {name: full_conservative or name == "docs_claims" for name in JOB_NAMES}
    assert summary["classifier_ok"] is True
    assert summary["categories"] == {name: name in categories for name in CATEGORY_NAMES}
    assert summary["unmatched_paths"] == unmatched
    assert summary["reasons"] == reasons
    assert summary["signals"]["full_conservative"] is full_conservative
    assert summary["selections"] == expected_jobs
    assert outputs["classifier_ok"] == "true"
    assert outputs["full_conservative"] == str(full_conservative).lower()
    assert {key: value for key, value in outputs.items() if key.startswith("run_")} == {
        f"run_{name}": str(selected).lower() for name, selected in expected_jobs.items()
    }


@pytest.mark.parametrize("package", ["sdk", "packages/tokenpak-js"])
@pytest.mark.parametrize(
    "relative",
    [
        "src/security.mts",
        "src/readme.cts",
        "src/claims.mts",
        "src/plain.mts",
        "src/security.ts",
        "src/README.md",
        "src/LICENSE",
        "src/data.bin",
        "src/nested/no-extension",
        "src/a.d.mts",
        "src/a.d.cts",
        "tests/a.cts",
        "tests/security.mts",
        "tests/readme.cts",
        "scripts/a.d.mts",
        "scripts/a.d.cts",
    ],
)
def test_sdk_compiler_inputs_select_sdk(package: str, relative: str) -> None:
    summary = classify_changes([ChangedPath("M", f"{package}/{relative}")])
    assert summary["categories"]["javascript_sdk"] is True
    assert summary["categories"]["unknown"] is False
    assert github_outputs(summary)["run_javascript_sdk"] == "true"


@pytest.mark.parametrize("package", ["sdk", "packages/tokenpak-js"])
@pytest.mark.parametrize("name", ["README.md", "LICENSE"])
def test_sdk_documentation_keeps_docs_only(package: str, name: str) -> None:
    summary = classify_changes([ChangedPath("M", f"{package}/{name}")])
    assert summary["categories"]["docs_claims"] is True
    assert summary["categories"]["javascript_sdk"] is False
    assert summary["signals"]["full_conservative"] is False
    assert sum(summary["selections"].values()) == 1


@pytest.mark.parametrize(
    "path", ["sdk/.npmignore", "packages/tokenpak-js/.npmignore", "other/src/security.mts"]
)
def test_sdk_selection_keeps_other_paths(path: str) -> None:
    summary = classify_changes([ChangedPath("M", path)])
    assert summary["categories"]["javascript_sdk"] is False
    if path.endswith(".npmignore"):
        assert summary["categories"]["unknown"] is True
        assert summary["signals"]["full_conservative"] is True
    else:
        assert summary["selections"]["docs_claims"] is True


def test_sdk_client_keeps_single_surface_summary() -> None:
    summary = classify_changes([ChangedPath("M", "sdk/src/client.ts")])
    assert {name for name, selected in summary["categories"].items() if selected} == {
        "javascript_sdk"
    }
    assert {name for name, selected in summary["selections"].items() if selected} == {
        "javascript_sdk"
    }
    assert summary["reasons"] == []


@pytest.mark.parametrize(
    "name",
    [
        "security.js.map",
        "security.d.ts.map",
        "claims.js.map",
        "README.md",
        "LICENSE",
        "NOTICE",
        "CHANGELOG.md",
        "nested/no-extension",
        "data.bin",
        "index.js",
    ],
)
@pytest.mark.parametrize("operation", ["add", "modify", "delete", "move-in", "move-out"])
@pytest.mark.parametrize("check", ["selection", "dispatch"])
def test_sdk_dist_git_changes_select_and_require_sdk(
    tmp_path, monkeypatch, name, operation, check
) -> None:
    from scripts.ci.verify_selected_jobs import verify_selected_jobs

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "README.md").write_text("baseline\n", encoding="utf-8")
    dist = repo / "sdk" / "dist" / name
    outside = repo / "docs" / name
    initial = outside if operation == "move-in" else dist
    if operation != "add":
        initial.parent.mkdir(parents=True, exist_ok=True)
        initial.write_text("original\n", encoding="utf-8")
    base = _commit(repo, "baseline")
    if operation in {"add", "modify"}:
        dist.parent.mkdir(parents=True, exist_ok=True)
        dist.write_text("changed\n", encoding="utf-8")
    elif operation == "delete":
        dist.unlink()
    else:
        destination = dist if operation == "move-in" else outside
        destination.parent.mkdir(parents=True, exist_ok=True)
        initial.rename(destination)
    head = _commit(repo, "dist change")
    output = tmp_path / "selection.json"
    github_output = tmp_path / "github-output.txt"
    monkeypatch.chdir(repo)
    assert (
        main(
            [
                "--base",
                base,
                "--head",
                head,
                "--output-json",
                str(output),
                "--github-output",
                str(github_output),
            ]
        )
        == 0
    )
    summary = json.loads(output.read_text(encoding="utf-8"))
    if operation.startswith("move"):
        assert summary["changes"][0]["status"].startswith("R")
    if check == "selection":
        assert "run_javascript_sdk=true" in github_output.read_text(encoding="utf-8")
        assert summary["categories"]["javascript_sdk"] is True
        return
    results = {
        job: "success" if selected else "skipped" for job, selected in summary["selections"].items()
    }
    arguments = dict(
        classifier_ok=True,
        full_conservative=summary["signals"]["full_conservative"],
        unknown=summary["categories"]["unknown"],
        changes_result="success",
        trust_baseline_result="success",
        selections=summary["selections"],
        results=results,
    )
    assert verify_selected_jobs(**arguments) == []
    results["javascript_sdk"] = "skipped"
    assert "selected job 'javascript_sdk' finished as 'skipped'" in verify_selected_jobs(
        **arguments
    )
