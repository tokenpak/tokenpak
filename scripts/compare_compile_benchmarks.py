#!/usr/bin/env python3
"""Governed compile comparison with an exact same-host pair on every PR.

Protocol compile-comparison-v2: one discarded warm-up invocation per subject,
four measured invocations per subject in AB/BA/AB/BA order, median of the
four per-invocation medians. Each invocation runs all six existing benchmark
cases with raw samples retained. A median increase strictly above 5% fails.
The candidate's p95 bounds apply to every measured invocation independently.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

VERSION = "compile-comparison-v2"
MAX_JSON_DEPTH = 64
HARNESS_FILES = ("test_compile_performance.py", "conftest.py")
CASES = {
    f"Test{size.title()}PackBenchmark::test_{size}_pack_{percentile}_under_{limit}ms": (
        0.030 if size == "small" else 0.050 if size == "medium" else 0.100
    )
    for size, limits in (("small", (20, 30)), ("medium", (30, 50)), ("large", (50, 100)))
    for percentile, limit in zip(("p50", "p95"), limits)
}
ORDER = ("base", "candidate", "candidate", "base") * 2
OPTIONS = (
    "-p",
    "pytest_benchmark.plugin",
    "-p",
    "no:cacheprovider",
    "--benchmark-save-data",
    "--benchmark-min-rounds=50",
    "--benchmark-max-time=0.1",
    "--benchmark-sort=mean",
    "--tb=short",
    "-q",
)
SETTINGS = {
    "version": VERSION,
    "warmups": 1,
    "repetitions": 4,
    "order": list(ORDER),
    "aggregation": "median of invocation medians",
    "options": list(OPTIONS),
    "hash_seed": "0",
    "threads": "1",
}


class Invalid(ValueError):
    """Missing, malformed or incomparable evidence."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode(data: bytes) -> object:
    def reject_constant(value: str) -> None:
        raise Invalid(f"non-finite JSON constant: {value}")

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise Invalid("non-finite JSON number")
        return number

    try:
        # Check tokens before object construction: a later duplicate key must
        # not hide a non-finite value, including in otherwise unused metadata.
        result = json.loads(data, parse_constant=reject_constant, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise Invalid(f"unreadable JSON: {type(exc).__name__}") from exc
    # A document near the decoder's recursion limit may still fail when
    # compared or pretty-printed. Bound even unused metadata before accepting it.
    pending = [(result, 0)]
    while pending:
        node, depth = pending.pop()
        if not isinstance(node, (dict, list)):
            continue
        if depth >= MAX_JSON_DEPTH:
            raise Invalid("excessive JSON nesting")
        children = node.values() if isinstance(node, dict) else node
        pending.extend((item, depth + 1) for item in children if isinstance(item, (list, dict)))
    return result


def read_json(path: Path) -> object:
    try:
        return decode(path.read_bytes())
    except OSError as exc:
        raise Invalid(f"cannot read {path.name}: {type(exc).__name__}") from exc


def write_json(path: Path, value: object) -> None:
    # Output failures must fail the job, including failure to write diagnostics.
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def positive(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value > 0
    except OverflowError:
        return False


def full_sha(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) == 40 and all(c in "0123456789abcdef" for c in value)
    )


def _median(values: list[float]) -> float:
    """Return the median of positive finite numbers without intermediate overflow."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    lo, hi = ordered[mid - 1], ordered[mid]
    return lo + (hi - lo) / 2


def measurements(document: object, *, absolute: bool = False) -> dict[str, float]:
    if not isinstance(document, dict) or not isinstance(document.get("benchmarks"), list):
        raise Invalid("benchmarks must be a list of all six compile cases")
    found = {}
    for row in document["benchmarks"]:
        if not isinstance(row, dict) or not isinstance(row.get("fullname"), str):
            raise Invalid("benchmark fullname must be text")
        name = row["fullname"].split("::", 1)[-1]
        if name not in CASES or name in found:
            raise Invalid("unknown or duplicate compile case")
        stats = row.get("stats")
        if not isinstance(stats, dict):
            raise Invalid(f"{name}: stats must be an object")
        median, samples = stats.get("median"), stats.get("data")
        if not positive(median) or not isinstance(samples, list) or len(samples) < 50:
            raise Invalid(f"{name}: finite positive median and at least 50 raw samples required")
        if not all(positive(sample) for sample in samples):
            raise Invalid(f"{name}: invalid raw sample")
        actual = _median(samples)
        if not math.isclose(median, actual, rel_tol=1e-9, abs_tol=0):
            raise Invalid(f"{name}: median differs from raw samples")
        if absolute and sorted(samples)[int(len(samples) * 0.95)] >= CASES[name]:
            raise Invalid(f"{name}: candidate absolute p95 limit breached")
        found[name] = median
    if found.keys() != CASES.keys():
        raise Invalid("incomplete compile measurements")
    return found


def aggregate(runs: object, *, absolute: bool = False) -> dict[str, float]:
    if not isinstance(runs, list) or len(runs) != SETTINGS["repetitions"]:
        raise Invalid("exactly four measured invocations required")
    values = [measurements(run, absolute=absolute) for run in runs]
    return {case: _median([run[case] for run in values]) for case in CASES}


def compare(base: object, candidate: object) -> dict:
    before, after = aggregate(base), aggregate(candidate, absolute=True)
    ratios = {case: after[case] / before[case] for case in CASES}
    if not all(math.isfinite(ratio) for ratio in ratios.values()):
        raise Invalid("comparison ratio is not finite")
    return {"ratios": ratios, "regressions": [case for case in CASES if ratios[case] > 1.05]}


CPU_TOPOLOGY = ("CPU(s):", "Thread(s) per core:", "Core(s) per socket:", "Socket(s):")
CPU_NUMBERS = ("CPU family:", "Model:", "Stepping:")
CPU_REQUIRED = ("Architecture:", "Vendor ID:", "Model name:", *CPU_NUMBERS, *CPU_TOPOLOGY)
CPU_OPTIONAL = ("Hypervisor vendor:", "Virtualization type:", "Flags:", "L3 cache:")


def usable_text(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isprintable()
        and bool(value.strip())
        and value.strip().lower() not in ("unknown", "n/a", "none", "null", "not available", "-")
    )


def usable_cpu(cpu: object) -> bool:
    """History supports the current Linux X64 job's Intel and AMD lscpu forms.

    Identity and core topology are mandatory. Hypervisor, flags and cache
    fields vary across lscpu/host versions; when present they must be usable
    and still participate in exact profile equality. Other architectures use
    same-host measurements until their identity format is explicitly supported.
    """
    if not isinstance(cpu, dict) or not set(CPU_REQUIRED) <= cpu.keys():
        return False
    if not cpu.keys() <= set(CPU_REQUIRED + CPU_OPTIONAL):
        return False
    if not all(usable_text(value) for value in cpu.values()):
        return False
    if cpu["Architecture:"] != "x86_64":
        return False
    vendor = {"GenuineIntel": "Intel", "AuthenticAMD": "AMD"}.get(cpu["Vendor ID:"])
    if (
        vendor is None
        or not cpu["Model name:"].startswith(vendor)
        or not any(c in "0123456789" for c in cpu["Model name:"])
    ):
        return False
    try:
        for key in CPU_NUMBERS + CPU_TOPOLOGY:
            value = cpu[key]
            if not value.isdecimal() or int(value) < (1 if key in CPU_TOPOLOGY else 0):
                return False
        return int(cpu["CPU(s):"]) == (
            int(cpu["Thread(s) per core:"])
            * int(cpu["Core(s) per socket:"])
            * int(cpu["Socket(s):"])
        )
    except ValueError:
        return False


def cpu_for(harness: Path) -> dict | None:
    """Unavailable or malformed host identity disables history, not pairing."""
    try:
        data = decode(command(["lscpu", "--json"], cwd=harness))
        if not isinstance(data, dict) or not isinstance(data.get("lscpu"), list):
            return None
        cpu = {}
        for row in data["lscpu"]:
            if not isinstance(row, dict) or not isinstance(row.get("field"), str):
                return None
            key = row["field"]
            if key in CPU_REQUIRED + CPU_OPTIONAL:
                if key in cpu:
                    return None
                cpu[key] = row.get("data")
        return cpu if usable_cpu(cpu) else None
    except (Invalid, OSError, subprocess.TimeoutExpired):
        return None


def reference(archive: bytes, metadata: object, base: str, profile: dict) -> dict:
    if not isinstance(metadata, dict) or metadata.get("digest") != "sha256:" + digest(archive):
        raise Invalid("artifact digest missing or does not match downloaded bytes")
    if metadata.get("head_sha") != base:
        raise Invalid("artifact producer is not the exact PR base")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            if zipped.namelist() != ["reference.json"]:
                raise Invalid("artifact must contain only reference.json")
            with zipped.open("reference.json") as member:
                data = member.read()
                # ZipExtFile validates CRC but can accept a stream with its end
                # marker missing. The stdlib exposes no public completion check;
                # fail closed if its decompressor cannot prove end-of-stream.
                if member._decompressor is not None and not member._decompressor.eof:
                    raise Invalid("compressed reference stream is incomplete")
            document = decode(data)
    except Exception as exc:
        # Codec errors differ (zlib, bz2, lzma, unsupported/encrypted entries).
        # Keep this boundary around archive decoding only: none may skip pairing.
        raise Invalid(f"invalid reference archive: {type(exc).__name__}") from exc
    if not isinstance(document, dict) or document.get("sha") != base or not full_sha(base):
        raise Invalid("reference is not the exact immutable base")
    if document.get("version") != VERSION or document.get("status") != "success":
        raise Invalid("reference protocol or status is invalid")
    # A missing/unknown host profile cannot become eligible by matching itself.
    if not all(
        usable_text(profile.get(key))
        for key in ("image", "image_version", "runner_os", "runner_arch", "os", "python")
    ) or not usable_cpu(profile.get("cpu")):
        raise Invalid("governed runner profile unavailable")
    if (profile["runner_os"], profile["runner_arch"]) != ("Linux", "X64"):
        raise Invalid("unsupported historical runner platform")
    if json.dumps(document.get("profile"), sort_keys=True) != json.dumps(profile, sort_keys=True):
        raise Invalid("runner, environment, dependencies or harness profile differs")
    aggregate(document.get("runs"))
    return document


def command(
    args: list[str], *, cwd: Path, env: dict | None = None, log: Path | None = None
) -> bytes:
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=900,
        check=False,
    )
    if log is not None:
        log.write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise Invalid(f"{args[0]} {args[1]} failed with exit {result.returncode}; see {log}")
    return result.stdout


def fetch_history(repo: Path, output: Path, base: str) -> None:
    """Only successful branch runs can supply history; never PR artifacts."""
    output.mkdir(parents=True, exist_ok=True)
    receipt = {"reason": "no exact-base artifact"}
    try:
        repository = os.environ["GITHUB_REPOSITORY"]
        endpoint = f"repos/{repository}/actions"
        listing = decode(
            command(
                ["gh", "api", endpoint + "/artifacts?name=benchmark-baseline&per_page=100"],
                cwd=repo,
            )
        )
        if not isinstance(listing, dict) or not isinstance(listing.get("artifacts"), list):
            raise Invalid("invalid artifact listing")
        for artifact in listing["artifacts"]:
            if not isinstance(artifact, dict):
                continue
            run = artifact.get("workflow_run")
            if (
                not isinstance(run, dict)
                or run.get("head_sha") != base
                or artifact.get("expired") is not False
                or artifact.get("name") != "benchmark-baseline"
                or not isinstance(artifact.get("digest"), str)
                or type(run.get("id")) is not int
                or type(artifact.get("id")) is not int
            ):
                continue
            details = decode(command(["gh", "api", f"{endpoint}/runs/{run['id']}"], cwd=repo))
            if (
                not isinstance(details, dict)
                or details.get("head_sha") != base
                or details.get("conclusion") != "success"
                or details.get("event") not in ("schedule", "workflow_dispatch")
                or details.get("path") != ".github/workflows/benchmarks.yml"
            ):
                continue
            archive = command(["gh", "api", f"{endpoint}/artifacts/{artifact['id']}/zip"], cwd=repo)
            (output / "reference.zip").write_bytes(archive)
            receipt = {
                "digest": artifact.get("digest"),
                "head_sha": base,
                "artifact_id": artifact["id"],
                "run_id": run["id"],
            }
            break
    except (Invalid, OSError, subprocess.TimeoutExpired, KeyError) as exc:
        receipt = {"reason": f"history unavailable: {exc}"}
    write_json(output / "receipt.json", receipt)


def clean_environment(home: Path) -> dict[str, str]:
    # Allowlist prevents inherited pytest selection, Python imports, credentials
    # and live TokenPak paths from influencing the measurement.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(
        HOME=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        PYTHONHASHSEED="0",
        PYTHONNOUSERSITE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        LC_ALL="C.UTF-8",
        TZ="UTC",
    )
    return env


def prepare(
    repo: Path, sha: str, root: Path, harness: Path, requirements: Path, output: Path
) -> dict:
    if not full_sha(sha):
        raise Invalid("subject SHA must be 40 lowercase ASCII hexadecimal characters")
    root.mkdir()
    source = root / "source"
    command(["git", "clone", "--no-hardlinks", "--no-checkout", str(repo), str(source)], cwd=root)
    command(["git", "checkout", "--detach", sha], cwd=source)
    actual = command(["git", "rev-parse", "HEAD"], cwd=source).decode().strip()
    if actual != sha:
        raise Invalid("checkout differs from exact subject SHA")
    home = root / "home"
    home.mkdir()
    env = clean_environment(home)
    python = root / "venv" / "bin" / "python"
    command([sys.executable, "-m", "venv", str(root / "venv")], cwd=root, env=env)
    command(
        [str(python), "-m", "pip", "install", "-r", str(requirements)],
        cwd=root,
        env=env,
        log=output / f"{root.name}-dependencies.log",
    )
    command(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-build-isolation",
            "-e",
            str(source),
        ],
        cwd=root,
        env=env,
        log=output / f"{root.name}-install.log",
    )
    command(
        [str(python), "-m", "pip", "check"],
        cwd=root,
        env=env,
        log=output / f"{root.name}-pip-check.log",
    )
    dependencies = decode(
        command([str(python), "-m", "pip", "list", "--format=json"], cwd=root, env=env)
    )
    shutil.copytree(harness, root / "harness")
    original = {
        name: digest((source / "tests/benchmarks" / name).read_bytes()) for name in HARNESS_FILES
    }
    return {
        "sha": sha,
        "root": root,
        "python": python,
        "env": env,
        "dependencies": dependencies,
        "source_harness": original,
    }


def profile_for(subject: dict, harness: Path) -> dict:
    cpu = cpu_for(harness)
    deps = sorted(
        (row["name"].lower(), row["version"])
        for row in subject["dependencies"]
        if row["name"].lower() != "tokenpak"
    )
    return {
        "image": os.environ.get("ImageOS"),
        "image_version": os.environ.get("ImageVersion"),
        "runner_os": os.environ.get("RUNNER_OS"),
        "runner_arch": os.environ.get("RUNNER_ARCH"),
        "os": platform.platform(),
        "python": sys.version,
        "libc": list(platform.libc_ver()),
        "cpu": cpu,
        "affinity_count": len(os.sched_getaffinity(0)),
        "memory": Path("/proc/meminfo").read_text().splitlines()[0],
        "dependencies": [list(row) for row in deps],
        "settings": SETTINGS,
        "harness": {name: digest((harness / name).read_bytes()) for name in HARNESS_FILES},
        "driver": digest(Path(__file__).read_bytes()),
    }


def measure(subject: dict, label: str, output: Path) -> dict:
    root = subject["root"] / "harness"
    path = output / f"{subject['sha']}-{label}.json"
    args = [
        str(subject["python"]),
        "-m",
        "pytest",
        "-c",
        str(root / "pytest.ini"),
        "--confcutdir",
        str(root),
        *OPTIONS,
        f"--benchmark-json={path}",
    ]
    args.extend(f"{root / 'test_compile_performance.py'}::{case}" for case in CASES)
    command(args, cwd=root, env=subject["env"], log=path.with_suffix(".log"))
    data = read_json(path)
    measurements(data)
    return data


def run_comparison(repo: Path, base: str, head: str, history: Path, output: Path) -> int:
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "version": VERSION,
        "base": base,
        "candidate": head,
        "settings": SETTINGS,
        "outcome": "failed",
        "mode": "unresolved",
    }
    try:
        is_pr = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
        if is_pr and not full_sha(base):
            raise Invalid("pull request comparison requires its exact base SHA")
        with tempfile.TemporaryDirectory(prefix="compile-comparison-") as temporary:
            root = Path(temporary)
            harness = root / "harness"
            harness.mkdir()
            for name in HARNESS_FILES:
                shutil.copyfile(repo / "tests/benchmarks" / name, harness / name)
            (harness / "__init__.py").write_text("", encoding="utf-8")
            (harness / "pytest.ini").write_text("[pytest]\naddopts =\n", encoding="utf-8")
            frozen = command(
                [sys.executable, "-m", "pip", "freeze", "--all", "--exclude", "tokenpak"], cwd=repo
            )
            requirements = root / "requirements.txt"
            requirements.write_bytes(frozen)
            (output / "requirements.txt").write_bytes(frozen)
            candidate = prepare(repo, head, root / "candidate", harness, requirements, output)
            profile = profile_for(candidate, harness)
            report["candidate_profile"] = profile
            report["candidate_source_harness"] = candidate["source_harness"]
            report["candidate_dependencies"] = candidate["dependencies"]
            saved = None
            if is_pr:
                report["history"] = "disabled: pull requests always measure both commits locally"
            elif base:
                try:
                    saved = reference(
                        (history / "reference.zip").read_bytes(),
                        read_json(history / "receipt.json"),
                        base,
                        profile,
                    )
                    report["history"] = (
                        "eligible: verified exact-base artifact and matching profile"
                    )
                except (Invalid, OSError) as exc:
                    report["history"] = f"ineligible: {exc}"
            runs = {"base": [], "candidate": []}
            subjects = {"candidate": candidate}
            if saved is not None:
                report["mode"] = "artifact"
                report["base_profile"] = saved["profile"]
                runs["base"] = saved["runs"]
                write_json(output / "accepted-reference.json", saved)
            elif base:
                report["mode"] = "paired"
                subjects["base"] = prepare(repo, base, root / "base", harness, requirements, output)
                base_profile = profile_for(subjects["base"], harness)
                report["base_profile"] = base_profile
                report["base_dependencies"] = subjects["base"]["dependencies"]
                report["base_source_harness"] = subjects["base"]["source_harness"]
                # Both subjects run here. Missing historical CPU identity must
                # not prevent a pair whose setup and measurement settings match.
                paired_profile = dict(base_profile)
                if profile["cpu"] is None or base_profile["cpu"] is None:
                    paired_profile["cpu"] = profile["cpu"]
                if paired_profile != profile:
                    raise Invalid("paired subjects have different resolved environments")
            else:
                report["mode"] = "reference-generation"
            for name, subject in subjects.items():
                measure(subject, f"{name}-warmup", output)
            for index, name in enumerate(ORDER):
                if name in subjects:
                    runs[name].append(measure(subjects[name], f"{name}-{index}", output))
            aggregate(runs["candidate"], absolute=True)
            if base:
                report.update(compare(runs["base"], runs["candidate"]))
                if report["regressions"]:
                    raise Invalid(
                        "median regression exceeds 5%: " + ", ".join(report["regressions"])
                    )
            write_json(
                output / "reference.json",
                {
                    "version": VERSION,
                    "status": "success",
                    "sha": head,
                    "profile": profile,
                    "runs": runs["candidate"],
                },
            )
            report["outcome"] = "passed"
    except (Invalid, OSError, subprocess.TimeoutExpired) as exc:
        report["error"] = str(exc)
        print(f"::error::Compile comparison could not pass: {exc}", flush=True)
    finally:
        write_json(output / "comparison.json", report)
        summary = "### Compile comparison\n\n```json\n" + json.dumps(report, indent=2) + "\n```\n"
        (output / "summary.md").write_text(summary, encoding="utf-8")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
                stream.write(summary)
    return 0 if report["outcome"] == "passed" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fetch", "run"))
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--history", type=Path, default=Path("comparison-history"))
    args = parser.parse_args()
    if args.action == "fetch":
        fetch_history(Path.cwd(), args.output.resolve(), args.base)
        return 0
    return run_comparison(
        Path.cwd(), args.base, args.head, args.history.resolve(), args.output.resolve()
    )


if __name__ == "__main__":
    sys.exit(main())
