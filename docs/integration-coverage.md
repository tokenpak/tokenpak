---
title: Integration coverage baseline
rung: 5
audience: Developers evaluating the integration test surface and coverage gaps.
updated: 2026-12-02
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
in the issue. A current combined-suite result remains unmeasured here.

The integration job has no per-job 80% requirement. The separate Coverage Gate
installs `.[dev,full]` and runs `pytest tests/ -q --tb=short --cov=tokenpak
--cov-report=xml:coverage-combined.xml --cov-report=term-missing
--cov-fail-under=80`. That step remains advisory through
`continue-on-error: true`; threshold breaches remain visible. This document
does not lower the floor, remove the threshold, change advisory behavior or
change release policy. The release workflow is a separate gate.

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
3.10 and 3.11 were not run locally. Before choosing a threshold strategy for
issue #161, measure the full-extra combined command separately and retain its
collection errors, failures, skips and coverage denominator.
