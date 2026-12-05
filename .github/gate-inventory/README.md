# TokenPak CI gate inventory

A pull request that adds, changes or removes a `.yml` or `.yaml` workflow must
add, change or remove its corresponding entry file in the same pull request and
state the gate delta (added, removed or modified) in the pull request description.
Each entry file contains the SHA-256 digest and repository-relative path of
its workflow in sha256sum output form. The Gate inventory check verifies
coverage and checksums.

## Required status contexts (informational snapshot, 2026-07-02)

- `staging/main` — Integration Tests (Python 3.10/3.11/3.12), Layout check,
  Check for internal/sensitive content [strict, enforce_admins].
- `public/main` — license-check (ruleset 18198213), force-push and deletion
  blocked (ruleset 18449162).
