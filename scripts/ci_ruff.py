"""Run the Ruff checks of CI with the version pinned in the dev extra."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "pyproject.toml"
CHECKS = (
    ("format", "--check", "tokenpak/", "tests/"),
    (
        "check",
        "tokenpak/",
        "tests/",
        "--select=E,F,W,I",
        "--ignore=E501,E701,E702,E402,E741,F841",
    ),
)


def run_checks(command):
    results = [subprocess.run([*command, *check], cwd=ROOT).returncode for check in CHECKS]
    return next((code for code in results if code), 0)


def main(runner=None):
    """Run the checks. ``runner`` is "uvx" or "venv"; by default uvx when it works."""
    pins = re.findall(
        r"^\s+[\"'](ruff\b(?!-)[^\"']*)[\"'],?\s*(?:#.*)?$",
        PROJECT.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if len(pins) != 1 or not re.fullmatch(r"ruff==\d+(\.\d+)+", pins[0]):
        sys.exit("Expected one exact Ruff pin in the dev extra in pyproject.toml.")
    (pin,) = pins
    print(f"Running CI checks with {pin}", flush=True)

    uvx = shutil.which("uvx") if runner != "venv" else None
    if uvx:
        command = [uvx, "--from", pin, "ruff"]
        if subprocess.run([*command, "--version"], cwd=ROOT).returncode == 0:
            return run_checks(command)
    if runner == "uvx":
        sys.exit("uvx is missing or could not run the pinned Ruff.")

    with tempfile.TemporaryDirectory(prefix="tokenpak-ruff-") as directory:
        subprocess.run([sys.executable, "-m", "venv", directory], check=True, cwd=ROOT)
        bin_dir = Path(directory) / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check", pin],
            check=True,
            cwd=ROOT,
        )
        return run_checks([str(python), "-I", "-m", "ruff"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", choices=("uvx", "venv"), help="use only this way to get Ruff")
    try:
        sys.exit(main(parser.parse_args().runner))
    except subprocess.CalledProcessError as error:
        sys.exit(f"Could not install the pinned Ruff in a temporary environment: {error}")
