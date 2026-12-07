"""Adversarial evidence and execution contracts for the compile comparison gate."""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from scripts import compare_compile_benchmarks as gate

ROOT = Path(__file__).resolve().parents[2]
BASE = "a" * 40
HEAD = "b" * 40
PROFILE = {
    "image": "ubuntu24",
    "image_version": "20261201",
    "runner_os": "Linux",
    "runner_arch": "X64",
    "os": "Linux example",
    "python": "3.12.3",
    "cpu": {"model": "example"},
    "dependencies": [["pytest", "9.0.2"]],
    "settings": gate.SETTINGS,
    "harness": {"test_compile_performance.py": "hash"},
}
BAD = [None, True, False, "unknown", [], {}, -1, 0, float("nan"), float("inf"), 10**400]


def run_data(seconds=0.01):
    return {
        "benchmarks": [
            {
                "fullname": "test_compile_performance.py::" + name,
                "stats": {"mean": seconds, "data": [seconds] * 50},
            }
            for name in gate.CASES
        ]
    }


def saved_reference():
    return {
        "version": gate.VERSION,
        "status": "success",
        "sha": BASE,
        "profile": copy.deepcopy(PROFILE),
        "runs": [run_data() for _ in range(4)],
    }


def archived(document):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("reference.json", json.dumps(document))
    raw = stream.getvalue()
    return raw, {"digest": "sha256:" + gate.digest(raw), "head_sha": BASE}


def test_exact_base_and_verified_profile_can_be_reference():
    raw, metadata = archived(saved_reference())
    assert gate.reference(raw, metadata, BASE, PROFILE)["sha"] == BASE


@pytest.mark.parametrize("field", ["sha", "version", "status", "profile", "runs"])
@pytest.mark.parametrize("value", BAD)
def test_reference_refuses_invalid_or_missing_fields(field, value):
    doc = saved_reference()
    doc[field] = value
    raw, metadata = archived(doc)
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)
    del doc[field]
    raw, metadata = archived(doc)
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)


@pytest.mark.parametrize(
    "change",
    [
        "bytes",
        "digest",
        "base",
        "producer",
        "image",
        "cpu",
        "dependencies",
        "settings",
        "harness",
        "unknown-profile",
    ],
)
def test_reference_rejects_each_comparability_failure(change):
    doc, profile = saved_reference(), copy.deepcopy(PROFILE)
    if change in ("image", "cpu", "dependencies", "settings", "harness"):
        doc["profile"][change] = "different"
    if change == "unknown-profile":
        profile["image"] = doc["profile"]["image"] = None
    raw, metadata = archived(doc)
    if change == "bytes":
        raw += b"changed"
    if change == "digest":
        del metadata["digest"]
    if change == "producer":
        metadata["head_sha"] = HEAD
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, HEAD if change == "base" else BASE, profile)


@pytest.mark.parametrize("value", BAD + [[], {"benchmarks": []}])
def test_measurement_root_is_complete(value):
    with pytest.raises(gate.Invalid):
        gate.measurements(value)


@pytest.mark.parametrize("value", BAD)
@pytest.mark.parametrize(
    "field", ["benchmarks", "row", "fullname", "stats", "mean", "data", "sample"]
)
def test_malformed_measurement_fields(value, field):
    doc = run_data()
    row = doc["benchmarks"][0]
    if field == "benchmarks":
        doc[field] = value
    elif field == "row":
        doc["benchmarks"][0] = value
    elif field in ("fullname", "stats"):
        row[field] = value
    elif field == "sample":
        row["stats"]["data"][0] = value
    else:
        row["stats"][field] = value
    with pytest.raises(gate.Invalid):
        gate.measurements(doc)


