"""Adversarial evidence and execution contracts for the compile comparison gate."""

from __future__ import annotations

import copy
import io
import json
import os
import shlex
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from scripts import compare_compile_benchmarks as gate
from tests.ci._bash import workflow_bash

ROOT = Path(__file__).resolve().parents[2]
PROFILE_COLLECTOR = gate.profile_for
BASE = "a" * 40
HEAD = "b" * 40
# lscpu identity/topology from the Linux x64 hosted benchmark artifact and a
# local Intel host. Hypervisor and cache fields legitimately vary by platform.
CPU_AMD = {
    "Architecture:": "x86_64",
    "CPU(s):": "4",
    "Vendor ID:": "AuthenticAMD",
    "Model name:": "AMD EPYC 7763 64-Core Processor",
    "CPU family:": "25",
    "Model:": "1",
    "Stepping:": "1",
    "Thread(s) per core:": "2",
    "Core(s) per socket:": "2",
    "Socket(s):": "1",
}
CPU_INTEL = {
    **CPU_AMD,
    "CPU(s):": "8",
    "Vendor ID:": "GenuineIntel",
    "Model name:": "Intel(R) Core(TM) i5-8250U CPU @ 1.60GHz",
    "CPU family:": "6",
    "Model:": "142",
    "Stepping:": "10",
    "Core(s) per socket:": "4",
}
PROFILE = {
    "image": "ubuntu24",
    "image_version": "20261201",
    "runner_os": "Linux",
    "runner_arch": "X64",
    "os": "Linux example",
    "python": "3.12.3",
    "cpu": CPU_AMD,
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
                "stats": {"mean": seconds, "median": seconds, "data": [seconds] * 50},
            }
            for name in gate.CASES
        ]
    }


