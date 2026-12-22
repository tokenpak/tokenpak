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
STEPS = [
    "actions/checkout",
    "actions/setup-python",
    "Build wheel from checked-out commit",
    "Install wheel into clean environment",
    "Refuse connections of Python off this computer",
    SMOKE,
    TESTS,
]
# The handler of the exit ends the programs and then keeps the exit code.
CLEANUP = """finish() {
  code=$?
  trap - EXIT
  "$tokenpak" stop --force || true
  kill "$provider" || true
  if [ "$code" -ne 0 ]; then
    cat provider.log || true
    "$tokenpak" logs || true
  fi
  exit "$code"
}
trap finish EXIT
"""
COMMANDS = {
    '"$tokenpak" --version | tee version.txt',
    'grep -F "$version" version.txt',
    '"$tokenpak" --help > help.txt',
    'grep -F "start" help.txt',
    '"$tokenpak" doctor',
    '"$tokenpak" start',
    'kill -0 "$pid"',
    'curl -fsS --max-time 10 "$proxy/health" > health.json',
    'curl -fsS --max-time 60 "$proxy/v1/messages" \\',
    "printf '/v1/messages claude-sonnet-4-5\\n' | diff - provider-requests.txt",
    '"$tokenpak" stop',
    'if kill -0 "$pid" 2> /dev/null; then',
    'if curl -s --max-time 5 "$proxy/health"; then',
}
PYTEST = (
    'PYTHONPATH="$RUNNER_TEMP/test-tools" "$RUNNER_TEMP/smoke-venv/bin/python" '
    "-m pytest -q -rfEs --tb=short --durations=10"
)
TEST_FILES = """
    tests/test_clean_stop.py
    tests/test_lifecycle.py
    tests/test_start_outside_project.py
    tests/test_paths.py
    tests/test_cache_store_multiprocess.py
    tests/licensing/test_license_write_lock.py
    tests/licensing/test_license_is_written_owner_only.py
    tests/companion/test_launcher.py
    tests/companion/test_codex_launcher.py
    tests/companion/test_codex_session_home.py
    tests/companion/test_codex_state_lock.py
    tests/cli/test_maintenance_platform.py
    tests/cli/test_home_migrate.py
    tests/proxy/test_locked_ledger.py
    tests/proxy/test_sqlite_connection_cleanup.py
    tests/proxy/spend_guard/test_durable_reservations.py
""".split()
IGNORES_A_FAILURE = re.compile(r"\|\||;|\bset \+|\bexit 0|\btrap (?!finish EXIT$)|&$|^\s*!", re.M)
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
    if [name.partition("@")[0] for name in steps] != STEPS:
        found.append("steps")
    for step in job["steps"]:
        if "uses" in step and not re.search(r"@[0-9a-f]{40}$", step["uses"]):
            found.append(f"action without a commit: {step['uses']}")
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "GITHUB_ENV", "GITHUB_PATH", "BASH_ENV"):
        if name in text:
            found.append(name)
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
    if CLEANUP not in steps[SMOKE]["run"]:
        found.append("cleanup")
    commands = {line.strip() for line in steps[SMOKE]["run"].splitlines()}
    found += sorted(COMMANDS - commands)
    tests = steps[TESTS]["run"].replace("\\\n", " ").splitlines()
    if len(tests) != 2 or tests[1].split() != [*PYTEST.split(), *TEST_FILES]:
        found.append("selected tests")
    for name in (SMOKE, TESTS):
        script = steps[name]["run"].replace(CLEANUP, "")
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
        ("--durations=10", "--durations=10 -k test_paths"),
        ("            tests/companion/test_codex_session_home.py \\\n", ""),
        ('          "$tokenpak" stop\n', ""),
        ("code=$?\n", "code=0\n"),
        ('  exit "$code"\n', '  code=0\n            exit "$code"\n'),
        ("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "actions/checkout@v7"),
        (
            f"- name: {TESTS}\n",
            '- name: More\n        run: echo "PYTEST_ADDOPTS=--co" >> "$GITHUB_ENV"\n'
            f"      - name: {TESTS}\n",
        ),
        (
            "    steps:\n",
            "    steps:\n      - name: More\n        run: echo PYTEST_ADDOPTS=--co > pytest.txt\n",
        ),
    ],
)
def test_a_change_that_ignores_a_failure_is_found(old: str, new: str) -> None:
    assert TEXT.count(old) == 1
    assert _problems(TEXT.replace(old, new)) != []


def test_a_change_of_a_server_starts_the_job() -> None:
    paths = yaml.load(TEXT, Loader=yaml.BaseLoader)["on"]["pull_request"]["paths"]
    assert {"tokenpak/proxy/server.py", "tokenpak/telemetry/monitoring/server.py"} <= set(paths)