@pytest.mark.parametrize(
    "change",
    [
        "missing-case",
        "duplicate",
        "unknown",
        "missing-mean",
        "missing-data",
        "short-data",
        "wrong-mean",
        "surrogate",
    ],
)
def test_incomplete_or_inconsistent_measurements(change):
    doc = run_data()
    row = doc["benchmarks"][0]
    if change == "missing-case":
        doc["benchmarks"].pop()
    elif change == "duplicate":
        doc["benchmarks"].append(row)
    elif change == "unknown":
        row["fullname"] += "_renamed"
    elif change == "surrogate":
        row["fullname"] = "\ud800"
    elif change.startswith("missing-"):
        del row["stats"][change.removeprefix("missing-")]
    elif change == "short-data":
        row["stats"]["data"].pop()
    else:
        row["stats"]["mean"] *= 2
    with pytest.raises(gate.Invalid):
        gate.measurements(doc)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"[" * 100000 + b"]" * 100000,
        b'{"a":' * 100000 + b"0" + b"}" * 100000,
        b"9" * 5000,
    ],
)
def test_json_reader_rejects_unreadable_documents(tmp_path, raw):
    path = tmp_path / "reference.json"
    path.write_bytes(raw)
    with pytest.raises(gate.Invalid):
        gate.read_json(path)


@pytest.mark.parametrize(
    "ratio,regression", [(1, False), (1.04, False), (1.05, False), (1.06, True)]
)
def test_mean_boundary(ratio, regression):
    result = gate.compare([run_data()] * 4, [run_data(0.01 * ratio)] * 4)
    assert bool(result["regressions"]) is regression


def test_absolute_p95_still_blocks_even_when_relative_comparison_passes():
    with pytest.raises(gate.Invalid, match="absolute p95"):
        gate.compare([run_data(0.03)] * 4, [run_data(0.03)] * 4)


@pytest.mark.parametrize(
    "value",
    [
        "A" * 40,
        "a" * 39,
        "a" * 41,
        "g" * 40,
        "a" * 40 + "\n",
        "０" * 40,
        " main",
        "\ud800" * 40,
        None,
        [],
        {},
        4,
        True,
    ],
)
def test_only_immutable_ascii_commit_ids(value):
    assert not gate.full_sha(value)
    assert gate.full_sha(BASE)


@pytest.fixture
def simulated_run(tmp_path, monkeypatch):
    calls = []
    repo = tmp_path / "repo"
    harness = repo / "tests/benchmarks"
    harness.mkdir(parents=True)
    for name in gate.HARNESS_FILES:
        (harness / name).write_text("# fixture\n")
    history, output = tmp_path / "history", tmp_path / "out"
    history.mkdir()
    monkeypatch.setattr(gate, "command", lambda *args, **kwargs: b"pytest==9.0.2\n")

    def prepare(repo, sha, root, harness, requirements, output):
        calls.append(("prepare", sha))
        return {
            "sha": sha,
            "source_harness": {"test": sha},
            "dependencies": [{"name": "pytest", "version": "9.0.2"}],
        }

    def measure(subject, label, output):
        calls.append(("measure", subject["sha"], label))
        return run_data()

    monkeypatch.setattr(gate, "prepare", prepare)
    monkeypatch.setattr(gate, "measure", measure)
    monkeypatch.setattr(gate, "profile_for", lambda *args: copy.deepcopy(PROFILE))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step-summary.md"))
    return repo, history, output, calls