def run_data_from_samples(samples_by_case):
    """Build a benchmark invocation document from explicit raw sample lists."""
    return {
        "benchmarks": [
            {
                "fullname": "test_compile_performance.py::" + name,
                "stats": {
                    "mean": sum(samples_by_case[name]) / len(samples_by_case[name]),
                    "median": gate._median(samples_by_case[name]),
                    "data": list(samples_by_case[name]),
                },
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


def reference_zip(payload, compression=zipfile.ZIP_DEFLATED):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        archive.writestr("reference.json", payload)
    return stream.getvalue()


def install_history(history, raw):
    (history / "reference.zip").write_bytes(raw)
    gate.write_json(
        history / "receipt.json", {"digest": "sha256:" + gate.digest(raw), "head_sha": BASE}
    )


NONFINITE_JSON = ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"]


def metadata_payload(level, value):
    document = saved_reference()
    target = document
    if level != "reference":
        target = document["runs"][0]
    if level in ("row", "stats"):
        target = target["benchmarks"][0]
    if level == "stats":
        target = target["stats"]
    target["extra"] = "METADATA_VALUE"
    return json.dumps(document).replace('"METADATA_VALUE"', value).encode()


@pytest.mark.parametrize("level", ["reference", "invocation", "row", "stats"])
@pytest.mark.parametrize("value", NONFINITE_JSON)
@pytest.mark.parametrize("shape", ["scalar", "nested", "duplicate-first", "duplicate-last"])
def test_nonfinite_metadata_uses_complete_pair(simulated_run, level, value, shape):
    repo, history, output, calls = simulated_run
    if shape == "nested":
        value = '{"nested": [{"number": ' + value + "}]}"
    elif shape == "duplicate-first":
        value = '{"number": ' + value + ', "number": 0}'
    elif shape == "duplicate-last":
        value = '{"number": 0, "number": ' + value + "}"
    install_history(history, reference_zip(metadata_payload(level, value)))
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["outcome"] == "passed"
    assert report["history"].startswith("ineligible:")
    assert ("prepare", BASE) in calls and ("prepare", HEAD) in calls
    measured = [call for call in calls if call[0] == "measure"]
    assert len(measured) == 10
    assert {call[1] for call in measured[:2]} == {BASE, HEAD}
    assert all("warmup" in call[2] for call in measured[:2])
    assert [call[1] for call in measured[2:]] == [
        BASE if name == "base" else HEAD for name in gate.ORDER
    ]
    assert not (output / "accepted-reference.json").exists()
    assert gate.read_json(output / "reference.json")["sha"] == HEAD


@pytest.mark.parametrize("level", ["reference", "invocation", "row", "stats"])
@pytest.mark.parametrize(
    "value",
    [
        "null",
        "true",
        "false",
        "0",
        "-0",
        "-1",
        "1.5",
        "1e308",
        "-1e308",
        "1e-999",
        '"unknown"',
        '"0"',
        '"\\ud800"',
        "[]",
        "{}",
        '{"number": 1, "number": 2}',
        '[{"value": [null, true, 0.5]}]',
    ],
)
def test_finite_metadata_preserves_history(simulated_run, level, value):
    repo, history, output, calls = simulated_run
    payload = metadata_payload(level, value)
    install_history(history, reference_zip(payload))
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "artifact"
    assert gate.read_json(output / "accepted-reference.json") == json.loads(payload)
    assert ("prepare", BASE) not in calls
    assert len([call for call in calls if call[0] == "measure"]) == 5


@pytest.mark.parametrize("value", NONFINITE_JSON)
def test_nonfinite_history_with_failed_pair_is_explicit_failure(simulated_run, monkeypatch, value):
    repo, history, output, calls = simulated_run
    install_history(history, reference_zip(metadata_payload("reference", value)))

    def failed_measure(*args):
        raise gate.Invalid("paired measurement unavailable")

    monkeypatch.setattr(gate, "measure", failed_measure)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 1
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["outcome"] == "failed"
    assert report["error"] == "paired measurement unavailable"
    assert ("prepare", BASE) in calls
    assert not (output / "reference.json").exists()


UNREADABLE_JSON = [
    b"",
    b"\xef\xbb\xbf",
    b"\xff",
    b"9" * 5000,
    b"[" * 100000 + b"]" * 100000,
    b'{"a":' * 100000 + b"0" + b"}" * 100000,
]


@pytest.mark.parametrize("target", ["receipt", "archive"])
@pytest.mark.parametrize(
    "raw", UNREADABLE_JSON, ids=["empty", "bom", "utf8", "integer", "arrays", "objects"]
)
def test_history_decode_errors_complete_pair(simulated_run, target, raw):
    repo, history, output, calls = simulated_run
    install_history(history, archived(saved_reference())[0])
    if target == "receipt":
        (history / "receipt.json").write_bytes(raw)
    else:
        install_history(history, reference_zip(raw))
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls
    assert len([call for call in calls if call[0] == "measure"]) == 10


@pytest.mark.parametrize("value", NONFINITE_JSON)
def test_nonfinite_receipt_metadata_uses_pair(simulated_run, value):
    repo, history, output, calls = simulated_run
    raw, receipt = archived(saved_reference())
    install_history(history, raw)
    receipt["extra"] = "METADATA_VALUE"
    (history / "receipt.json").write_text(
        json.dumps(receipt).replace('"METADATA_VALUE"', value), encoding="utf-8"
    )
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize("target", ["receipt.json", "reference.zip"])
@pytest.mark.parametrize(
    "failure", [FileNotFoundError, PermissionError, IsADirectoryError, OSError]
)
def test_history_io_errors_complete_pair(simulated_run, monkeypatch, target, failure):
    repo, history, output, calls = simulated_run
    install_history(history, archived(saved_reference())[0])
    original = Path.read_bytes
    reads = []

    def read(path):
        if path == history / target:
            reads.append(path)
            raise failure("history unavailable")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert reads == [history / target]
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize(
    "value", [object(), {1, 2}, b"bytes", float("nan"), float("inf"), float("-inf")]
)
def test_nonserializable_output_metadata_fails(tmp_path, value):
    path = tmp_path / "report.json"
    with pytest.raises((TypeError, ValueError)):
        gate.write_json(path, {"metadata": [{"value": value}]})
    assert not path.exists()


@pytest.mark.parametrize(
    "old,new,value",
    [
        ("parse_constant=reject_constant", "parse_constant=float", "NaN"),
        ("parse_float=finite_float", "parse_float=float", "1e999"),
        ("if not math.isfinite(number):", "if False:", "-1e999"),
        ('raise Invalid(f"non-finite JSON constant: {value}")', "return None", "Infinity"),
        ('raise Invalid("non-finite JSON number")', "pass", "1e999"),
    ],
)
def test_decode_rejections_detect_individual_weak_copies(old, new, value):
    import inspect

    payload = ('{"number": ' + value + ', "number": 0}').encode()
    with pytest.raises(gate.Invalid):
        gate.decode(payload)
    source = inspect.getsource(gate.decode)
    assert source.count(old) == 1
    scope = dict(vars(gate))
    exec(source.replace(old, new), scope)
    with pytest.raises(pytest.fail.Exception):
        with pytest.raises(gate.Invalid):
            scope["decode"](payload)


@pytest.mark.parametrize("value", NONFINITE_JSON)
def test_measure_rejects_nonfinite_metadata(tmp_path, monkeypatch, value):
    subject = {
        "root": tmp_path,
        "python": Path(sys.executable),
        "sha": HEAD,
        "env": gate.clean_environment(tmp_path / "home"),
    }
    calls = []
    document = run_data()
    document["extra"] = "METADATA_VALUE"
    payload = json.dumps(document).replace('"METADATA_VALUE"', value).encode()

    def execute(args, **kwargs):
        calls.append(args)
        path = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--benchmark-json="))
        Path(path).write_bytes(payload)
        return b""

    monkeypatch.setattr(gate, "command", execute)
    with pytest.raises(gate.Invalid, match="unreadable JSON"):
        gate.measure(subject, "candidate-0", tmp_path)
    assert len(calls) == 1


@pytest.mark.parametrize("value", NONFINITE_JSON)
def test_fetch_rejects_nonfinite_listing_metadata(tmp_path, monkeypatch, value):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    calls = []

    def execute(args, **kwargs):
        calls.append(args)
        return ('{"artifacts": [], "extra": ' + value + "}").encode()

    monkeypatch.setattr(gate, "command", execute)
    gate.fetch_history(tmp_path, tmp_path / "history", BASE)
    receipt = gate.read_json(tmp_path / "history/receipt.json")
    assert receipt["reason"].startswith("history unavailable: unreadable JSON")
    assert len(calls) == 1
    assert not (tmp_path / "history/reference.zip").exists()


def broken_zip(kind):
    payload = json.dumps(saved_reference()).encode()
    raw = bytearray(reference_zip(payload))
    start = 30 + len("reference.json")
    central = raw.index(b"PK\x01\x02")
    if kind == "invalid-deflate":
        raw[start] = 7  # Reserved deflate block type, with a matching outer digest.
    elif kind == "truncated-deflate":
        # Z_SYNC_FLUSH emits the complete JSON without terminating the stream.
        import zlib

        compressor = zlib.compressobj(wbits=-15)
        data = compressor.compress(payload) + compressor.flush(zlib.Z_SYNC_FLUSH)
        raw[start:central] = data
        central = start + len(data)
        struct.pack_into("<I", raw, 18, len(data))
        struct.pack_into("<I", raw, central + 20, len(data))
        struct.pack_into("<I", raw, len(raw) - 6, central)
    elif kind == "unsupported":
        struct.pack_into("<H", raw, 8, 99)
        struct.pack_into("<H", raw, central + 10, 99)
    elif kind == "encrypted":
        struct.pack_into("<H", raw, 6, 1)
        struct.pack_into("<H", raw, central + 8, 1)
    elif kind == "crc":
        struct.pack_into("<I", raw, central + 16, 0)
    elif kind == "empty":
        return b""
    elif kind == "prefix":
        return b"PK\x03\x04"
    elif kind == "truncated-zip":
        return bytes(raw[:-23])
    elif kind == "empty-json":
        return reference_zip(b"")
    elif kind == "bom-json":
        return reference_zip(b"\xef\xbb\xbf")
    elif kind == "invalid-utf8":
        return reference_zip(b"\xff")
    elif kind == "deep-json":
        return reference_zip(b"[" * 100000 + b"]" * 100000)
    elif kind == "huge-integer":
        return reference_zip(b"9" * 5000)
    else:
        assert kind == "invalid-deflate"
    return bytes(raw)


@pytest.mark.parametrize("pair_fails", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "invalid-deflate",
        "truncated-deflate",
        "unsupported",
        "encrypted",
        "crc",
        "empty",
        "prefix",
        "truncated-zip",
        "empty-json",
        "bom-json",
        "invalid-utf8",
        "deep-json",
        "huge-integer",
    ],
)
def test_bad_archive_reaches_pair_at_entry_point(simulated_run, monkeypatch, kind, pair_fails):
    repo, history, output, calls = simulated_run
    install_history(history, broken_zip(kind))
    if pair_fails:

        def fail(*args):
            raise gate.Invalid("paired measurement failed")

        monkeypatch.setattr(gate, "measure", fail)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == int(pair_fails)
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["history"].startswith("ineligible:")
    assert ("prepare", BASE) in calls
    assert report["outcome"] == ("failed" if pair_fails else "passed")
    assert (output / "reference.json").exists() is not pair_fails


@pytest.mark.parametrize(
    "compression",
    [
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
        zipfile.ZIP_BZIP2,
        zipfile.ZIP_LZMA,
    ],
)
def test_supported_archive_reaches_history_at_entry_point(simulated_run, compression):
    repo, history, output, calls = simulated_run
    install_history(history, reference_zip(json.dumps(saved_reference()), compression))
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "artifact"
    assert ("prepare", BASE) not in calls


CPU_BAD = [
    None,
    "",
    " ",
    "unknown",
    "N/A",
    "none",
    "null",
    "not available",
    "-",
    "\n",
    "\ud800",
    [],
    {},
    True,
    False,
    0,
    -1,
    1.5,
    float("nan"),
    float("inf"),
    10**400,
]


@pytest.mark.parametrize("field", list(CPU_AMD))
@pytest.mark.parametrize("value", CPU_BAD)
def test_incomplete_cpu_identity_uses_pair(cpu_run, field, value):
    simulated_run, set_cpu = cpu_run
    repo, history, output, calls = simulated_run
    cpu = copy.deepcopy(CPU_AMD)
    cpu[field] = value
    set_cpu(cpu)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize("field", list(CPU_AMD))
def test_missing_cpu_identity_field_uses_pair(cpu_run, field):
    simulated_run, set_cpu = cpu_run
    repo, history, output, calls = simulated_run
    cpu = copy.deepcopy(CPU_AMD)
    del cpu[field]
    set_cpu(cpu)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.fixture
def cpu_run(simulated_run, monkeypatch):
    repo, history, output, calls = simulated_run
    for key, value in {
        "ImageOS": "ubuntu26",
        "ImageVersion": "20261129.15.1",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(gate, "profile_for", PROFILE_COLLECTOR)
    # The simulated Linux runner must not depend on the host's scheduler or
    # procfs. Still collect the profile and validate each lscpu response.
    monkeypatch.setattr(gate.os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3}, raising=False)
    meminfo = repo / "meminfo"
    meminfo.write_text("MemTotal:       16777216 kB\n", encoding="ascii")

    def fixture_path(path):
        return meminfo if path == "/proc/meminfo" else Path(path)

    monkeypatch.setattr(gate, "Path", fixture_path)

    def set_cpu(cpu, *, raw=None):
        data = (
            raw
            if raw is not None
            else json.dumps(
                {"lscpu": [{"field": key, "data": value} for key, value in cpu.items()]}
            ).encode()
        )
        monkeypatch.setattr(gate, "command", lambda *args, **kwargs: data)
        profile = gate.profile_for({"dependencies": []}, repo / "tests/benchmarks")
        doc = saved_reference()
        doc["profile"] = profile
        doc["profile"]["dependencies"] = [["pytest", "9.0.2"]]
        install_history(history, archived(doc)[0])
        return profile

    return simulated_run, set_cpu


@pytest.mark.parametrize("cpu", [CPU_AMD, CPU_INTEL])
@pytest.mark.parametrize(
    "optional",
    [
        {},
        {
            "Hypervisor vendor:": "Microsoft",
            "Virtualization type:": "full",
            "Flags:": "fpu sse sse2",
            "L3 cache:": "32 MiB (1 instance)",
        },
    ],
)
def test_supported_cpu_forms_reach_history(cpu_run, cpu, optional):
    simulated_run, set_cpu = cpu_run
    repo, history, output, calls = simulated_run
    profile = set_cpu({**cpu, **optional})
    assert profile["cpu"] == {**cpu, **optional}
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "artifact"
    assert ("prepare", BASE) not in calls


@pytest.mark.parametrize("field", ["CPU family:", "Model:", "Stepping:"])
def test_zero_cpu_identifiers_are_valid(cpu_run, field):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    set_cpu({**CPU_AMD, field: "0"})
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "artifact"


@pytest.mark.parametrize(
    "field",
    [
        "CPU family:",
        "Model:",
        "Stepping:",
        "CPU(s):",
        "Thread(s) per core:",
        "Core(s) per socket:",
        "Socket(s):",
    ],
)
@pytest.mark.parametrize("value", ["-1", "0.5", " 1 ", "１", "NaN", "Infinity", "9" * 5000])
def test_unusable_cpu_numbers_use_pair(cpu_run, field, value):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    set_cpu({**CPU_AMD, field: value})
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "cpu",
    [
        {},
        {"Architecture:": "x86_64"},
        {**CPU_AMD, "Architecture:": "aarch64"},
        {**CPU_AMD, "Vendor ID:": "other"},
        {**CPU_AMD, "Model name:": "Intel Xeon 1"},
        {**CPU_AMD, "CPU(s):": "3"},
        {**CPU_AMD, "CPU(s):": "0", "Socket(s):": "0"},
    ],
)
def test_unknown_or_inconsistent_cpu_uses_pair(cpu_run, cpu):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    set_cpu(cpu)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "field",
    [
        "Hypervisor vendor:",
        "Virtualization type:",
        "Flags:",
        "L3 cache:",
    ],
)
@pytest.mark.parametrize("value", CPU_BAD)
def test_present_optional_cpu_fields_must_be_usable(cpu_run, field, value):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    set_cpu({**CPU_AMD, field: value})
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xef\xbb\xbf",
        b"\xff",
        b"null",
        b"[]",
        b"{}",
        b"true",
        b"1",
        b'"text"',
        b"[" * 100000 + b"]" * 100000,
        b'{"a":' * 100000 + b"0" + b"}" * 100000,
        b"9" * 5000,
        *[json.dumps({"lscpu": value}).encode() for value in CPU_BAD],
        *[json.dumps({"lscpu": [value]}).encode() for value in CPU_BAD],
        json.dumps({"lscpu": [{"field": "Architecture:"}]}).encode(),
        json.dumps({"lscpu": [{"field": "Architecture:", "data": "x86_64"}] * 2}).encode(),
    ],
)
def test_unreadable_cpu_metadata_uses_pair(cpu_run, raw):
    simulated_run, set_cpu = cpu_run
    repo, history, output, calls = simulated_run
    set_cpu({}, raw=raw)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize(
    "error",
    [
        OSError("lscpu unavailable"),
        gate.Invalid("lscpu exited 1"),
        subprocess.TimeoutExpired("lscpu", 900),
    ],
)
@pytest.mark.parametrize("pair_fails", [False, True])
def test_cpu_probe_failure_still_attempts_pair(cpu_run, monkeypatch, error, pair_fails):
    simulated_run, set_cpu = cpu_run
    repo, history, output, calls = simulated_run
    set_cpu(CPU_AMD)
    previous = gate.command

    def command(args, **kwargs):
        if args[0] == "lscpu":
            raise error
        return previous(args, **kwargs)

    monkeypatch.setattr(gate, "command", command)
    if pair_fails:

        def fail(*args):
            raise gate.Invalid("pair failed")

        monkeypatch.setattr(gate, "measure", fail)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == int(pair_fails)
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize("missing_side", [BASE, HEAD])
@pytest.mark.parametrize("settings_match", [False, True])
def test_pair_needs_matching_setup_but_not_historical_cpu_identity(
    simulated_run, monkeypatch, missing_side, settings_match
):
    repo, history, output, calls = simulated_run

    def profile(subject, harness):
        current = copy.deepcopy(PROFILE)
        if subject["sha"] == missing_side:
            current["cpu"] = None
        if not settings_match and subject["sha"] == BASE:
            current["settings"]["threads"] = "2"
        return current

    monkeypatch.setattr(gate, "profile_for", profile)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == int(not settings_match)
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["outcome"] == ("passed" if settings_match else "failed")
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize("name", ["AMD", "AMD unknown", "AMD EPYC ７７６３"])
def test_cpu_model_needs_a_usable_model_identifier(cpu_run, name):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    set_cpu({**CPU_AMD, "Model name:": name})
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "field", ["image", "image_version", "runner_os", "runner_arch", "os", "python"]
)
@pytest.mark.parametrize("value", ["unknown", "N/A", "\ud800", "\n"])
def test_placeholder_environment_uses_pair(simulated_run, monkeypatch, field, value):
    repo, history, output, _ = simulated_run
    profile = copy.deepcopy(PROFILE)
    profile[field] = value
    document = saved_reference()
    document["profile"] = profile
    install_history(history, archived(document)[0])
    monkeypatch.setattr(gate, "profile_for", lambda *args: profile)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize("field,value", [("runner_os", "Windows"), ("runner_arch", "ARM64")])
