## Description

Brief description of changes.

## Behavior contract

<!-- Name the executable example or property written first. Explain what must
stay the same, which differences are intended and how to stop promotion.
Use synthetic examples only. -->

## Type of Change

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] New feature (non-breaking change that adds functionality)
- [ ] Breaking change (fix or feature that would cause existing functionality to change)
- [ ] Documentation update
- [ ] Refactor (no functional changes)

## Verification

<!-- For a fix, put the exact changed test and the observed failure and success
on three separate lines outside this comment. Replace every example value.
Regression test: tests/test_example.py::test_behavior
Before: failed because the old behavior was reproduced
After: passed with the repair
The test of a Python package is in packages/NAME/tests/.
For a JavaScript test, give the path of its file from the repository root, such as
sdk/tests/example.test.ts. For a test that runs only on another system
or a newer Python version, add one line such as Platform: Windows, Platform: macOS or
Platform: Python 3.12.
Keep diagnostic logs, personal details and local paths out of this description. -->

- [ ] Tests pass locally (`pytest tests/`)
- [ ] New tests added for new functionality
- [ ] A focused test, CLI run or replay exercised the changed behavior

## Gate delta

<!-- Name each changed workflow by its full repository-relative path. Include
both paths for a rename, the job and any affected step. Mark each change as
Added, Modified or Removed and explain its effect, or explain why there is
No gate change. -->

## Reproduction

<!-- Give the command or test selector and the expected result. Use synthetic inputs. -->

## Checklist

- [ ] I checked current main and linked overlapping PRs, including any remaining work.
- [ ] The proposed merge passed all required checks against current main and has no unresolved findings.
- [ ] Any release is limited to preparation and passed the branch release checks before tagging.

- [ ] Code follows project style guidelines
- [ ] Self-review completed
- [ ] Documentation updated (if applicable)
- [ ] No new warnings introduced
- [ ] Changelog guidance followed for this pull request
  - For contributions following [CONTRIBUTING.md](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md#submitting-changes), add an entry under `## [Unreleased]` in `CHANGELOG.md` in the appropriate section and link to this pull request.
  - For pull requests prepared under [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries), edit `CHANGELOG.md` only when the task names it. Otherwise, add a `Changelog: <section>: <entry>` line to the PR description for each entry, with the entry on that one line, such as `Changelog: Fixed: The status command shows the active profile.` Use `Changelog: none` if the change has no user-visible effect, alone or with a reason in parentheses, such as `Changelog: none (tests only)`. A pull request with a `none` line has no entry lines. Write each line outside this checklist and start it with `Changelog:`, with no indentation, list marker or emphasis before it. Leave out control and format characters (such as a tab), line and paragraph separators, invisible characters (such as the joiner inside some emoji or the variation selector after some symbols), spaces other than an ASCII space, and `�`: the release commands show each of these as `�` and report the line.
  - The section of a `Changelog:` line is one of `Added`, `Fixed`, `Changed`, `Compatibility`, `Known issues` and `Security`, spelled and capitalized as listed. A removal or deprecation goes under `Changed`, or under `Compatibility` when it can break an existing use.