@pytest.mark.parametrize(
    "history_kind",
    [
        "eligible",
        "absent",
        "stale",
        "malformed",
        "incomplete",
        "profile",
        "digest",
        "missing-receipt",
    ],
)
def test_history_eligibility_routes_to_actual_measurements(simulated_run, history_kind):
    repo, history, output, calls = simulated_run
    doc = saved_reference()
    if history_kind == "stale":
        doc["sha"] = HEAD
    if history_kind == "incomplete":
        doc["runs"][0]["benchmarks"].pop()
    if history_kind == "profile":
        doc["profile"]["dependencies"] = []
    raw, metadata = archived(doc)
    if history_kind == "malformed":
        raw = b"not zip"
        metadata["digest"] = "sha256:" + gate.digest(raw)
    if history_kind == "digest":
        raw += b"corrupted"
    if history_kind != "absent":
        (history / "reference.zip").write_bytes(raw)
    if history_kind != "missing-receipt":
        gate.write_json(history / "receipt.json", metadata)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    report = gate.read_json(output / "comparison.json")
    assert report["outcome"] == "passed"
    assert (output / "summary.md").is_file()
    eligible = history_kind == "eligible"
    assert report["mode"] == ("artifact" if eligible else "paired")
    measured = [call for call in calls if call[0] == "measure"]
    assert len(measured) == (5 if eligible else 10)
    if not eligible:
        assert ("prepare", BASE) in calls and ("prepare", HEAD) in calls
        assert [call[1] for call in measured[2:]] == [
            BASE if x == "base" else HEAD for x in gate.ORDER
        ]
        assert "warmup" in measured[0][2] and "warmup" in measured[1][2]


@pytest.mark.parametrize(
    "failure", ["prepare", "measure", "incomplete", "regression", "p95", "environment"]
)
def test_pair_failures_fail_explicitly_and_leave_evidence(simulated_run, monkeypatch, failure):
    repo, history, output, calls = simulated_run

    def fail(*args, **kwargs):
        raise gate.Invalid("forced paired failure")

    if failure in ("prepare", "measure"):
        monkeypatch.setattr(gate, failure, fail)
    elif failure == "environment":
        monkeypatch.setattr(
            gate, "profile_for", lambda subject, _: {**PROFILE, "source": subject["sha"]}
        )
    else:

        def measure(subject, label, output):
            if failure == "incomplete":
                return {"benchmarks": []}
            return run_data(
                0.03 if failure == "p95" else 0.0106 if subject["sha"] == HEAD else 0.01
            )

        monkeypatch.setattr(gate, "measure", measure)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 1
    assert gate.read_json(output / "comparison.json")["outcome"] == "failed"
    assert "error" in gate.read_json(output / "comparison.json")
    assert not (output / "reference.json").exists()


def test_missing_pr_base_is_not_reference_generation(simulated_run, monkeypatch):
    repo, history, output, calls = simulated_run
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert gate.run_comparison(repo, "", HEAD, history, output) == 1
    assert calls == []


def test_report_write_failure_is_not_success(simulated_run):
    repo, history, output, calls = simulated_run
    output.mkdir()
    (output / "comparison.json").mkdir()
    with pytest.raises(OSError):
        gate.run_comparison(repo, BASE, HEAD, history, output)