def test_unsupported_history_platform_uses_pair(simulated_run, monkeypatch, field, value):
    repo, history, output, _ = simulated_run
    profile = {**PROFILE, field: value}
    document = {**saved_reference(), "profile": profile}
    install_history(history, archived(document)[0])
    monkeypatch.setattr(gate, "profile_for", lambda *args: profile)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "cpu", CPU_BAD + [{"Architecture:": "x86_64"}, {**CPU_AMD, "unexpected": "value"}]
)
def test_unusable_cpu_map_cannot_authorize_history(cpu):
    profile = {**PROFILE, "cpu": cpu}
    raw, metadata = archived({**saved_reference(), "profile": profile})
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, BASE, profile)


@pytest.mark.parametrize(
    "names", [[], ["other.json"], ["reference.json", "other.json"], ["reference.json"] * 2]
)
def test_archive_entry_inventory_uses_pair(simulated_run, names):
    repo, history, output, calls = simulated_run
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as zipped:
        for name in names:
            zipped.writestr(name, json.dumps(saved_reference()))
    install_history(history, stream.getvalue())
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"
    assert ("prepare", BASE) in calls


@pytest.mark.parametrize("value", BAD + ["\ud800", 0.5])
def test_artifact_receipt_root_is_an_object(value):
    raw, _ = archived(saved_reference())
    with pytest.raises(gate.Invalid):
        gate.reference(raw, value, BASE, PROFILE)


