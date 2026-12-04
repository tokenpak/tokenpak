"""Footer links in the benchmark PR comment reach the files on GitHub.

GitHub resolves a root-relative link in a PR comment against https://github.com/
instead of the repository, so the footer must carry full file URLs. Each test
runs ``scripts/benchmark_comment.py`` the way ``.github/workflows/benchmarks.yml``
does and reads the links from its standard output.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "benchmark_comment.py"
WORKFLOW_PATH = ".github/workflows/benchmarks.yml"
THRESHOLDS_PATH = "scripts/check_benchmark_thresholds.py"

HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
MERGE_SHA = "89abcdef0123456789abcdef0123456789abcdef"
SHA256 = "fedcba9876543210" * 4
DEFAULT_BASE = "https://github.com/tokenpak/tokenpak/blob/main"
PR_HEAD_BASE = f"https://github.com/tokenpak/tokenpak/blob/{HEAD_SHA}"
MERGE_BASE = f"https://github.com/tokenpak/tokenpak/blob/{MERGE_SHA}"


def _write_benchmarks(path: Path, large_p95_seconds: float) -> Path:
    def entry(cls: str, name: str, seconds: float) -> dict:
        return {
            "name": name,
            "fullname": f"tests/benchmarks/test_compile_performance.py::{cls}::{name}",
            "stats": {"data": [seconds] * 50, "median": seconds},
        }

    benchmarks = [
        entry("TestSmallPackBenchmark", "test_small_pack_p50_under_20ms", 0.00002),
        entry("TestSmallPackBenchmark", "test_small_pack_p95_under_30ms", 0.00002),
        entry("TestMediumPackBenchmark", "test_medium_pack_p50_under_30ms", 0.0001),
        entry("TestMediumPackBenchmark", "test_medium_pack_p95_under_50ms", 0.0001),
        entry("TestLargePackBenchmark", "test_large_pack_p50_under_50ms", 0.0002),
        entry("TestLargePackBenchmark", "test_large_pack_p95_under_100ms", large_p95_seconds),
    ]
    path.write_text(json.dumps({"benchmarks": benchmarks}), encoding="utf-8")
    return path


def _run_comment(tmp_path: Path, github_env: dict, large_p95_seconds: float = 0.0002) -> str:
    bench = _write_benchmarks(tmp_path / "benchmark.json", large_p95_seconds)
    baseline = _write_benchmarks(tmp_path / "baseline.json", 0.0002)
    # Drop the GITHUB_* values of the CI run that executes this test.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    env.update(github_env, PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(bench), "--compare", str(baseline)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "](/" not in result.stdout
    return result.stdout


def _links(comment: str) -> list[str]:
    return re.findall(r"\]\(([^)\s]+)\)", comment)


def _event(tmp_path: Path, payload: object) -> str:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _actions_env(event_path: str | None = None, **overrides: str) -> dict:
    env = {
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "tokenpak/tokenpak",
        "GITHUB_SHA": MERGE_SHA,
    }
    if event_path is not None:
        env["GITHUB_EVENT_PATH"] = event_path
    env.update(overrides)
    return env


@pytest.mark.parametrize(
    ("large_p95_seconds", "heading"),
    [(0.0002, "All thresholds passed"), (0.2, "REGRESSION DETECTED")],
)
def test_pull_request_comment_links_both_files_at_pr_head(tmp_path, large_p95_seconds, heading):
    event = _event(tmp_path, {"pull_request": {"number": 545, "head": {"sha": HEAD_SHA}}})

    comment = _run_comment(tmp_path, _actions_env(event), large_p95_seconds)

    assert heading in comment
    assert (
        f"[TokenPak benchmark CI](https://github.com/tokenpak/tokenpak/blob/{HEAD_SHA}"
        "/.github/workflows/benchmarks.yml)"
    ) in comment
    assert (
        "[`scripts/check_benchmark_thresholds.py`]"
        f"(https://github.com/tokenpak/tokenpak/blob/{HEAD_SHA}"
        "/scripts/check_benchmark_thresholds.py)"
    ) in comment
    assert _links(comment) == [
        f"{PR_HEAD_BASE}/{WORKFLOW_PATH}",
        f"{PR_HEAD_BASE}/{THRESHOLDS_PATH}",
    ]


def test_local_run_links_default_branch_of_canonical_repo(tmp_path):
    comment = _run_comment(tmp_path, {})

    assert _links(comment) == [
        f"{DEFAULT_BASE}/{WORKFLOW_PATH}",
        f"{DEFAULT_BASE}/{THRESHOLDS_PATH}",
    ]


def test_linked_paths_exist_in_repository():
    assert (REPO_ROOT / WORKFLOW_PATH).is_file()
    assert (REPO_ROOT / THRESHOLDS_PATH).is_file()


def test_run_without_pull_request_payload_links_github_sha(tmp_path):
    event = _event(tmp_path, {"inputs": {}, "ref": "refs/heads/main"})

    comment = _run_comment(tmp_path, _actions_env(event))

    assert _links(comment) == [f"{MERGE_BASE}/{WORKFLOW_PATH}", f"{MERGE_BASE}/{THRESHOLDS_PATH}"]


@pytest.mark.parametrize(
    "raw_event",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b"null",
        b'"pull_request"',
        b'{"pull_request": null}',
        b'{"pull_request": []}',
        b'{"pull_request": {}}',
        b'{"pull_request": {"head": null}}',
        b'{"pull_request": {"head": {}}}',
        b'{"pull_request": {"head": {"sha": null}}}',
        b'{"pull_request": {"head": {"sha": ""}}}',
        b'{"pull_request": {"head": {"sha": 123}}}',
        b'{"pull_request": {"head": {"sha": true}}}',
        b'{"pull_request": {"head": {"sha": "main"}}}',
        b'{"pull_request": {"head": {"sha": "0123456789abcdef"}}}',
        b'{"pull_request": {"head": {"sha": "0123456789ABCDEF0123456789ABCDEF01234567"}}}',
        b'{"pull_request": {"head": {"sha": "0123456789abcdef0123456789abcdef01234567)[x](/y"}}}',
        b'{"pull_request": {"head": {"sha": "0123456789abcdef0123456789abcdef01234567\\n"}}}',
        b'{"pull_request": {"head": {"sha": "0123456789abcdef0123456789abcdef012345678"}}}',
        b'{"pull_request": "0123456789abcdef0123456789abcdef01234567"}',
        b'{"pull_request": {"head": []}}',
        b'{"pull_request": {"head": "0123456789abcdef0123456789abcdef01234567"}}',
        b'{"pull_request": {"head": {"sha": []}}}',
        b'{"pull_request": {"head": {"sha": {}}}}',
        b'{"pull_request": {"head": {"sha": ["0123456789abcdef0123456789abcdef01234567"]}}}',
        b'{"pull_request": {"head": {"sha": NaN}}}',
        b'{"pull_request": {"head": {"sha": Infinity}}}',
        b'{"pull_request": {"head": {"sha": -1}}}',
        b'{"pull_request": {"head": {"sha": 1.5}}}',
        b'{"pull_request": {"head": {"sha": 1' + b"0" * 400 + b"}}}",
        b'{"pull_request": {"head": {"sha": 1' + b"0" * 5000 + b"}}}",
    ],
)
def test_unusable_event_payload_falls_back_to_github_sha(tmp_path, raw_event):
    event = tmp_path / "event.json"
    event.write_bytes(raw_event)

    comment = _run_comment(tmp_path, _actions_env(str(event)))

    assert _links(comment) == [f"{MERGE_BASE}/{WORKFLOW_PATH}", f"{MERGE_BASE}/{THRESHOLDS_PATH}"]


@pytest.mark.parametrize("event_path", ["", "missing.json", "."])
def test_unreadable_event_path_falls_back_to_github_sha(tmp_path, event_path):
    path = str(tmp_path / event_path) if event_path else ""

    comment = _run_comment(tmp_path, _actions_env(path))

    assert _links(comment) == [f"{MERGE_BASE}/{WORKFLOW_PATH}", f"{MERGE_BASE}/{THRESHOLDS_PATH}"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"GITHUB_REPOSITORY": ""},
        {"GITHUB_REPOSITORY": "tokenpak"},
        {"GITHUB_REPOSITORY": "tokenpak/tokenpak/extra"},
        {"GITHUB_REPOSITORY": "tokenpak/.."},
        {"GITHUB_REPOSITORY": "tokenpak/."},
        {"GITHUB_REPOSITORY": "../tokenpak"},
        {"GITHUB_REPOSITORY": "tok.enpak/tokenpak"},
        {"GITHUB_REPOSITORY": "tokenpak/tokenpak)"},
        {"GITHUB_REPOSITORY": "tokenpak/tok enpak"},
        {"GITHUB_REPOSITORY": "tokenpak/tokenpak?x=1"},
        {"GITHUB_SHA": ""},
        {"GITHUB_SHA": "refs/pull/545/merge"},
        {"GITHUB_SHA": "main"},
        {"GITHUB_SERVER_URL": "github.com"},
        {"GITHUB_SERVER_URL": "ftp://github.com"},
        {"GITHUB_SERVER_URL": "javascript:alert(1)"},
        {"GITHUB_SERVER_URL": "https://github.com/tokenpak"},
        {"GITHUB_SERVER_URL": "https://github.com)"},
        {"GITHUB_SERVER_URL": "https://"},
    ],
)
def test_unusable_server_repository_or_commit_links_default_branch(tmp_path, overrides):
    comment = _run_comment(tmp_path, _actions_env(**overrides))

    assert _links(comment) == [
        f"{DEFAULT_BASE}/{WORKFLOW_PATH}",
        f"{DEFAULT_BASE}/{THRESHOLDS_PATH}",
    ]


def test_pr_head_without_repository_links_default_branch(tmp_path):
    event = _event(tmp_path, {"pull_request": {"head": {"sha": HEAD_SHA}}})
    env = _actions_env(event)
    del env["GITHUB_REPOSITORY"]

    comment = _run_comment(tmp_path, env)

    assert _links(comment) == [
        f"{DEFAULT_BASE}/{WORKFLOW_PATH}",
        f"{DEFAULT_BASE}/{THRESHOLDS_PATH}",
    ]


@pytest.mark.parametrize(
    ("server_url", "expected_server"),
    [
        (None, "https://github.com"),
        ("", "https://github.com"),
        ("https://github.com/", "https://github.com"),
        ("https://github.example.com", "https://github.example.com"),
        ("http://localhost:8080", "http://localhost:8080"),
    ],
)
def test_server_url_comes_from_actions(tmp_path, server_url, expected_server):
    event = _event(tmp_path, {"pull_request": {"head": {"sha": HEAD_SHA}}})
    env = _actions_env(event)
    if server_url is None:
        del env["GITHUB_SERVER_URL"]
    else:
        env["GITHUB_SERVER_URL"] = server_url

    comment = _run_comment(tmp_path, env)

    base = f"{expected_server}/tokenpak/tokenpak/blob/{HEAD_SHA}"
    assert _links(comment) == [f"{base}/{WORKFLOW_PATH}", f"{base}/{THRESHOLDS_PATH}"]


def test_sha256_pr_head_is_linked(tmp_path):
    event = _event(tmp_path, {"pull_request": {"head": {"sha": SHA256}}})

    comment = _run_comment(tmp_path, _actions_env(event))

    base = f"https://github.com/tokenpak/tokenpak/blob/{SHA256}"
    assert _links(comment) == [f"{base}/{WORKFLOW_PATH}", f"{base}/{THRESHOLDS_PATH}"]


def test_sha256_github_sha_is_linked_without_pull_request(tmp_path):
    comment = _run_comment(tmp_path, _actions_env(GITHUB_SHA=SHA256))

    base = f"https://github.com/tokenpak/tokenpak/blob/{SHA256}"
    assert _links(comment) == [f"{base}/{WORKFLOW_PATH}", f"{base}/{THRESHOLDS_PATH}"]


@pytest.mark.parametrize("repository", ["some-org/repo_name.v2", "Org-1/a"])
def test_owner_and_name_repository_is_linked(tmp_path, repository):
    event = _event(tmp_path, {"pull_request": {"head": {"sha": HEAD_SHA}}})

    comment = _run_comment(tmp_path, _actions_env(event, GITHUB_REPOSITORY=repository))

    base = f"https://github.com/{repository}/blob/{HEAD_SHA}"
    assert _links(comment) == [f"{base}/{WORKFLOW_PATH}", f"{base}/{THRESHOLDS_PATH}"]
