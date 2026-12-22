"""A failure of the product must fail the macOS smoke job."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github" / "workflows" / "macos-smoke.yml").read_text(encoding="utf-8")

SMOKE = "Run the packaged command outside the checkout"
TESTS = "Run platform tests from the checkout"
# The handler of the exit ends the programs and then keeps the exit code.
CLEANUP = re.compile(r"^finish\(\) \{\n  code=\$\?\n.*?^  exit \"\$code\"\n\}\n", re.M | re.S)
IGNORES_A_FAILURE = re.compile(
    r"\|\||;|\bset \+|\bexit 0|\btrap (?!finish EXIT$)|&$|^\s*!|PYTEST_ADDOPTS|--co\b", re.M
)
ALLOWED_LINES = (
    '"$python" provider.py > provider.log 2>&1 &',
    "for _ in $(seq 50); do",
    "[ -f provider-port.txt ] && break",
    'if kill -0 "$pid" 2> /dev/null; then',
    'if curl -s --max-time 5 "$proxy/health"; then',
)


def _problems(text: str) -> list[str]:
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    (job,) = workflow["jobs"].values()
    steps = {step.get("name", step.get("uses")): step for step in job["steps"]}
    found = []
    if set(workflow) != {"name", "on", "permissions", "concurrency", "jobs"}:
        found.append("workflow keys")
    if set(job) != {"name", "runs-on", "timeout-minutes", "strategy", "defaults", "steps"}:
        found.append("job keys")
    if job["defaults"] != {"run": {"shell": "bash"}}:
        found.append("shell")  # `shell: bash` also makes a failure inside a pipe count.
    if set(steps[SMOKE]) != {"name", "run"}:
        found.append("smoke keys")
    if set(steps[TESTS]) != {"name", "if", "run"}:
        found.append("test keys")
    if steps[TESTS].get("if") != "${{ !cancelled() && steps.guard.outcome == 'success' }}":
        found.append("test condition")
    if steps["Refuse connections of Python off this computer"].keys() != {"name", "id", "run"}:
        found.append("guard keys")
    for name in (SMOKE, TESTS):
        script = CLEANUP.sub("", steps[name]["run"], count=1)
        # Programs in another language, and one-line programs, are not shell.
        script = re.sub(r"<<'PY'\n.*?^PY$", "", script, flags=re.M | re.S)
        script = re.sub(r"-c '[^'\n]*'", "", script)
        lines = [line for line in script.splitlines() if line.strip() not in ALLOWED_LINES]
        found += [f"{name}: {line}" for line in lines if IGNORES_A_FAILURE.search(line)]
    return found


def test_a_failure_of_the_product_fails_the_job() -> None:
    assert _problems(TEXT) == []


@pytest.mark.parametrize(
    "old, new",
    [
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        continue-on-error: true\n"),
        (f"- name: {TESTS}\n", f"- name: {TESTS}\n        continue-on-error: true\n"),
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        if: false\n"),
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        shell: bash +e {{0}}\n"),
        ("    timeout-minutes: 15\n", "    timeout-minutes: 15\n    continue-on-error: true\n"),
        ("!cancelled() &&", "false &&"),
        ("        shell: bash\n", "        shell: sh {0}\n"),
        ('"$tokenpak" doctor\n', '"$tokenpak" doctor || true\n'),
        ('"$tokenpak" doctor\n', "set +e\n"),
        ('"$tokenpak" doctor\n', '"$tokenpak" doctor &\n'),
        ('  exit "$code"\n', "  exit 0\n"),
        ("test_durable_reservations.py", "test_durable_reservations.py || true"),
        ("--durations=10", "--co"),
    ],
)
def test_a_change_that_ignores_a_failure_is_found(old: str, new: str) -> None:
    assert TEXT.count(old) == 1
    assert _problems(TEXT.replace(old, new)) != []


def test_a_change_of_a_server_starts_the_job() -> None:
    paths = yaml.load(TEXT, Loader=yaml.BaseLoader)["on"]["pull_request"]["paths"]
    assert {"tokenpak/proxy/server.py", "tokenpak/telemetry/monitoring/server.py"} <= set(paths)
