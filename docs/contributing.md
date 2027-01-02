# Contributing to TokenPak

Start a branch from the latest `main` and open a draft pull request against
`main`. Keep one change and its tests together. If a pull request already
covers the same work, coordinate there before starting another branch.

## Set up a checkout

Use Python 3.11, 3.12 or 3.13. If you work from a fork, clone your fork in
the first step. Fetch the upstream branch before creating your working branch
so you start from current code even if your fork is behind.

```bash
git clone https://github.com/tokenpak/tokenpak.git
cd tokenpak
git fetch https://github.com/tokenpak/tokenpak.git main
git switch -c fix/short-description FETCH_HEAD
python -m venv .venv
```

Activate the environment with `source .venv/bin/activate` on macOS or Linux,
or `.\.venv\Scripts\Activate.ps1` in PowerShell. Install the development
dependencies and run a focused check.

```bash
python -m pip install -e ".[dev]"
python -m pytest -q tests/docs/test_contributing_guide.py
```

## Demonstrate the change

For a fix, write a regression test first. Run it against the original behavior
and confirm that it fails for the expected reason. Make the repair, then run
the same test again. Include the exact test selector and both results in the
[pull request template](https://github.com/tokenpak/tokenpak/blob/main/.github/PULL_REQUEST_TEMPLATE.md).

Run the checks relevant to your change. The Ruff wrapper uses the version
pinned in the development dependencies. To check documentation, install the
documentation dependencies and build the site in strict mode.

```bash
python scripts/ci_ruff.py
python -m pip install -e ".[dev,docs]"
python -m mkdocs build --strict
python -m pytest -q tests/docs/
```

## Read the CI results

The [integration workflow](https://github.com/tokenpak/tokenpak/blob/main/.github/workflows/integration.yml)
requires coverage of **100% of changed executable statements** in the Python
package. A passing package average cannot compensate for an uncovered change.

| Coverage check | Threshold | Effect | Scope |
| --- | ---: | --- | --- |
| Full package | 56% | Required | The integration job runs the full test suite against the package. |
| Tier 1 | 50% | Required | The Python 3.11 unit job measures validation, error handling and cache code. |
| Follow-up report | 45% | Advisory | The Python 3.11 unit job reuses the most recent Tier 1 coverage data and warns below this threshold. |

The [Python unit workflow](https://github.com/tokenpak/tokenpak/blob/main/.github/workflows/python-unit.yml)
runs tests on Python 3.11, 3.12 and 3.13. CI also checks types with strict
mypy and runs deterministic replay and generated parser examples against
the proposed merge. Check the individual job results on the pull request.
If a required result is missing, resolve it before merging.

## Submit for review

1. Sign off your commits with `git commit -s` as described in the
   [contribution policy](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md).
2. Describe the behavior, link any relevant issue and include a changelog
   entry in the pull request description. Use `Changelog: none (tests only)`
   for a tests-only change with no user-visible effect.
3. Update the same branch when addressing review feedback. A change to the
   head or base calls for fresh verification against current `main`.
4. Wait for the required checks and independent review. Version changes
   and release notes belong in a separate release pull request.

For setup help, [ask a question](https://github.com/tokenpak/tokenpak/issues/new?template=question.md)
with a small synthetic example. Keep private data out of public reports.
Follow the [security policy](https://github.com/tokenpak/tokenpak/blob/main/SECURITY.md)
to report a vulnerability privately.
