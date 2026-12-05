# TokenPak CI gate inventory

A pull request that adds, changes or removes a `.yml` or `.yaml` workflow must
add, change or remove its corresponding entry file in the same pull request and
state the gate delta in the pull request description.
Each entry file contains the SHA-256 digest and repository-relative path of
its workflow in sha256sum output form. The Gate inventory check verifies
coverage and checksums.

## Reporting gate deltas

For a Dependabot or other automated workflow PR, the reviewer adds a
`Gate delta` section to the PR description before approval. For a manually
opened workflow PR, the author records the delta in the `Gate delta` section
of the PR description. In either case, compare the workflow diff with the PR
base and review the upstream changes for any updated action.
For each affected gate, identify the workflow path and job name or ID, and name
the step when relevant. Mark each gate as **Added**, **Removed**, or **Modified**
and describe what changed, including any effect on when it runs, what it checks,
or how its result affects CI or release. If that comparison and upstream
review show that no gate was added, removed, or modified, write `No gate change`
in the `Gate delta` section and briefly explain why. The same-PR inventory
entry requirement still applies.

For example, [Dependabot PR #418](https://github.com/tokenpak/tokenpak/pull/418)
updated the `Publish to PyPI` step in the `publish` job of
`.github/workflows/release.yml` from `pypa/gh-action-pypi-publish` v1.14.2 to
v1.14.3. The [upstream v1.14.3 release notes](https://github.com/pypa/gh-action-pypi-publish/releases/tag/v1.14.3)
describe the fix for GHSA-5xjx-3w67-w9x9 and the addition of hash checking for
the action's runtime dependencies.

A reviewer would record the TokenPak gate delta as **Modified** because the
publish step runs the updated action. The workflow diff changes the action pin
and leaves the publish job's trigger conditions as they were.

## Required status contexts (informational snapshot, 2026-07-02)

- `staging/main` — Integration Tests (Python 3.10/3.11/3.12), Layout check,
  Check for internal/sensitive content [strict, enforce_admins].
- `public/main` — license-check (ruleset 18198213), force-push and deletion
  blocked (ruleset 18449162).
