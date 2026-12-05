# TokenPak CI gate inventory

A pull request that adds, changes or removes a `.yml` or `.yaml` workflow must
add, change or remove its corresponding entry file in the same pull request and
state the gate delta (added, removed or modified) in the pull request description.
Each entry file contains the SHA-256 digest and repository-relative path of
its workflow in sha256sum output form. The Gate inventory check verifies
coverage and checksums.

## Automated workflow updates

For a Dependabot or other automated workflow PR, the reviewer adds a
`Gate delta` section to the PR description before approval. Compare the workflow
diff with the PR base and review the upstream changes for any updated action.
For each affected gate, identify the workflow path and job name or ID, and name
the step when relevant. Mark each gate as **Added**, **Removed**, or **Modified**
and describe what changed, including any effect on when it runs, what it checks,
or how its result affects CI or release. If the review finds no gate change,
write `No gate change` in that section and briefly record why.

For example, [Dependabot PR #418](https://github.com/tokenpak/tokenpak/pull/418)
updated the `Publish to PyPI` step in `.github/workflows/release.yml`. A reviewer
would record it as **Modified** and describe the publish action update, including
the upstream dependency hash checking added in v1.14.3.

## Required status contexts (informational snapshot, 2026-07-02)

- `staging/main` — Integration Tests (Python 3.10/3.11/3.12), Layout check,
  Check for internal/sensitive content [strict, enforce_admins].
- `public/main` — license-check (ruleset 18198213), force-push and deletion
  blocked (ruleset 18449162).