@pytest.mark.parametrize("value", BAD + [[run_data()] * 3, [run_data()] * 5])
def test_aggregate_requires_exact_invocations(value):
    with pytest.raises(gate.Invalid):
        gate.aggregate(value)


@pytest.mark.parametrize(
    "kind",
    [
        "listing",
        "artifacts",
        "artifact",
        "workflow_run",
        "producer",
        "run_id",
        "artifact_id",
        "expired",
        "name",
        "details",
    ],
)
@pytest.mark.parametrize("value", BAD + ["\ud800", 0.5])
def test_invalid_artifact_discovery_never_downloads(tmp_path, monkeypatch, kind, value):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    artifact = {
        "id": 1,
        "name": "benchmark-baseline",
        "expired": False,
        "workflow_run": {"id": 2, "head_sha": BASE},
    }
    listing = {"artifacts": [artifact]}
    details = {
        "head_sha": BASE,
        "event": "schedule",
        "conclusion": "success",
        "path": ".github/workflows/benchmarks.yml",
    }
    if kind == "listing":
        listing = value
    elif kind == "artifacts":
        listing["artifacts"] = value
    elif kind == "artifact":
        listing["artifacts"] = [value]
    elif kind == "workflow_run":
        artifact["workflow_run"] = value
    elif kind == "run_id":
        artifact["workflow_run"]["id"] = value
    elif kind == "producer":
        artifact["workflow_run"]["head_sha"] = value
    elif kind == "artifact_id":
        artifact["id"] = value
    elif kind == "details":
        details = value
    else:
        artifact[kind] = value
    # False is the one accepted expired value; integer IDs are allowed by the
    # API discovery contract (the API decides whether each ID exists).
    if (kind == "expired" and value is False) or (
        kind in ("run_id", "artifact_id") and type(value) is int
    ):
        return
    responses = [json.dumps(listing).encode(), json.dumps(details).encode()]

    def api(args, **kwargs):
        assert not args[-1].endswith("/zip")
        return responses.pop(0)

    monkeypatch.setattr(gate, "command", api)
    gate.fetch_history(tmp_path, tmp_path / "history", BASE)
    assert "reason" in gate.read_json(tmp_path / "history/receipt.json")
    assert not (tmp_path / "history/reference.zip").exists()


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
    "field", ["benchmarks", "row", "fullname", "stats", "median", "data", "sample"]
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
        "missing-median",
        "missing-data",
        "short-data",
        "wrong-median",
        "surrogate",
    ],
)
@pytest.mark.parametrize("absolute", [False, True])
def test_incomplete_or_inconsistent_measurements(change, absolute):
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
        row["stats"]["median"] *= 2
    with pytest.raises(gate.Invalid):
        gate.measurements(doc, absolute=absolute)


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


