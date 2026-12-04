# TokenPak contribution instructions

Before every push, run `python scripts/ci_ruff.py` from the repository root and resolve any failures. This command runs CI’s Ruff formatting and lint checks with the version pinned by CI. Use `python3` if that is how Python is installed. On systems with Make, `make pre-push-ruff` runs the same checks.

## Changelog entries

These instructions apply to pull requests prepared under `AGENTS.md`. A pull request edits `CHANGELOG.md` only when its task names that file. Otherwise, write each entry on a `Changelog:` line in the pull request description using one of the accepted section headings below. For example, `Changelog: Fixed: The status command shows the active profile.` Write `Changelog: none` when the change has no user-visible effect. The `release: prepare X.Y.Z` pull request moves these entries from merged pull requests into `CHANGELOG.md`.

Other contributors follow step 5 of "Submitting Changes" in `CONTRIBUTING.md`, which calls for adding an entry directly under `## [Unreleased]` in `CHANGELOG.md` with a link to the pull request.

### Line format

A `Changelog:` line starts with `Changelog:`, with no indentation, list marker or emphasis before it, and has one of two forms:

- `Changelog: <section>: <text>`, where `<section>` is an accepted heading spelled and capitalized as listed and `<text>` is not empty. Write one line for each entry, so a pull request with changes in two sections writes two lines.
- `Changelog: none`, alone or followed by a reason in parentheses, such as `Changelog: none (tests only).` A pull request with a `none` line has no entry lines.

The accepted section headings, in the order a release lists them, are `Added`, `Fixed`, `Changed`, `Compatibility`, `Known issues` and `Security`. Releases since 1.28.0 use only these headings, and they include the four that `CONTRIBUTING.md` names. Older releases in `CHANGELOG.md` also use headings such as `Removed` and `Dependencies`, which are not accepted for new entries.

### Release preparation

The `release: prepare X.Y.Z` pull request collects entries with the commands below. They read Git and GitHub only; they do not tag or publish. They stop with an error when a command fails or cannot write its file, when the nearest tag on `main` is not the latest release, or when the list reaches `--limit`, so an empty section of output means that nothing was found. They were run in bash 5.2 with git 2.43.0, gh 2.45.0, jq 1.7 and GNU coreutils 9.4 on Ubuntu 24.04.

