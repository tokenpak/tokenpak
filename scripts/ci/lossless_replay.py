"""Compare a base checkout and a proposed merge on the same offline contract.

The controller reads only the golden fixtures from its own checkout.
Each implementation runs in a fresh interpreter and disposable home. No prompts,
responses, traces or diagnostics from the implementation enter the report.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.lossless_spec import COUNT, cases

BATCHES = 5


def offline(event: str, _args: tuple[object, ...]) -> None:
    if event.startswith(("socket.", "subprocess.")):
        raise OSError("Offline contract")


def worker(tree: Path) -> None:
    sys.addaudithook(offline)
    sys.path.insert(0, str(tree))
    from tokenpak.cli.commands import compress_cmd as implementation

    expected = tree / "tokenpak/cli/commands/compress_cmd.py"
    if Path(implementation.__file__).resolve() != expected or not expected.is_file():
        raise ValueError("Wrong implementation")
    samples = json.load(sys.stdin)
    rows = []
    for raw in samples:
        report = implementation.compress(raw)
        output = report.compressed
        rows.append(
            [
                output,
                getattr(report, "lossless", None),
                getattr(report, "lost_lines", None),
                report.dedup_turns_removed,
                report.original_chars,
                report.compressed_chars,
                report.original_tokens,
                report.compressed_tokens,
                implementation.compress(output).compressed,
            ]
        )
    # Measure complete warm batches without interpreter startup, imports or output I/O.
    elapsed = []
    for _ in range(BATCHES):
        start = time.perf_counter_ns()
        for raw in samples:
            implementation.compress(raw)
        elapsed.append(time.perf_counter_ns() - start)
    json.dump({"rows": rows, "batches": elapsed}, sys.stdout)


def observe(tree: Path, corpus: bytes) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="offline-contract-") as directory:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR") if k in os.environ}
        for key in (
            "HOME",
            "USERPROFILE",
            "TEMP",
            "TMP",
            "TMPDIR",
            "TOKENPAK_HOME",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
        ):
            env[key] = directory
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                "--worker",
                str(tree.resolve()),
            ],
            input=corpus,
            cwd=directory,
            env=env,
            capture_output=True,
            timeout=30,
            check=True,
        )
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("Invalid worker output")
    return data


def verify(data: dict[str, Any], label: str) -> int:
    rows = data["rows"]
    if not isinstance(rows, list) or len(rows) != COUNT:
        raise ValueError("Incomplete run")
    measurements = data["batches"]
    if (
        not isinstance(measurements, list)
        or len(measurements) != BATCHES
        or any(type(n) is not int or n <= 0 for n in measurements)
    ):
        raise ValueError("Invalid measurement")
    tokens = 0
    for i, ((raw, expected), row) in enumerate(zip(cases(), rows, strict=True)):
        # The CLI reports a character-based token estimate, not a provider tokenizer.
        original = max(1, len(raw) // 4)
        compressed = max(1, len(expected) // 4)
        if (
            not isinstance(row, list)
            or len(row) != 9
            or row[1] is not True
            or not all(type(n) is int for n in row[2:8])
            or row
            != [expected, True, 0, 0, len(raw), len(expected), original, compressed, expected]
        ):
            print(f"Lossless contract failed on {label}, corpus case {i}.")
            raise ValueError("Unexpected output")
        tokens += compressed
    duration = int(median(measurements))
    print(
        f"{label} passed {COUNT} cases. Estimated tokens = {tokens}. "
        f"Median batch = {duration / 1_000_000:.2f} ms."
    )
    return duration


def compare(base: Path, candidate: Path, corpus: bytes, *, reverse: bool = False) -> bool:
    if reverse:
        new, old = observe(candidate, corpus), observe(base, corpus)
    else:
        old, new = observe(base, corpus), observe(candidate, corpus)
    before = verify(old, "base")
    after = verify(new, "merge")
    if old["rows"] != new["rows"]:
        raise ValueError("Differential mismatch")
    print(f"Runtime change = {(after / before - 1) * 100:+.1f}%.")
    return after * 10 <= before * 11


def main() -> int:
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--worker":
            worker(Path(sys.argv[2]))
            return 0
        base, candidate = map(Path, sys.argv[1:])
        corpus = json.dumps([raw for raw, _ in cases()]).encode("ascii")
        if not compare(base, candidate, corpus):
            print("Checking the slowdown again in reverse order.")
            if not compare(base, candidate, corpus, reverse=True):
                print("::error::Median runtime exceeded the base by more than 10% twice.")
                return 1
        print("No output or token estimate differences.")
        return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        print("::error::Lossless replay failed or did not finish.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
