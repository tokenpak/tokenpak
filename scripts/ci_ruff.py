"""Run Ruff with the version pinned in the project's dev extra."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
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


def run_checks(command, checks):
    results = [subprocess.run([*command, *check], cwd=ROOT).returncode for check in checks]
    return next((code for code in results if code), 0)


def ruff_pin(project_file):
    with project_file.open("rb") as source:
        dev = tomllib.load(source)["project"]["optional-dependencies"]["dev"]
    requirements = [
        requirement for requirement in dev if re.match(r"(?i)^ruff\b(?![-.])", requirement.strip())
    ]
    if len(requirements) != 1 or not re.fullmatch(r"ruff==[0-9]+\.[0-9]+\.[0-9]+", requirements[0]):
        sys.exit("Expected one exact Ruff pin in the pyproject.toml dev extra.")
    return requirements[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hook", nargs="?", choices=("check", "format"))
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    if args.hook and not args.files:
        parser.error("a hook requires at least one file")

    checks = CHECKS
    if args.hook == "check":
        checks = (
            ("check", "--force-exclude", "--fix", "--exit-non-zero-on-fix", "--", *args.files),
        )
    elif args.hook == "format":
        checks = (("format", "--force-exclude", "--", *args.files),)

    pin = ruff_pin(ROOT / "pyproject.toml")
    print(f"Running Ruff with {pin}", flush=True)

    if uvx := shutil.which("uvx"):
        command = [uvx, "--from", pin, "ruff"]
        if subprocess.run([*command, "--version"], cwd=ROOT).returncode == 0:
            return run_checks(command, checks)

    with tempfile.TemporaryDirectory(prefix="tokenpak-ruff-") as directory:
        subprocess.run([sys.executable, "-m", "venv", directory], check=True, cwd=ROOT)
        bin_dir = Path(directory) / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check", pin],
            check=True,
            cwd=ROOT,
        )
        return run_checks([str(python), "-I", "-m", "ruff"], checks)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        sys.exit(f"Could not install the pinned Ruff in a temporary environment: {error}")