```sh
(
set -euo pipefail
git fetch origin --tags
TAG=$(git describe --tags --abbrev=0 origin/main)
MAIN=$(git rev-parse origin/main)
LATEST=$(gh release view -R tokenpak/tokenpak --json tagName --jq .tagName)
[ "$TAG" = "$LATEST" ] || { echo "nearest tag $TAG is not the latest release $LATEST" >&2; exit 1; }
echo "tag $TAG $(git rev-parse "$TAG^{commit}"), main $MAIN"
D=$(mktemp -d)  # working files stay out of the checkout
SINCE=$(TZ=UTC git log -1 --format=%cd --date=format-local:%Y-%m-%d "$TAG")
gh pr list -R tokenpak/tokenpak --state merged --base main --search "merged:>=$SINCE" \
  --limit 300 --json number,title,body,mergeCommit > "$D/prs.json"
N=$(jq length "$D/prs.json")
[ "$N" -lt 300 ] || { echo "$N pull requests reached --limit 300; raise it" >&2; exit 1; }
git rev-list "$TAG..$MAIN" | sort > "$D/range.txt"
jq -r '.[].mergeCommit.oid' "$D/prs.json" | sort > "$D/merged.txt"
jq --rawfile r "$D/range.txt" '($r | split("\n")) as $s | [.[] | select(.mergeCommit.oid | IN($s[]))]' \
  "$D/prs.json" > "$D/release.json"
echo "== (1) $N listed, $(jq length "$D/release.json") in $TAG..$MAIN, $(wc -l < "$D/range.txt") commits"
echo "== (2) release commits that no listed pull request merged"
comm -13 "$D/merged.txt" "$D/range.txt"
echo "== (3) candidate lines"
jq -r '.[] | .number as $n | (.body // "") | split("\n")[]
  | select(test("^[\\s>*_`+.)0-9-]*changelog[*_`]*\\s*:"; "i")) | "#\($n)\t\(.)"' "$D/release.json"
echo "== (4) pull requests with no Changelog: line"
jq -r '.[] | select((.body // "") | split("\n") | any(startswith("Changelog:")) | not)
  | "#\(.number)\t\(.title)"' "$D/release.json"
echo "== (5) pull requests that edited CHANGELOG.md"
git log --format='%h %s' "$TAG..$MAIN" -- CHANGELOG.md
echo "== (6) changeset files added in the release"
git log --format='%h %s' --name-only --diff-filter=A "$TAG..$MAIN" -- .changeset
)
```

1. Record the tag, its commit and the `main` commit from the first line of output in the release pull request. If the list reaches `--limit`, raise the limit in both places and run the commands again. GitHub reads the date in `merged:>=` as a UTC day, so the list also holds pull requests merged earlier that day, before the tag. `release.json` keeps only the pull requests whose merge commit is in the release range, and output (1) gives the counts.
2. Classify each line of output (3) by the line format as an entry, a `none` or a reported issue. Their counts add up to the number of lines in output (3). Each entry becomes `- <text> ([#123](https://github.com/tokenpak/tokenpak/pull/123))` under its section, with the number of its pull request.
3. Keep every entry under `## [Unreleased]`, including entries added through `CONTRIBUTING.md`, and move them with their sections into the new `## [X.Y.Z] — YYYY-MM-DD` section. When a line has the same section and text as an entry already there, list the entry once, with the pull request link.
4. List each pull request in output (4) in the release pull request. The task for the release names them as well. Mark the ones that output (5) or a link in `## [Unreleased]` shows already have an entry. A `.changeset/` file in output (6) explains a public API change for the snapshot check and is not an entry; when it describes a user-visible change, compare it with the entries of its pull request, and list that pull request here if it has none.
5. List each reported issue in the release pull request with its pull request number, the line and how it was resolved. An author can fix a line after merge by editing the pull request description, because the commands read its current text. Reported issues are:
   - each commit in output (2), such as a direct push or a pull request number that GitHub does not resolve;
   - a line in neither form, such as one with no section or no text, `Changelog: None`, or text after `none` outside parentheses;
   - a section that is not accepted, including another capitalization such as `fixed` or an older heading such as `Removed`;
   - a candidate line that does not start with `Changelog:` (indented, after a list marker, in bold or in lowercase), and a `Changelog:` line inside a fenced code block, which does not count as an entry;
   - a pull request with both `Changelog: none` and entry lines, whose entries wait until it is resolved;
   - a line whose pull request an entry under `## [Unreleased]` already links with different text, so that only one wording is kept;
   - an entry under `## [Unreleased]` with no pull request link or under a heading that is not accepted. `git log -S'<words of the entry>' --format='%h %s' -- CHANGELOG.md` finds the pull request that added it.

The commands find the release range, how many listed pull requests fall outside it, release commits without a pull request, the candidate lines, the pull requests without a line, those that edited `CHANGELOG.md` and the changeset files. Classifying each candidate line, finding lines inside fenced code blocks, and comparing entries with `## [Unreleased]` and with changeset files are done by hand.

## How a fix is tested

1. Cover the full class of a finding. Search for other instances of the same function, parse call or field name. Test each supported input shape, including records from older versions, summaries without lists, null, NaN, infinity, negative numbers, fractional numbers, booleans and missing values. List any instance left out of scope, with its file and line, in the Verification section of the pull request.

   Also test integers too large for a float (for example `10**400`) wherever a value reaches float arithmetic or a float conversion. When a loader fills a default for a missing value, a decision that compares, ranks or filters by that value checks that the value was present, and its tests remove the key on each side of the comparison. A malformed value of a new or optional field in one record of a catalog or settings file is reported for that record and does not stop the loader from reading the others. A store that refuses on bad data, such as a guard or an accounting record, keeps its refusal. A check that accepts input, or decides whether a record is eligible, names what it accepts (the types, the status or mode values, whether a list may be empty) and refuses or skips everything else. For each field that the check reads, its tests include an empty list, an unknown value of a field with a fixed set of values, and an object of a type the code does not support. A value that the check accepts, such as a fractional count, is tested through each place that uses it, such as a slice bound, an index or a range. Where a test pins a fallback or a pass-through for an unknown value, such as a setting that takes its default or a message role that an adapter forwards, that behavior stays.
2. Test decisions about who owns a stored value in uninstall, restore, migrate and doctor across sequences of state: install, a user edit, a second install or uninstall, a backup from an earlier cycle, a value equal to one from another cycle, and an environment setting. If ownership is unclear, keep the user's value.
3. When you add or tighten a validator, release gate, workflow or topology test, write one regression test for each way the check could be defeated, and confirm that each regression test fails against the weak check. Cover masked exit codes (`|| true`, `; exit 0`, `continue-on-error`), test selection and disabling flags (`-k`, `-m`, `--deselect`, `--ignore`, `--no-cov`), omitted paths, extra arguments, `env`, `shell`, `working-directory` and `defaults` at step, job and workflow level, `PYTEST_ADDOPTS`, earlier writes to `GITHUB_ENV` or `PATH`, coverage configuration and `conftest.py`. Also cover a step added or changed before the checked command, such as a new `uses:` action or new inputs of a checkout or setup action, and configuration files that the checked tool reads from the repository, such as `.npmrc` in an audited directory. Where the workflow allows it, the test pins the whole job up to the checked command (each step with its inputs, and `env` and `defaults` at each level) instead of refusing known masks one at a time. It checks an action by its name and a full commit SHA of any value, so that an update of the action needs no change to the test.
   For a check that a set of inputs is covered (lockfiles, test files, packages), each input it counts as covered is one that the real tool reads: `npm audit` audits one npm lockfile per directory (`npm-shrinkwrap.json` wins over `package-lock.json`), not the tree that `pnpm-lock.yaml` or `yarn.lock` pins, so an audited directory with two lockfiles fails the check.
4. When another TokenPak loader also reads a file, use the same encoding, key handling and merge order as that loader. Test the same inputs through both readers.
5. Scripts that record results, including harnesses, matrices and reports, must fail when they cannot write their output. Test that failure path.
6. After a change under `sdk/src`, run `npm run build` in `sdk/`, commit the `sdk/dist` output, and test through the package entry point (`sdk/dist/index.js`) as well as the source. `.gitignore` ignores `dist/`, so add new build files with `git add -f sdk/dist`. After a change to a SQLite table or index, run `python scripts/release_gate/gen_telemetry_schema.py` from the repository root with this checkout installed (`pip install -e ".[dev]"`). Without `--check` it writes the snapshot; `--check` only compares. Commit `tokenpak/_snapshots/telemetry-schema.json` and run `python -m pytest -q tests/release_gate/test_telemetry_schema_snapshot.py` before pushing.
7. A document that tells a reader to set up or run something (a replay, a qualification, a release step) names the exact versions that the recorded run used (Python, Node, OS), and is checked on each version that it or a file it points to allows: each lockfile installs there and `pip check` passes, or the document names only the versions that work. A syntax check of its commands is not enough.
8. Test a fix through each production caller of the changed code, such as the endpoint, guard or CLI command. When behavior must be preserved under a condition such as a live writer, a commit from another process, a large file or a platform-specific branch, run the same probe on the base and head. Report both results in the Verification section, including latency and errors where applicable.
9. When a fix adds a resource such as a temporary copy or snapshot, a staging file, a lock or another connection, test failure cases on the base and head. Cover applicable cases such as a missing or read-only temporary directory, a full disk, a denied copy, a held lock or a commit during the copy. On failure, preserve the base behavior for file selection and write destinations, and report that the check could not run. Report a file as invalid or missing only when verification establishes that result.
10. Code that seeds, rotates, cleans up or migrates files holding user records acquires its lock before resolving home and file paths and writes through symlinks while preserving them. For an existing record, take the first match in the shared lookup order: a nonblank `TOKENPAK_HOME` (trimmed and expanded), then the canonical `~/.tpk/`, then the legacy `~/.tokenpak/`, skipping duplicate paths. `tokenpak home migrate` uses the two default homes when `TOKENPAK_HOME` is unset or blank and `~/.tokenpak/` exists as a directory. It leaves the legacy tree in place. Migration writes only on apply while TokenPak is idle. It can save conflicting legacy data beside the canonical file as `<name>.legacy` and saves copies of existing targets it changes at `~/.tpk/backups/home-migrate-<UTC timestamp>/<relative path>`. These migration archives are for recovery after the normal lookup. Test with a size limit small enough for one operation to rotate more than once, with a concurrent migration, and with symlinked active and backup files. Check that every real record survives each test.