def test_measure_uses_all_cases_clean_settings_and_propagates_exit(tmp_path, monkeypatch):
    subject = {
        "root": tmp_path,
        "python": Path(sys.executable),
        "sha": HEAD,
        "env": gate.clean_environment(tmp_path / "home"),
    }
    (tmp_path / "harness").mkdir()
    seen = []

    def execute(args, **kwargs):
        seen.append((args, kwargs))
        raise gate.Invalid("pytest failed with exit 2")

    monkeypatch.setattr(gate, "command", execute)
    with pytest.raises(gate.Invalid, match="exit 2"):
        gate.measure(subject, "candidate-0", tmp_path)
    args, kwargs = seen[0]
    assert args[:3] == [sys.executable, "-m", "pytest"]
    assert all(any(arg.endswith("::" + case) for arg in args) for case in gate.CASES)
    assert list(gate.OPTIONS) == args[7 : 7 + len(gate.OPTIONS)]
    assert kwargs["cwd"] == tmp_path / "harness"
    assert "PYTEST_ADDOPTS" not in kwargs["env"]
    assert kwargs["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"


def test_command_real_exit_and_unwritable_log(tmp_path):
    with pytest.raises(gate.Invalid, match="exit 7"):
        gate.command(
            [sys.executable, "-c", "raise SystemExit(7)"],
            cwd=tmp_path,
            log=tmp_path / "failure.log",
        )
    with pytest.raises(OSError):
        gate.command([sys.executable, "-c", "pass"], cwd=tmp_path, log=tmp_path)


@pytest.mark.parametrize("status", [0, 1, 2, 3, 4, 5, 7])
def test_workflow_propagates_real_helper_exit(tmp_path, status):
    workflow = yaml.load(
        (ROOT / ".github/workflows/benchmarks.yml").read_text(), Loader=yaml.BaseLoader
    )
    steps = workflow["jobs"]["benchmark"]["steps"]
    comparison = next(step for step in steps if step.get("id") == "comparison")
    final = next(step for step in steps if step.get("name") == "Fail on a failed benchmark run")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "compare_compile_benchmarks.py").write_text(f"raise SystemExit({status})\n")
    env = dict(os.environ, BASE_SHA=BASE, HEAD_SHA=HEAD, GITHUB_OUTPUT=str(tmp_path / "outputs"))
    shell = comparison["run"].replace("python scripts/", f"{sys.executable} scripts/")
    result = subprocess.run(["bash", "-e", "-c", shell], cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode == 0
    assert (tmp_path / "outputs").read_text() == f"status={status}\n"
    env.update(COMPILE_STATUS="0", COMPARISON_STATUS=str(status))
    result = subprocess.run(
        ["bash", "-e", "-c", final["run"]], cwd=tmp_path, env=env, capture_output=True
    )
    assert result.returncode == (0 if status == 0 else 1)


def test_fetch_only_trusted_exact_branch_run(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    raw, metadata = archived(saved_reference())
    artifact = {
        "id": 12,
        "name": "benchmark-baseline",
        "expired": False,
        "workflow_run": {"id": 34, "head_sha": BASE},
        "digest": metadata["digest"],
    }
    responses = [
        json.dumps({"artifacts": [artifact]}).encode(),
        json.dumps(
            {
                "head_sha": BASE,
                "conclusion": "success",
                "event": "schedule",
                "path": ".github/workflows/benchmarks.yml",
            }
        ).encode(),
        raw,
    ]
    calls = []

    def api(args, **kwargs):
        calls.append(args)
        return responses.pop(0)

    monkeypatch.setattr(gate, "command", api)
    gate.fetch_history(tmp_path, tmp_path / "history", BASE)
    assert len(calls) == 3
    receipt = gate.read_json(tmp_path / "history/receipt.json")
    assert gate.reference((tmp_path / "history/reference.zip").read_bytes(), receipt, BASE, PROFILE)


@pytest.mark.parametrize(
    "failure", ["unavailable", "malformed", "pr-run", "stale", "failed", "other-workflow"]
)
def test_unavailable_or_untrusted_history_is_ineligible(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    calls = []

    def api(args, **kwargs):
        calls.append(args)
        if failure == "unavailable":
            raise gate.Invalid("API unavailable")
        if failure == "malformed":
            return b"null"
        if len(calls) == 1:
            return json.dumps(
                {
                    "artifacts": [
                        {
                            "id": 1,
                            "name": "benchmark-baseline",
                            "expired": False,
                            "workflow_run": {"id": 2, "head_sha": BASE},
                        }
                    ]
                }
            ).encode()
        return json.dumps(
            {
                "head_sha": HEAD if failure == "stale" else BASE,
                "event": "pull_request" if failure == "pr-run" else "schedule",
                "conclusion": "failure" if failure == "failed" else "success",
                "path": "other.yml"
                if failure == "other-workflow"
                else ".github/workflows/benchmarks.yml",
            }
        ).encode()

    monkeypatch.setattr(gate, "command", api)
    gate.fetch_history(tmp_path, tmp_path / "history", BASE)
    assert "reason" in gate.read_json(tmp_path / "history/receipt.json")
    assert not (tmp_path / "history/reference.zip").exists()


def test_fetch_receipt_write_failure_fails(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    (tmp_path / "receipt.json").mkdir()
    with pytest.raises(OSError):
        gate.fetch_history(tmp_path, tmp_path, BASE)


@pytest.mark.parametrize(
    "old,new,invalid",
    [
        ("len(value) == 40", "True", "a" * 39),
        ("len(value) == 40", "len(value) >= 40", "a" * 41),
        ('c in "0123456789abcdef"', 'c in "0123456789abcdefABCDEF"', "A" * 40),
        ('c in "0123456789abcdef"', 'c.isdecimal() or c in "abcdef"', "０" * 40),
        ('all(c in "0123456789abcdef" for c in value)', "True", "g" * 40),
    ],
    ids=["missing-length", "unbounded-length", "uppercase", "unicode-digit", "missing-alphabet"],
)
def test_sha_guard_tests_detect_individual_weak_copies(old, new, invalid):
    import inspect

    source = inspect.getsource(gate.full_sha)
    assert old in source
    scope = {}
    exec(source.replace(old, new), scope)
    # The same rejection assertion fails when this individual token is weakened.
    with pytest.raises(AssertionError):
        assert not scope["full_sha"](invalid)


@pytest.mark.parametrize("field", ["sha", "profile", "version", "status", "runs"])
def test_reference_rejection_detects_individually_removed_checks(field):
    import inspect

    source = inspect.getsource(gate.reference)
    clauses = {
        "sha": ('document.get("sha") != base', "False"),
        "profile": (
            'json.dumps(document.get("profile"), sort_keys=True) != json.dumps(profile, sort_keys=True)',
            "False",
        ),
        "version": ('document.get("version") != VERSION', "False"),
        "status": ('document.get("status") != "success"', "False"),
        "runs": ('aggregate(document.get("runs"))', "pass"),
    }
    old, new = clauses[field]
    assert old in source
    scope = dict(vars(gate))
    exec(source.replace(old, new), scope)
    document = saved_reference()
    document[field] = None
    raw, metadata = archived(document)
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)
    with pytest.raises(pytest.fail.Exception):
        with pytest.raises(gate.Invalid):
            scope["reference"](raw, metadata, BASE, PROFILE)


def test_measurement_rejections_detect_individually_removed_guards():
    import inspect

    source = inspect.getsource(gate.measurements)
    probes = [
        (" or name in found", "", lambda d: d["benchmarks"].append(d["benchmarks"][0])),
        ("found.keys() != CASES.keys()", "False", lambda d: d["benchmarks"].pop()),
        ("len(samples) < 50", "False", lambda d: d["benchmarks"][0]["stats"]["data"].pop()),
        (
            "not math.isclose(mean, actual, rel_tol=1e-9, abs_tol=0)",
            "False",
            lambda d: d["benchmarks"][0]["stats"].update(mean=0.02),
        ),
    ]
    for old, new, damage in probes:
        assert old in source
        scope = dict(vars(gate))
        exec(source.replace(old, new), scope)
        doc = run_data()
        damage(doc)
        with pytest.raises(gate.Invalid):
            gate.measurements(doc)
        with pytest.raises(pytest.fail.Exception):
            with pytest.raises(gate.Invalid):
                scope["measurements"](doc)


@pytest.mark.parametrize("target", ["receipt", "archive"])
def test_history_read_errors_use_pair(simulated_run, monkeypatch, target):
    repo, history, output, calls = simulated_run
    if target == "archive":
        (history / "reference.zip").mkdir()
    else:
        (history / "reference.zip").write_bytes(b"zip")
        (history / "receipt.json").mkdir()
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize("field", ["mean", "data"])
def test_missing_field_on_either_subject_is_not_a_default(field):
    for side in ("base", "candidate"):
        pair = {"base": [run_data() for _ in range(4)], "candidate": [run_data() for _ in range(4)]}
        del pair[side][0]["benchmarks"][0]["stats"][field]
        with pytest.raises(gate.Invalid):
            gate.compare(pair["base"], pair["candidate"])


def test_profile_does_not_equate_booleans_with_numeric_settings():
    doc = saved_reference()
    doc["profile"]["settings"]["warmups"] = True
    raw, metadata = archived(doc)
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)


def test_finite_extreme_samples_and_nonfinite_ratio():
    assert gate.measurements(run_data(1e308))
    with pytest.raises(gate.Invalid, match="ratio is not finite"):
        gate.compare([run_data(1e-320)] * 4, [run_data()] * 4)


@pytest.mark.parametrize("document", BAD)
def test_reference_document_root_must_be_object(document):
    raw, metadata = archived(document)
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)


@pytest.mark.parametrize(
    "old,new",
    [
        ('metadata.get("digest") != "sha256:" + digest(archive)', "False"),
        ('metadata.get("head_sha") != base', "False"),
    ],
)
def test_artifact_authenticity_tests_detect_individually_removed_guards(old, new):
    import inspect

    source = inspect.getsource(gate.reference)
    assert old in source
    scope = dict(vars(gate))
    exec(source.replace(old, new), scope)
    raw, metadata = archived(saved_reference())
    metadata["digest" if "digest" in old else "head_sha"] = None
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, PROFILE)
    with pytest.raises(pytest.fail.Exception):
        with pytest.raises(gate.Invalid):
            scope["reference"](raw, metadata, BASE, PROFILE)


