"""A failure of the product must fail the macOS smoke job."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from tests.ci._bash import workflow_bash

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github" / "workflows" / "macos-smoke.yml").read_text(encoding="utf-8")

SMOKE = "Run the packaged command outside the checkout"
TESTS = "Run platform tests from the checkout"
# The whole workflow. ``run`` is the SHA-256 of the script, and an action can have any commit.
# Before you change a value here, check that each failure of a script still fails its step.
EXPECTED = {
    "name": "macOS packaged smoke",
    "on": {
        "pull_request": {
            "paths": [
                ".github/workflows/macos-smoke.yml",
                "pyproject.toml",
                "MANIFEST.in",
                "scripts/release/upgrade_rehearsal.py",
                "tokenpak/__init__.py",
                "tokenpak/__main__.py",
                "tokenpak/_cli_core.py",
                "tokenpak/_paths.py",
                "tokenpak/_python_spawn.py",
                "tokenpak/cli/__init__.py",
                "tokenpak/cli/main.py",
                "tokenpak/companion/launcher.py",
                "tokenpak/companion/codex/**",
                "tokenpak/core/runtime/**",
                "tokenpak/platform/**",
                "tokenpak/proxy/server.py",
                "tokenpak/telemetry/monitoring/server.py",
            ]
        },
        "workflow_dispatch": {
            "inputs": {
                "ref": {
                    "description": "Branch, tag or commit to test (default is the selected branch)",
                    "required": "false",
                    "type": "string",
                }
            }
        },
    },
    "permissions": {"contents": "read"},
    "concurrency": {
        "group": "${{ github.workflow }}-${{ inputs.ref || github.ref }}",
        "cancel-in-progress": "true",
    },
    "jobs": {
        "macos-smoke": {
            "name": "Packaged command (${{ matrix.system || 'macOS' }}, Python ${{ matrix.python-version }})",
            "runs-on": "${{ matrix.runner || 'macos-latest' }}",
            "timeout-minutes": "25",
            "strategy": {
                "fail-fast": "false",
                "matrix": {
                    "python-version": ["3.11", "3.13"],
                    "include": [
                        {"python-version": "3.12", "system": "Linux", "runner": "ubuntu-latest"}
                    ],
                },
            },
            "defaults": {"run": {"shell": "bash"}},
            "steps": [
                {
                    "uses": "actions/checkout@<commit>",
                    "with": {"ref": "${{ inputs.ref }}", "persist-credentials": "false"},
                },
                {
                    "uses": "actions/setup-python@<commit>",
                    "with": {"python-version": "${{ matrix.python-version }}"},
                },
                {
                    "name": "Build wheel from checked-out commit",
                    "run": "c3ed8ce1023f28ba49d4e1db6883bf92bd200a57bcc93e833945a47a7356625c",
                },
                {
                    "name": "Install wheel into clean environment",
                    "run": "391fdf925bae8e0d3300a5234e988b3f97dba02d9a0f9c542a027d937150928d",
                },
                {
                    "name": "Refuse connections of Python off this computer",
                    "id": "guard",
                    "run": "5fef59158f243298e83b7b3d206fc162fd201ba0109b419df86d6b8b3c54ca25",
                },
                {
                    "name": "Run the packaged command outside the checkout",
                    "run": "cce8eadcfa58b5cc2e2b039542f3d68c8931a034c202fe2add9115a96ec89ff8",
                },
                {
                    "name": "Rehearse the upgrade and the downgrade",
                    "timeout-minutes": "12",
                    "run": "71c289a8e3c4cf8a0e57f2b5f752efcac3bdaa4f0aa51bf75f2225ed212d7049",
                },
                {
                    "name": "Upload the result of the rehearsal",
                    "if": "${{ !cancelled() }}",
                    "uses": "actions/upload-artifact@<commit>",
                    "with": {
                        "name": "upgrade-rehearsal-${{ runner.os }}-py${{ matrix.python-version }}",
                        "path": "upgrade-rehearsal.json",
                        "if-no-files-found": "ignore",
                    },
                },
                {
                    "name": "Run platform tests from the checkout",
                    "if": "${{ !cancelled() && steps.guard.outcome == 'success' }}",
                    "run": "63b02b636c2a3dd07a14ec102b144683b97d1f3ff668e243a0fa8811ef46a85c",
                },
            ],
        }
    },
}


def _differences(expected: object, actual: object, where: str = "") -> list[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        keys = [*expected, *(key for key in actual if key not in expected)]
        pairs = [(key, expected.get(key), actual.get(key)) for key in keys]
    elif isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        pairs = [(index, *pair) for index, pair in enumerate(zip(expected, actual))]
    else:
        return [] if expected == actual else [f"{where}: {actual!r}, not {expected!r}"]
    return [line for key, *pair in pairs for line in _differences(*pair, f"{where}/{key}")]


def _problems(text: str) -> list[str]:
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if "run" in step:
                step["run"] = sha256(step["run"].encode()).hexdigest()
            if "uses" in step:
                action, commit = re.fullmatch(r"([^@]*)@(.*)", step["uses"], re.S).groups()
                pinned = re.fullmatch(r"[0-9a-f]{40}", commit)
                step["uses"] = f"{action}@{'<commit>' if pinned else 'not a commit: ' + commit}"
    return _differences(EXPECTED, workflow)


def test_the_workflow_is_the_one_that_was_checked() -> None:
    assert _problems(TEXT) == []


CHECKOUT = re.search(r"actions/checkout@\S+", TEXT).group()
STILL_RUNS = '            echo "::error::The proxy process still runs after stop."\n'
STILL_ANSWERS = '            echo "::error::The proxy still answers after stop."\n'


@pytest.mark.parametrize(
    "old, new",
    [
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        continue-on-error: true\n"),
        (f"- name: {TESTS}\n", f"- name: {TESTS}\n        continue-on-error: true\n"),
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        if: false\n"),
        (f"- name: {SMOKE}\n", f"- name: {SMOKE}\n        shell: bash +e {{0}}\n"),
        ("    timeout-minutes: 25\n", "    timeout-minutes: 25\n    continue-on-error: true\n"),
        ("!cancelled() &&", "false &&"),
        ("--output upgrade-rehearsal.json\n", "--output upgrade-rehearsal.json || true\n"),
        ("        timeout-minutes: 12\n", "        continue-on-error: true\n"),
        ("        shell: bash\n", "        shell: sh {0}\n"),
        ('"$tokenpak" doctor\n', '"$tokenpak" doctor || true\n'),
        ('"$tokenpak" doctor\n', "set +e\n"),
        ('"$tokenpak" doctor\n', '"$tokenpak" doctor &\n'),
        ('  exit "$code"\n', "  exit 0\n"),
        ("test_durable_reservations.py", "test_durable_reservations.py || true"),
        ("--durations=10", "--co"),
        ("-o addopts= ", ""),
        ('int(suite.attrib["failures"]) or ', ""),
        ("if not count:", "if not passed:"),
        ('python - "$RUNNER_TEMP/tests.xml" "${tests[@]}"', 'python - "$RUNNER_TEMP/tests.xml"'),
        ("--durations=10", "--durations=10 -k test_paths"),
        ("            tests/companion/test_codex_session_home.py\n", ""),
        ("            tests/cli/test_offline_repair.py\n", ""),
        ('          "$tokenpak" stop\n', ""),
        ("code=$?\n", "code=0\n"),
        ('  exit "$code"\n', '  code=0\n            exit "$code"\n'),
        (CHECKOUT, "actions/checkout@v7"),
        (CHECKOUT, "actions/checkout@<commit>"),
        (CHECKOUT, CHECKOUT[:-1]),
        (CHECKOUT, "other/checkout@" + "0" * 40),
        ('          "$tokenpak" doctor\n', "          exit\n"),
        (
            '          "$tokenpak" doctor\n',
            '          if false\n          then\n            "$tokenpak" doctor\n          fi\n',
        ),
        (' == "loopback answer"\'\n', " or True'\n"),
        (f"{STILL_RUNS}            exit 1\n", STILL_RUNS),
        (f"{STILL_ANSWERS}            exit 1\n", STILL_ANSWERS),
        ("['3.11', '3.13']", "['3.13']"),
        ("|| 'macos-latest'", "|| 'ubuntu-latest'"),
        ("runner: ubuntu-latest", "runner: macos-latest"),
        ("id: guard\n", "id: checked\n"),
        ("          ref: ${{ inputs.ref }}\n", "          ref: main\n"),
        ("permissions:\n", "env:\n  PYTEST_ADDOPTS: --co\npermissions:\n"),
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


def test_an_update_of_an_action_needs_no_change_here() -> None:
    updated, count = re.subn(r"@[0-9a-f]{40}\b", "@" + "0123456789" * 4, TEXT)
    assert count == 3
    assert _problems(updated) == []


ENDS_WITH_0 = "def pytest_sessionfinish(session): session.exitstatus = 0"
SKIPPED = "import pytest\ndef test_one(): pytest.skip('requires 1 passed precheck')"
BROKEN = "import pytest\n@pytest.fixture\ndef broken(): assert False\ndef test_two(broken): pass"


@pytest.mark.parametrize(
    "content, options, conftest, passes",
    [
        ("def test_one(): pass", "", "", True),
        ("def test_one(): assert False", "", "", False),
        ("def test_one(): pass", "--collect-only", "", True),  # It runs all the same.
        (SKIPPED, "", "", False),
        ("collect_ignore = []", "", "", False),
        ("def test_one(): pass", "", ENDS_WITH_0, True),
        ("def test_one(): pass\ndef test_two(): assert False", "", ENDS_WITH_0, False),
        ("def test_one(): pass\n" + BROKEN, "", ENDS_WITH_0, False),
        ("collect_ignore = []", "", ENDS_WITH_0, False),
        ("def test_one(): pass", "\npython_functions = test_one", "", False),
        ("def test_one(): pass", "", "import os\ndef pytest_sessionstart(): os._exit(0)", False),
    ],
    ids=[
        "passes",
        "fails",
        "ignores-addopts",
        "only-skipped",
        "no-tests",
        "conftest-passes",
        "conftest-hides-failure",
        "conftest-hides-error",
        "conftest-hides-no-tests",
        "one-file-without-tests",
        "no-results",
    ],
)
def test_the_test_step_needs_a_test_that_passed(
    tmp_path: Path, content: str, options: str, conftest: str, passes: bool
) -> None:
    """The step without its installation, with two small test files."""
    (job,) = yaml.safe_load(TEXT)["jobs"].values()
    command = job["steps"][-1]["run"]
    for pattern, new in [
        (r"^python -m pip .*\n", ""),
        (r"\nPYTHONPATH=.* -m pytest ", "\npython -m pytest "),
        (r"(\s+tests/\S+\.py)+", " test_small.py test_other.py"),
    ]:
        command, count = re.subn(pattern, new, command)
        assert count == 1
    (tmp_path / "test_small.py").write_text(content, encoding="utf-8")
    (tmp_path / "test_other.py").write_text("def test_other(): pass", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {options}\n", encoding="utf-8")
    command = 'python() { "$PYTHON" "$@"; }\n' + command
    result = subprocess.run(
        [workflow_bash(), "--noprofile", "--norc", "-eo", "pipefail", "-c", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHON": Path(sys.executable).as_posix(),
            "RUNNER_TEMP": tmp_path.as_posix(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


@pytest.mark.parametrize("host, refused", [("192.0.2.1", True), ("127.0.0.1", False)])
@pytest.mark.parametrize(
    "event, arguments",
    [
        ("socket.connect", lambda host: (None, (host, 443))),
        ("socket.sendto", lambda host: (None, (host, 443))),
        ("socket.sendmsg", lambda host: (None, (host, 443))),
        ("socket.getaddrinfo", lambda host: (host, 443, 0, 0, 0)),
        ("socket.gethostbyname", lambda host: (host,)),
        ("socket.gethostbyaddr", lambda host: (host,)),
        ("socket.getnameinfo", lambda host: ((host, 443),)),
    ],
)
def test_the_guard_refuses_other_computers(event: str, arguments, host: str, refused: bool) -> None:
    (job,) = yaml.safe_load(TEXT)["jobs"].values()
    (script,) = (step["run"] for step in job["steps"] if step.get("id") == "guard")
    source = script.split("<<'PY'\n")[1].split("\nPY\n")[0]
    program: dict = {}
    exec(source.replace("sys.addaudithook(loopback_only)", ""), program)
    program["loopback_only"]("socket.sendmsg", (None, None))  # A connected socket.
    if refused:
        with pytest.raises(OSError, match="smoke refused"):
            program["loopback_only"](event, arguments(host))
    else:
        program["loopback_only"](event, arguments(host))
