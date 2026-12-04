"""Run the pre-push Ruff checks with the version pinned in CI."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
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


def main():
    pins = re.findall(
        r"^\s+pip install [\"']?(ruff==[\w.]+)[\"']?\s*$",
        WORKFLOW.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if len(pins) != 1:
        sys.exit("Expected one exact Ruff pin on the pip install line in ci.yml.")
    (pin,) = pins
    print(f"Running CI checks with {pin}", flush=True)

    if uvx := shutil.which("uvx"):
        command = [uvx, "--from", pin, "ruff"]
        if subprocess.run([*command, "--version"], cwd=ROOT).returncode == 0:
            print("Ruff runner: uvx", flush=True)
            return run_checks(command)

    print("Ruff runner: venv", flush=True)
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
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        sys.exit(f"Could not install the pinned Ruff in a temporary environment: {error}")