@pytest.mark.parametrize("failure", [FileNotFoundError, PermissionError, IsADirectoryError])
def test_read_json_io_normalizes_errors(tmp_path, monkeypatch, failure):
    path = tmp_path / "reference.json"
    calls = []
    error = failure("read failed")

    def denied(path):
        calls.append(path)
        raise error

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(gate.Invalid, match="cannot read reference.json") as caught:
        gate.read_json(path)
    assert calls == [path]
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    "ratio,regression", [(1, False), (1.04, False), (1.05, False), (1.06, True)]
)
def test_median_boundary(ratio, regression):
    result = gate.compare([run_data()] * 4, [run_data(0.01 * ratio)] * 4)
    assert bool(result["regressions"]) is regression


def test_single_outlier_sample_does_not_trip_median_comparison():
    """One slow sample (e.g. a 500us jitter spike on a ~7us benchmark) must not
    falsely trip the 5% gate, while a true sustained regression still fails."""
    baseline_s = 7e-6
    first_case = next(iter(gate.CASES))
    steady_samples = {case: [baseline_s] * 100 for case in gate.CASES}
    base_runs = [run_data_from_samples(steady_samples) for _ in range(4)]

    # Single outlier sample in one invocation (mean would jump ~70% for that
    # invocation and ~17.6% across the four invocations, failing the old mean gate).
    outlier_samples = {
        case: ([baseline_s] * 99 + [500e-6] if case == first_case else [baseline_s] * 100)
        for case in gate.CASES
    }
    candidate_single_outlier = [
        run_data_from_samples(outlier_samples),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
    ]
    result = gate.compare(base_runs, candidate_single_outlier)
    assert result["regressions"] == []
    assert result["ratios"][first_case] == pytest.approx(1.0)

    # Even one slow sample in every invocation does not move the median.
    candidate_repeated_outlier = [run_data_from_samples(outlier_samples) for _ in range(4)]
    result_repeated = gate.compare(base_runs, candidate_repeated_outlier)
    assert result_repeated["regressions"] == []
    assert result_repeated["ratios"][first_case] == pytest.approx(1.0)

    # One noisy invocation out of four also does not trip the cross-run median.
    slow_invocation = {
        case: ([baseline_s * 2.0] * 100 if case == first_case else [baseline_s] * 100)
        for case in gate.CASES
    }
    candidate_noisy_run = [
        run_data_from_samples(slow_invocation),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
    ]
    result_noisy = gate.compare(base_runs, candidate_noisy_run)
    assert result_noisy["regressions"] == []
    assert result_noisy["ratios"][first_case] == pytest.approx(1.0)

    # A true sustained >5% regression across samples still fails the gate.
    regressed_samples = {
        case: ([baseline_s * 1.06] * 100 if case == first_case else [baseline_s] * 100)
        for case in gate.CASES
    }
    candidate_regressed = [run_data_from_samples(regressed_samples) for _ in range(4)]
    result_regressed = gate.compare(base_runs, candidate_regressed)
    assert result_regressed["regressions"] == [first_case]
    assert result_regressed["ratios"][first_case] == pytest.approx(1.06)


