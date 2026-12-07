---
title: Integration coverage baseline
rung: 5
audience: Developers evaluating the integration test surface and coverage gaps.
updated: 2026-12-06
status: current
---

# Integration coverage baseline

The integration-only run measured **3.381% line coverage** (3,438 covered of
101,684 executable lines; 98,246 missing). All 30 selected tests passed, one
module was skipped, and pytest exited 0. This is a narrow test-selection
baseline, not a new measurement of the combined suite discussed in
[issue #161](https://github.com/tokenpak/tokenpak/issues/161).

## Source and reproduction

Measured on 2026-12-02 at main commit
`53a5740c51d1c21992d73ac68b59d486a17f1ec8`, fetched immediately before creating
this documentation branch. The source is the
[integration workflow](https://github.com/tokenpak/tokenpak/blob/53a5740c51d1c21992d73ac68b59d486a17f1ec8/.github/workflows/integration.yml) at that commit.
Environment: Linux x86_64, kernel 7.0.0-38-generic, Python 3.12.3;
pytest 9.2.0, pytest-cov 7.1.0 and coverage.py 7.18.0. The editable package
reported version 1.31.1. Dependencies were resolved using the workflow's
`dev` extra in a fresh virtual environment; no full extras were installed.

Run from the checkout root:

```bash
python3 -m venv /tmp/coverage-baseline-venv
/tmp/coverage-baseline-venv/bin/pip install -e '.[dev]'
TOKENPAK_TEST_MODE=1 /tmp/coverage-baseline-venv/bin/pytest tests/integrations/ \
  -v --tb=short -m integration --cov=tokenpak \
  --cov-report=xml:/tmp/coverage-integration.xml \
  --cov-report=term-missing
```

This is the existing integration command with only the XML destination moved
outside the checkout. It uses the repository's simulated configuration,
authentication and concurrent-state fixtures; no running external service or
real provider credentials were supplied. The repository conftest isolates the
user home before collection. No tests, markers or coverage exclusions changed.
The LiteLLM module was skipped by its existing import guard. Passing simulated
behavior does not establish that the corresponding production paths executed.

The completed run took 121.95 seconds and reported:

```text
TOTAL  101684  98246  3%
30 passed, 1 skipped, 1 warning
```

The XML reports `lines-covered="3438"`, `lines-valid="101684"` and
`line-rate="0.03381"`; the terminal rounds coverage to a whole percent.
The run also emitted an unset asyncio fixture-loop-scope deprecation notice
and one pytest warning. An initial premature invocation, before dependency
installation finished, exited 4 because the coverage options were not yet
registered. It produced no measurement; the completed-install rerun above
supplies this baseline.

## Historical comparison and policy

| Measurement | Selection / setup | Coverage | Distance below 80% |
| --- | --- | --- | --- |
| Issue #161 historical receipt | Combined suite; historical install and source | 25% reported; 103,438 lines, 77,465 missing | About 55 percentage points |
| This baseline | Integration marker in `tests/integrations/`, `dev` extra | 3.381%; 101,684 lines, 98,246 missing | 76.619 percentage points |

The approximately 21.619 percentage point difference between the displayed
percentages is **not a regression measurement**: selection, source, dependencies
and denominator differ. The historical receipt does not pin an exact source SHA
in the issue. The minimum-version combined-suite run below is a separate
measurement with the full extras installed.

The integration job has no per-job 80% requirement. The separate Coverage Gate
installs `.[dev,full]` and enforces a **56%** combined-suite floor. Its retained
check name, `Coverage Gate (≥80%)`, is historical; the step is no longer
advisory and has no `continue-on-error`. The release workflow is a separate gate.

The `dev` extra requires **pytest-cov 7.1.0 or newer**. Upstream
[6.0.0 added `--cov-precision`, 6.1.0 fixed terminal-report precision, and
7.1.0 fixed inconsistent total coverage across reporting settings](https://github.com/pytest-dev/pytest-cov/blob/v7.1.0/CHANGELOG.rst).
The minimum includes all three changes because the gate combines XML and
terminal reports and uses the resulting total to enforce the floor. `uv.lock`
already resolves pytest-cov 7.1.0; its declared minimum matches `pyproject.toml`.

The minimum-version verification uses Python 3.12.3 on Ubuntu 24.04.4 LTS
(x86_64, kernel 7.0.0-38-generic), pytest 9.2.0 and coverage.py 7.18.0.
Node is not used by this Python coverage command. This verification is limited
to that environment; it does not qualify other Python or OS versions.
Install the gate's full extras and pin the minimum in a fresh virtual
environment with `pip install -e '.[dev,full]' 'pytest-cov==7.1.0'`.
Confirm `pip show pytest-cov` reports 7.1.0 and `pip check` succeeds. Before
running tests, clear inherited `TOKENPAK_` variables and point `TOKENPAK_HOME`,
`TOKENPAK_ENTRIES_DIR`, `TOKENPAK_VAULT_INDEX`, `TOKENPAK_VAULT_INDEX_PATH` and
`TOKENPAK_COMPANION_JOURNAL_DIR` into a fresh temporary directory; leave
`TOKENPAK_COMPANION_MEMORY_DIRS` unset. The test conftest then isolates the home
used during collection and execution.

The current combined command, run from the checkout root in that environment, is:

```bash
pytest tests/ -q --tb=short --cov=tokenpak --cov-report=xml:coverage-combined.xml --cov-report=term-missing --cov-precision=12 --cov-fail-under=56
```

On 2026-12-06, at `16b26348e7cb4a3e24046a86eb9acb256c1a2ea0`
(main `5e0b357f1b2a0d7921c55689d607f1d8df8bbe53` merged into this
dependency/documentation branch), the command accepted all options and
produced both reports. Terminal coverage was **59.522137007919%**:
61,856 covered of 103,921 statements (42,065 missing). The XML reported
the same covered/valid counts and `line-rate="0.5952"`.
The 56% coverage requirement passed, and pytest exited **0**: 17,466 passed,
331 skipped, 57 warnings and 13 subtests passed in 1,206.36 seconds.

This refresh includes PR #639, which isolates
`tests/test_update_pep668.py::test_explicit_update_returns_nonzero_on_package_manager_failure`
from pending-update state. That test caused the earlier 2026-12-05 combined
run to exit 1. The focused update suites now pass on both the merged main
base and this branch (68 tests each), preserving pending-update behavior.
An isolated pytest-cov 4.1.0 probe of the same command still exited 4 because
`--cov-precision=12` was unrecognized.

The frozen `dev` lockfile install also succeeded on Python 3.12.3 using
`uv sync --frozen --python /usr/bin/python3 --extra dev` in a separate virtual
environment. Both installations passed `pip check`; the lockfile resolved
pytest-cov 7.1.0 without changing any resolved package version.

## Largest missing areas

Ranked by uncovered executable lines in this run's XML, not by product risk.
Paths below are relative to `tokenpak/`. Each listed file had zero covered
lines in this selection; other suites may cover them.

| Rank | File / area | Missing / executable lines | Follow-up to investigate |
| --- | --- | --- | --- |
| 1 | `_cli_core.py` | 5,847 / 5,847 | Real CLI entry and command dispatch paths |
| 2 | `proxy/server.py` | 2,805 / 2,805 | Proxy lifecycle and request handling |
| 3 | `companion/codex/session_home.py` | 1,436 / 1,436 | Session-home setup and recovery |
| 4 | `cli/commands/status.py` | 1,066 / 1,066 | Status output backed by runtime state |
| 5 | `cli/commands/doctor.py` | 975 / 975 | Diagnostic paths and failure cases |
| 6 | `proxy/vault_bridge.py` | 873 / 873 | Proxy storage interactions |
| 7 | `proxy/app_endpoints.py` | 758 / 758 | Application endpoint behavior |
| 8 | `companion/codex/state_lock.py` | 720 / 720 | Lock acquisition and recovery |

To reproduce the ranking, count each XML class's `lines/line` elements with
`hits="0"` and sort descending. This is line coverage, not branch coverage,
client compatibility qualification or end-to-end provider validation. Python
3.10 and 3.11 were not run locally. The full-extra combined result above retains
its exit status, skips and denominator separately from this integration-only ranking.
