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
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None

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
    try:
        with project_file.open("rb") as source:
            dev = tomllib.load(source)["project"]["optional-dependencies"]["dev"]
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit(
            "Expected a readable pyproject.toml with a dev extra containing one exact Ruff pin."
        )
    if not isinstance(dev, list) or not all(isinstance(item, str) for item in dev):
        sys.exit("Expected a list of dependency strings in the pyproject.toml dev extra.")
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
    try:
        for filename in args.files:
            filename.encode("utf-8")
    except UnicodeEncodeError:
        parser.error("files must contain UTF-8 encodable paths")

    # A standalone Python 3.10 interpreter need not have the project's deps.
    # Bootstrap the TOML reader outside that interpreter, then retry unchanged.
    if tomllib is None:
        with tempfile.TemporaryDirectory(prefix="tokenpak-tomli-") as directory:
            subprocess.run([sys.executable, "-m", "venv", directory], check=True, cwd=ROOT)
            bin_dir = Path(directory) / ("Scripts" if os.name == "nt" else "bin")
            python = bin_dir / ("python.exe" if os.name == "nt" else "python")
            subprocess.run(
                [str(python), "-m", "pip", "install", "--disable-pip-version-check", "tomli"],
                check=True,
                cwd=ROOT,
            )
            return subprocess.run(
                [str(python), "-I", str(Path(__file__).resolve()), *sys.argv[1:]], cwd=ROOT
            ).returncode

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