def test_absolute_p95_still_blocks_even_when_relative_comparison_passes():
    with pytest.raises(gate.Invalid, match="absolute p95"):
        gate.compare([run_data(0.03)] * 4, [run_data(0.03)] * 4)


def test_absolute_p95_still_blocks_when_median_is_unchanged():
    """Tail latency above the hard p95 limit fails even if the median stays flat."""
    baseline_s = 7e-6
    first_case = next(iter(gate.CASES))
    steady_samples = {case: [baseline_s] * 100 for case in gate.CASES}
    base_runs = [run_data_from_samples(steady_samples) for _ in range(4)]
    tail_breach_samples = {
        case: ([baseline_s] * 94 + [0.035] * 6 if case == first_case else [baseline_s] * 100)
        for case in gate.CASES
    }
    candidate_runs = [
        run_data_from_samples(tail_breach_samples),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
        run_data_from_samples(steady_samples),
    ]
    with pytest.raises(gate.Invalid, match="absolute p95"):
        gate.compare(base_runs, candidate_runs)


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
    # Exercise optional offline history independently of the host CI event.
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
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


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_supported_reference_generation(simulated_run, monkeypatch, event):
    repo, history, output, calls = simulated_run
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    assert gate.run_comparison(repo, "", HEAD, history, output) == 0
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "reference-generation"
    assert report["outcome"] == "passed"
    assert ("prepare", HEAD) in calls
    assert ("prepare", BASE) not in calls
    measured = [call for call in calls if call[0] == "measure"]
    assert len(measured) == 5
    assert all(call[1] == HEAD for call in measured)
    assert "warmup" in measured[0][2]
    saved = gate.read_json(output / "reference.json")
    assert saved["sha"] == HEAD
    assert len(saved["runs"]) == 4