@pytest.mark.parametrize(
    "old,new,ratio,expected",
    [
        ("ratios[case] > 1.05", "ratios[case] > 1.10", 1.06, True),
        ("ratios[case] > 1.05", "ratios[case] >= 1.05", 1.05, False),
    ],
)
def test_relative_boundary_tests_detect_weakened_or_tightened_gate(old, new, ratio, expected):
    import inspect

    source = inspect.getsource(gate.compare)
    assert old in source
    scope = dict(vars(gate))
    exec(source.replace(old, new), scope)
    with pytest.raises(AssertionError):
        assert (
            bool(scope["compare"]([run_data()] * 4, [run_data(0.01 * ratio)] * 4)["regressions"])
            is expected
        )


def test_unavailable_temporary_storage_is_explicit_failure(simulated_run, monkeypatch):
    repo, history, output, calls = simulated_run

    def denied(*args, **kwargs):
        raise PermissionError("temporary directory denied")

    monkeypatch.setattr(gate.tempfile, "TemporaryDirectory", denied)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 1
    assert "temporary directory denied" in gate.read_json(output / "comparison.json")["error"]


def test_prepare_checks_exact_checkout_and_dependency_failures(tmp_path, monkeypatch):
    calls = []
    harness = tmp_path / "harness"
    harness.mkdir()
    for name in gate.HARNESS_FILES:
        (harness / name).write_text("# fixed harness\n")

    def fake_command(args, **kwargs):
        calls.append(args)
        if args[:2] == ["git", "rev-parse"]:
            return (HEAD + "\n").encode()
        return b""

    monkeypatch.setattr(gate, "command", fake_command)
    with pytest.raises(gate.Invalid, match="checkout differs"):
        gate.prepare(
            tmp_path, BASE, tmp_path / "base", harness, tmp_path / "requirements", tmp_path
        )
    assert calls[1] == ["git", "checkout", "--detach", BASE]
    assert not any("pip" in command for command in calls)


@pytest.mark.parametrize(
    "field", ["image", "image_version", "runner_os", "runner_arch", "os", "python"]
)
@pytest.mark.parametrize("value", [None, "", " ", [], {}, True])
def test_unknown_current_environment_cannot_authorize_history(field, value):
    doc, profile = saved_reference(), copy.deepcopy(PROFILE)
    doc["profile"][field] = profile[field] = value
    raw, metadata = archived(doc)
    with pytest.raises(gate.Invalid, match="profile unavailable"):
        gate.reference(raw, metadata, BASE, profile)
