## Description

Brief description of changes.

## Type of Change

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] New feature (non-breaking change that adds functionality)
- [ ] Breaking change (fix or feature that would cause existing functionality to change)
- [ ] Documentation update
- [ ] Refactor (no functional changes)

## Verification

- [ ] Tests pass locally (`pytest tests/`)
- [ ] New tests added for new functionality
- [ ] Manual testing performed (describe below)

### Manual Testing Steps

1. ...

## Checklist

- [ ] Code follows project style guidelines
- [ ] Self-review completed
- [ ] Documentation updated (if applicable)
- [ ] No new warnings introduced
- [ ] Changelog guidance followed for this pull request
  - For contributions following [CONTRIBUTING.md](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md#submitting-changes), add an entry under `## [Unreleased]` in `CHANGELOG.md` in the appropriate section and link to this pull request.
  - For pull requests prepared under [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries), edit `CHANGELOG.md` only when the task names it. Otherwise, add a `Changelog: <section>: <entry>` line to the PR description for each entry, with the entry on that one line, such as `Changelog: Fixed: The status command shows the active profile.` Use `Changelog: none` if the change has no user-visible effect, alone or with a reason in parentheses, such as `Changelog: none (tests only)`. A pull request with a `none` line has no entry lines. Write each line outside this checklist and start it with `Changelog:`, with no indentation, list marker or emphasis before it. Use only visible characters and ASCII spaces in it: the release commands show any other character, such as a tab, a no-break space or the joiner inside some emoji, as `�` and report the line.
  - The section of a `Changelog:` line is one of `Added`, `Fixed`, `Changed`, `Compatibility`, `Known issues` and `Security`, spelled and capitalized as listed. A removal or deprecation goes under `Changed`, or under `Compatibility` when it can break an existing use.