@pytest.mark.parametrize("valid_history", [False, True])
def test_supported_pull_request_pair(simulated_run, monkeypatch, valid_history):
    repo, history, output, calls = simulated_run
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    if valid_history:
        install_history(history, archived(saved_reference())[0])
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    report = gate.read_json(output / "comparison.json")
    assert report["history"].startswith("disabled:")
    assert not (output / "accepted-reference.json").exists()
    assert report["mode"] == "paired"
    assert report["outcome"] == "passed"
    assert ("prepare", BASE) in calls and ("prepare", HEAD) in calls
    measured = [call for call in calls if call[0] == "measure"]
    assert len(measured) == 10
    assert {call[1] for call in measured[:2]} == {BASE, HEAD}
    assert all("warmup" in call[2] for call in measured[:2])
    assert [call[1] for call in measured[2:]] == [
        BASE if name == "base" else HEAD for name in gate.ORDER
    ]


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
    bash = workflow_bash()
    assert bash, "bash is required to run workflow steps"
    env = dict(
        os.environ, BASE_SHA=BASE, HEAD_SHA=HEAD, GITHUB_OUTPUT=(tmp_path / "outputs").as_posix()
    )
    python = shlex.quote(Path(sys.executable).as_posix())
    shell = comparison["run"].replace("python scripts/", f"{python} scripts/")
    result = subprocess.run([bash, "-e", "-c", shell], cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode == 0
    assert (tmp_path / "outputs").read_text() == f"status={status}\n"
    env.update(COMPILE_STATUS="0", COMPARISON_STATUS=str(status))
    result = subprocess.run(
        [bash, "-e", "-c", final["run"]], cwd=tmp_path, env=env, capture_output=True
    )
    assert result.returncode == (0 if status == 0 else 1)


@pytest.mark.parametrize("level", ["reference", "invocation", "row", "stats"])
@pytest.mark.parametrize("depth", [100, 950, 1500])
def test_deep_finite_metadata_uses_complete_pair(simulated_run, level, depth):
    repo, history, output, calls = simulated_run
    payload = metadata_payload(level, '{"x":[' * depth + "0" + "]}" * depth)
    install_history(history, reference_zip(payload))
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["history"].startswith("ineligible:")
    assert len([call for call in calls if call[0] == "measure"]) == 10
    assert not (output / "accepted-reference.json").exists()


@pytest.mark.parametrize("depth", [1, 100, 950, 1500])
def test_non_string_discovery_digest_is_ineligible(tmp_path, monkeypatch, depth):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    listing = (
        '{"artifacts":[{"id":12,"name":"benchmark-baseline","expired":false,'
        f'"workflow_run":{{"id":34,"head_sha":"{BASE}"}},"digest":'
        + "[" * depth
        + "0"
        + "]" * depth
        + "}]}"
    )
    calls = []

    def api(args, **kwargs):
        calls.append(args)
        return listing.encode()

    monkeypatch.setattr(gate, "command", api)
    gate.fetch_history(tmp_path, tmp_path / "history", BASE)
    assert len(calls) == 1
    assert "reason" in gate.read_json(tmp_path / "history/receipt.json")
    assert not (tmp_path / "history/reference.zip").exists()


def test_pr_single_case_regression_with_valid_history(simulated_run, monkeypatch):
    repo, history, output, _ = simulated_run
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    install_history(history, archived(saved_reference())[0])

    def measure(subject, label, output):
        data = run_data()
        if subject["sha"] == HEAD:
            data["benchmarks"][0] = run_data(0.0106)["benchmarks"][0]
        return data

    monkeypatch.setattr(gate, "measure", measure)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 1
    report = gate.read_json(output / "comparison.json")
    assert report["mode"] == "paired"
    assert report["regressions"] == [next(iter(gate.CASES))]
    assert not (output / "reference.json").exists()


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
            "not math.isclose(median, actual, rel_tol=1e-9, abs_tol=0)",
            "False",
            lambda d: d["benchmarks"][0]["stats"].update(median=0.02),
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


@pytest.mark.parametrize("field", ["median", "data"])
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


@pytest.mark.parametrize("value", [0, -0.0, -1, True, False, float("inf"), float("nan"), 10**400])
def test_measurements_reject_consistently_invalid_median_and_samples(value):
    with pytest.raises(gate.Invalid):
        gate.measurements(run_data(value))


@pytest.mark.parametrize("value", ["ubuntu\n26", "ubuntu\t26", " "])
def test_profile_text_is_printable_and_nonblank(simulated_run, monkeypatch, value):
    repo, history, output, _ = simulated_run
    profile = {**PROFILE, "image": value}
    install_history(history, archived({**saved_reference(), "profile": profile})[0])
    monkeypatch.setattr(gate, "profile_for", lambda *args: profile)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize(
    "extra",
    [
        None,
        [],
        "text",
        {"field": []},
        {"field": None},
        {"data": "missing"},
        {"field": "CPU(s):", "data": "4"},
    ],
)
def test_unreadable_cpu_row_after_complete_identity_uses_pair(cpu_run, extra):
    simulated_run, set_cpu = cpu_run
    repo, history, output, _ = simulated_run
    rows = [{"field": key, "data": value} for key, value in CPU_AMD.items()]
    set_cpu({}, raw=json.dumps({"lscpu": [*rows, extra]}).encode())
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 0
    assert gate.read_json(output / "comparison.json")["mode"] == "paired"


@pytest.mark.parametrize("sha", ["a" * 39, "a" * 41, "A" * 40, "g" * 40, "０" * 40])
def test_reference_requires_valid_base_even_when_all_sha_fields_agree(sha):
    raw, metadata = archived({**saved_reference(), "sha": sha})
    metadata["head_sha"] = sha
    with pytest.raises(gate.Invalid):
        gate.reference(raw, metadata, sha, PROFILE)


def test_prepare_refuses_symbolic_subject_before_any_command(tmp_path, monkeypatch):
    def command(*args, **kwargs):
        pytest.fail("invalid subject reached execution")

    monkeypatch.setattr(gate, "command", command)
    with pytest.raises(gate.Invalid, match="subject SHA"):
        gate.prepare(tmp_path, "main", tmp_path / "base", tmp_path, tmp_path, tmp_path)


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


@pytest.mark.parametrize("operation", ["copy", "write"])
def test_setup_io_failure_is_explicit(simulated_run, monkeypatch, operation):
    repo, history, output, calls = simulated_run

    def denied(*args, **kwargs):
        raise OSError("setup storage unavailable")

    if operation == "copy":
        monkeypatch.setattr(gate.shutil, "copyfile", denied)
    else:
        monkeypatch.setattr(Path, "write_bytes", denied)
    assert gate.run_comparison(repo, BASE, HEAD, history, output) == 1
    report = gate.read_json(output / "comparison.json")
    assert report["error"] == "setup storage unavailable"
    assert report["outcome"] == "failed"
    assert calls == []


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
