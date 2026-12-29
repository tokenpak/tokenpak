# TokenPak contribution instructions

Before every push, run `python scripts/ci_ruff.py` from the repository root and resolve any failures. This command runs CI’s Ruff formatting and lint checks with the version pinned by CI. Use `python3` if that is how Python is installed. On systems with Make, `make pre-push-ruff` runs the same checks.

## Changelog entries

These instructions apply to pull requests prepared under `AGENTS.md`. A pull request edits `CHANGELOG.md` only when its task names that file. Otherwise, write each entry on a `Changelog:` line in the pull request description using one of the accepted section headings below. For example, `Changelog: Fixed: The status command shows the active profile.` Write `Changelog: none` when the change has no user-visible effect. The `release: prepare X.Y.Z` pull request moves these entries from merged pull requests into `CHANGELOG.md`.

Other contributors follow step 5 of "Submitting Changes" in `CONTRIBUTING.md`, which calls for adding an entry directly under `## [Unreleased]` in `CHANGELOG.md` with a link to the pull request.

### Line format

A `Changelog:` line starts with `Changelog:`, with no indentation, list marker or emphasis before it, and has one of two forms:

- `Changelog: <section>: <entry>`, where `<section>` is an accepted heading spelled and capitalized as listed and `<entry>` is not empty. Each entry stays on one line. Write one line for each entry, so a pull request with changes in two sections writes two lines.
- `Changelog: none`, alone or followed by a reason in parentheses and an optional final period, such as `Changelog: none (tests only)`. A pull request with a `none` line has no entry lines.

A `Changelog:` line of either form has no control or format character, line or paragraph separator, invisible character (Unicode `Default_Ignorable_Code_Point`, such as the joiner inside some emoji or the variation selector after some symbols), space other than an ASCII space, or `�`, because the commands print each of these as `�`.

The accepted section headings are `Added`, `Fixed`, `Changed`, `Compatibility`, `Known issues` and `Security`, in the order a release lists them. Releases since 1.28.0 use only these headings, releases since 1.29.0 list them in this order, and they include the four that `CONTRIBUTING.md` names. Older releases in `CHANGELOG.md` also use headings such as `Removed` and `Dependencies`, which are not accepted for new entries. A removal or deprecation goes under `Changed`, or under `Compatibility` when it can break an existing use.

### Release preparation

The `release: prepare X.Y.Z` pull request collects entries with the commands below. Paste the block at a bash or dash prompt anywhere in a checkout of the repository. It runs the commands in a new bash process, without `BASH_ENV`, `SHELLOPTS`, `BASHOPTS`, `POSIXLY_CORRECT`, inherited shell functions or `~/.jq`, so `set -e` stops them at the first failed command even when the block is the condition of `if`, `||`, `&&` or `!`. `dash` starts that process and passes on only the environment variables whose names are valid shell names, so no inherited shell function (a `BASH_FUNC_` variable) reaches it. `--norc` keeps it from reading `/etc/bash.bashrc` and `~/.bashrc`, which bash otherwise reads for a command run over SSH. The commands still use the programs on your `PATH`, such as `dash`, `bash`, `git`, `gh`, `jq`, `sort` and `comm`, with your git and gh configuration, and the shell where you paste the block runs `env` and `cat` with its own functions and aliases, so run them in an environment you trust. They read Git and GitHub only; they do not tag or publish. They ignore git replace refs, and they stop with an error when the checkout is shallow or has a grafts file, when a command fails or cannot write its file, when the nearest tag on `main` is not the latest release or has a character other than an ASCII letter, a digit, `.`, `_`, `+` or `-` in its name, when the merge commit of a listed pull request is not in the checkout, when `origin/main` after the fetch differs from `main` on GitHub, when the list of merged pull requests is not one JSON list, reaches `--limit` or names a pull request or merge commit twice, when a listed pull request lacks a number from 1 to 999999999 that jq prints as plain digits, a text title, a description that is text or null, or a merge commit with a full commit ID, when GitHub's list of pull requests for a commit in output (2) is not a list of records that each have such a number, or when GitHub's record of a pull request that output (2) marks lacks that number, a text title or a description that is text or null, so an empty section of output means that nothing was found. Printed titles, commit subjects and description lines show each control or format character, line or paragraph separator, invisible character (Unicode `Default_Ignorable_Code_Point`) and space other than an ASCII space as `�`. When the commands stop with an error, they delete their directory. They were checked in bash 5.2.21 with git 2.43.0, gh 2.45.0, jq 1.7.1 (`jq --version` prints `jq-1.7`) and GNU coreutils 9.4 on Ubuntu 24.04, pasted at a bash 5.2.21 or dash 0.5.12 prompt. Other versions have not been checked.

```bash
env -u BASH_ENV -u SHELLOPTS -u BASHOPTS -u POSIXLY_CORRECT dash -c 'exec bash --norc -c "$1"' dash "$(cat <<'EOF'
set -euo pipefail
jq() { HOME=/dev/null command jq "$@"; }
export GIT_NO_REPLACE_OBJECTS=1
GRAFTS=$(git rev-parse --git-path info/grafts)
[ ! -e "$GRAFTS" ] || { echo "$GRAFTS changes the history git reads; move it away and run again" >&2; exit 1; }
[ "$(git rev-parse --is-shallow-repository)" = false ] ||
  { echo "the checkout is shallow; run git fetch --unshallow origin and run again" >&2; exit 1; }
RE='^[^[:alnum:]]*(([0-9]+|[a-z])[.)][^[:alnum:]]*)?(\[[ x]\][^[:alnum:]]*)?([a-z]+[ \t]+)?change[ _-]?logs?(?!\.md)([ \t]+[a-z]+)?[ \t]*([^[:alpha:][:space:]]|$|(none|added|fixed|changed|compatibility|known|security|removed|deprecated)\b)'
SHOW='def shown: gsub("[\\p{Cc}\\p{Cf}\\p{Zl}\\p{Zp}\\p{Default_Ignorable_Code_Point}]|(?! )\\p{Zs}"; "\ufffd");'
git fetch origin --tags
TAG=$(git describe --tags --abbrev=0 refs/remotes/origin/main)
jq -en --arg t "$TAG" '$t | test("\\A[0-9A-Za-z._+-]+\\z")' > /dev/null ||
  { echo "the nearest tag name has a character other than an ASCII letter, a digit, ., _, + or -" >&2; exit 1; }
MAIN=$(git rev-parse refs/remotes/origin/main)
LATEST=$(gh release view -R tokenpak/tokenpak --json tagName --jq .tagName)
REMOTE=$(gh api repos/tokenpak/tokenpak/commits/main --jq .sha)
[ "$TAG" = "$LATEST" ] || { echo "nearest tag $TAG is not the latest release $LATEST" >&2; exit 1; }
T="refs/tags/$TAG"
[ "$MAIN" = "$REMOTE" ] || { echo "origin/main $MAIN is not main on GitHub ($REMOTE); run again" >&2; exit 1; }
TAGC=$(git rev-parse "$T^{commit}")
D=$(mktemp -d)
trap 'rc=$?; [ "$rc" -eq 0 ] || rm -rf -- "$D"' EXIT
echo "tag $TAG $TAGC, main $MAIN, files in $D"
SINCE=$(TZ=UTC git log --no-show-signature -1 --format=%cd --date=format-local:%Y-%m-%d "$T")
gh pr list -R tokenpak/tokenpak --state merged --base main --search "merged:>=$SINCE" \
  --limit 300 --json number,title,body,mergeCommit > "$D/prs.json"
[ "$(jq -r type "$D/prs.json")" = array ] || { echo "gh pr list did not return one list" >&2; exit 1; }
N=$(jq length "$D/prs.json")
[ "$N" -lt 300 ] || { echo "$N pull requests reached --limit 300; raise it" >&2; exit 1; }
BAD=$(jq -r '.[] | select(((.number | type) == "number" and (.number | tostring | test("\\A[1-9][0-9]{0,8}\\z"))
  and (.title | type) == "string" and has("body") and ((.body | type) == "string" or .body == null)
  and (.mergeCommit | type) == "object" and (.mergeCommit.oid | type) == "string"
  and (.mergeCommit.oid | test("\\A[0-9a-f]{40}\\z"))) | not) | "#\(.number | tojson)"' "$D/prs.json")
[ -z "$BAD" ] || { echo "listed pull requests that cannot be read: $BAD" >&2; exit 1; }
jq -e '(map(.number) | unique | length) == length and (map(.mergeCommit.oid) | unique | length) == length' \
  "$D/prs.json" > /dev/null || { echo "gh pr list named a pull request or merge commit twice; run again" >&2; exit 1; }
git rev-list --first-parent "$T..$MAIN" | sort > "$D/range.txt"
jq -r '.[].mergeCommit.oid' "$D/prs.json" | sort > "$D/merged.txt"
jq --rawfile r "$D/range.txt" '($r | split("\n")) as $s | [.[] | select(.mergeCommit.oid | IN($s[]))]' \
  "$D/prs.json" > "$D/release.json"
R=$(jq length "$D/release.json")
C=$(wc -l < "$D/range.txt")
echo "== (1) $N listed, $R in the release, $C commits on main since $TAG"
echo "== (2) release commits that no listed pull request merged [pull requests GitHub links to them]"
: > "$D/linked.txt"
comm -13 "$D/merged.txt" "$D/range.txt" | while read -r c; do
  s=$(git log --no-show-signature -1 --format='%h %s' "$c" | jq -Rr "$SHOW"'shown')
  gh api "repos/tokenpak/tokenpak/commits/$c/pulls" > "$D/pulls.json"
  jq -es 'length == 1 and (.[0] | type == "array" and all(.[]; type == "object" and (.number | type) == "number"
    and (.number | tostring | test("\\A[1-9][0-9]{0,8}\\z"))))' "$D/pulls.json" > /dev/null ||
    { echo "GitHub returned an unreadable list of pull requests for commit $c; run again" >&2; exit 1; }
  p=$(jq -r --slurpfile r "$D/release.json" '[.[].number | if IN($r[0][].number) then "#\(.)"
    else "#\(.) not in release.json" end] | join(", ")' "$D/pulls.json")
  jq -r --slurpfile r "$D/release.json" '.[].number | select(IN($r[0][].number) | not)' "$D/pulls.json" >> "$D/linked.txt"
  echo "$s [$p]"
done
sort -un "$D/linked.txt" | while read -r n; do
  gh pr view "$n" -R tokenpak/tokenpak --json number,title,body > "$D/view.json"
  jq -es --arg n "$n" 'length == 1 and (.[0] | type == "object" and (.number | type) == "number" and (.number | tostring) == $n
    and (.title | type) == "string" and has("body") and ((.body | type) == "string" or .body == null))' "$D/view.json" > /dev/null ||
    { echo "GitHub returned an unreadable record for pull request #$n; run again" >&2; exit 1; }
  cat "$D/view.json"
done > "$D/linked.json"
jq -s --slurpfile r "$D/release.json" '$r[0] + .' "$D/linked.json" > "$D/descriptions.json"
echo "== (3) listed pull requests that are neither in the release nor in $TAG"
comm -23 "$D/merged.txt" "$D/range.txt" | while read -r c; do
  git cat-file -e "$c^{commit}" || { echo "merge commit $c of a listed pull request is not in this checkout; run again" >&2; exit 1; }
  rc=0; git merge-base --is-ancestor "$c" "$T" || rc=$?
  [ "$rc" -le 1 ] || exit "$rc"
  [ "$rc" -eq 0 ] ||
    jq -r --arg c "$c" "$SHOW"'.[] | select(.mergeCommit.oid == $c) | "#\(.number)\t\(.title | shown)"' "$D/prs.json"
done
echo "== (4) candidate lines: pull request, line number (+ for the line after a candidate), text"
jq -r --arg re "$RE" "$SHOW"'.[] | .number as $n | ((.body // "") | gsub("\r\n?"; "\n") | split("\n")) as $l | range($l | length) as $i
  | select($l[$i] | test($re; "i")) | ($l[$i + 1] // "") as $x
  | "#\($n)\tL\($i + 1)\t\($l[$i] | shown)"
    + (if ($x | test("^\\s*$")) or ($x | test($re; "i")) then "" else "\n#\($n)\tL\($i + 2)+\t\($x | shown)" end)' \
  "$D/descriptions.json"
echo "== (5) pull requests with no Changelog: line"
jq -r "$SHOW"'.[] | select((.body // "") | gsub("\r\n?"; "\n") | split("\n") | any(startswith("Changelog:")) | not)
  | "#\(.number)\t\(.title | shown)"' "$D/descriptions.json"
echo "== (6) commits on main that edited CHANGELOG.md"
git log --no-show-signature --first-parent --format='%h %s' "$T..$MAIN" -- ':(top)CHANGELOG.md' | jq -Rr "$SHOW"'shown'
echo "== (7) changeset files changed in the release"
git log --no-show-signature --first-parent --no-relative --format='%h %s' --name-status "$T..$MAIN" -- ':(top).changeset' |
  jq -Rr "$SHOW"'gsub("\t"; " ") | shown'
echo "== (8) commits whose message mentions a revert"
git log --no-show-signature --format='%h %s' -i --grep='revert' --grep='back out' "$T..$MAIN" | jq -Rr "$SHOW"'shown'
echo "== (9) other lines that mention a change log, in pull requests that have a Changelog: line"
jq -r --arg re "$RE" "$SHOW"'.[] | .number as $n | ((.body // "") | gsub("\r\n?"; "\n") | split("\n")) as $l
  | select(any($l[]; startswith("Changelog:"))) | range($l | length) as $i
  | select(($l[$i] | gsub("<[^>]*>"; "") | gsub("\\p{Default_Ignorable_Code_Point}"; "") | gsub("[^[:alnum:]]"; "")
      | test("changelog"; "i"))
    and ($l[$i] | test($re; "i") | not))
  | "#\($n)\tL\($i + 1)\t\($l[$i] | shown)"' "$D/descriptions.json"
EOF
)"
```

1. Record the tag, its commit and the `main` commit from the output line that starts with `tag` in the release pull request. If the list reaches `--limit`, replace each of the three `300`s in the commands with a larger number and run them again. Run them again just before the release pull request merges, and update it if `main` has moved. GitHub reads the date in `merged:>=` as a UTC day, so the list also holds pull requests merged earlier that day, which the tag already contains. `release.json` keeps only the pull requests whose merge commit is on `main` after the tag, and output (1) gives the counts. Outputs (4), (5) and (9) read `descriptions.json`, which holds the pull requests in `release.json` and each pull request that output (2) marks `not in release.json`, read from GitHub by its number.
2. Classify each line of output (4) by the line format as an entry, a `none` or a reported issue, or as not a changelog line when it is not meant as one, such as prose or a table row that names a change log. A line that starts with `Changelog:` is always an entry, a `none` or a reported issue. The counts add up to the number of lines in output (4), not counting the lines whose number ends in `+`. A line with `�` in it is not in either form. Classify each line of output (9) as a reported issue when it is meant as a changelog line, or as not a changelog line, such as prose, a link, a line of the pull request template or a mention of `CHANGELOG.md`; these counts add up to the number of lines in output (9). Each entry becomes `- <entry> ([#123](https://github.com/tokenpak/tokenpak/pull/123))` under its section, with the number of its pull request.
3. Keep every entry under `## [Unreleased]`, including entries added through `CONTRIBUTING.md`, and move them with their sections into the new `## [X.Y.Z] — YYYY-MM-DD` section. When a line has the same section and text as an entry already there, list the entry once, with the pull request link. Leave out the entries of a pull request that a later pull request reverts, and list both pull requests. Output (8) lists the commits whose message mentions a revert; check each one, and note that a revert whose message does not say so is not listed.
4. List each pull request in output (5) in the release pull request. The task for the release names them as well. Mark the ones that output (6) or a link in `## [Unreleased]` shows already have an entry. Outputs (6) and (7) list commits on `main`: a commit is the merge commit of the pull request in `release.json` whose `mergeCommit.oid` starts with it, and otherwise output (2) lists the pull requests that GitHub links to it. A `.changeset/` file in output (7) explains a public API change for the snapshot check and is not an entry; when it describes a user-visible change, compare it with the entries of its pull request, and list that pull request here if it has none.
5. List each reported issue in the release pull request with its pull request number, the line and how it was resolved. An author can fix a line after merge by editing the pull request description, because the commands read its current text. Reported issues are:
   - each commit in output (2) that GitHub links to no pull request, such as a direct push or a pull request number that GitHub does not resolve. A commit in output (2) that GitHub links only to pull requests in `release.json`, such as an earlier commit of a listed pull request merged by rebase, is not a reported issue;
   - each pull request that output (2) marks `not in release.json`, such as a pull request merged by rebase or squash that the search did not list. The commands read its record from GitHub into `descriptions.json`, which outputs (4), (5) and (9) read, so steps 2 to 4 apply to it as to a listed pull request. List it here once, even when several commits link to it;
   - each pull request in output (3);
   - a line in neither form, such as one with no section or no entry, `Changelog: None`, or text after `none` other than a reason in parentheses and a final period;
   - a section that is not accepted, including another capitalization such as `fixed` or an older heading such as `Removed`;
   - a line of output (4) or (9) that is meant as a changelog line and does not start with `Changelog:`, such as one that is indented, follows a list marker, a number or a task-list box, has a word before `Changelog`, is in bold or lowercase, or has no colon after `Changelog`;
   - a `Changelog:` line inside a fenced code block or an HTML comment, which does not count as an entry;
   - a line followed by a line whose number ends in `+` and that continues the entry;
   - a pull request with both `Changelog: none` and entry lines, whose entries wait until it is resolved;
   - a line whose pull request an entry under `## [Unreleased]` already links with a different section or text, so that only one is kept;
   - an entry under `## [Unreleased]` with no pull request link or under a heading that is not accepted. `git --no-replace-objects log --no-show-signature --first-parent -S'<words of the entry>' --format='%h %s' <tag commit>..<main commit> -- ':(top)CHANGELOG.md'`, with the two commits from the output line that starts with `tag`, finds the commit on `main` that added it, and its pull request is found as for output (6) in step 4.

The commands find the release range, the pull requests outside it, release commits that no listed pull request merged with the pull requests that GitHub links to them, marking and reading each one that is not in `release.json`, the candidate lines with their line numbers and the lines that follow them, the pull requests without a line, the commits on `main` that edited `CHANGELOG.md`, the changeset files, the commits that mention a revert and every other line that mentions a change log in pull requests that have a `Changelog:` line. A line mentions a change log when, after HTML tags and invisible characters (Unicode `Default_Ignorable_Code_Point`) are removed, its letters and digits contain the ASCII letters `changelog` in any case, so `Change log:`, `CHANGE-LOG`, `<b>Change</b>log` and a word broken by an invisible character count. A word written with character references such as `&#103;`, or with other letters, such as fullwidth, small capital, mathematical or look-alike letters of another script, does not count. A pull request with no `Changelog:` line is listed in output (5) whatever its other lines say, and a line that does not mention a change log is not a changelog line. The commands read each of `\r\n`, `\r` and `\n` as a line break, as Markdown does, because many pull request descriptions end their lines with `\r\n`. Classifying each line of outputs (4) and (9), finding lines inside fenced code blocks and HTML comments (in `descriptions.json`), and comparing entries with `## [Unreleased]` and with changeset files are done by hand. Delete the printed directory when the release pull request is ready.

## How a fix is tested

1. Cover the full class of a finding. Search for other instances of the same function, parse call or field name. Test each supported input shape, including records from older versions, summaries without lists, null, NaN, infinity, negative numbers, fractional numbers, booleans and missing values. List any instance left out of scope, with its file and line, in the Verification section of the pull request.
   Also test integers too large for a float (for example `10**400`) wherever a value reaches float arithmetic or a float conversion. When a loader fills a default for a missing value, a decision that compares, ranks or filters by that value checks that the value was present, and its tests remove the key on each side of the comparison. A malformed value of a new or optional field in one record of a catalog or settings file is reported for that record and does not stop the loader from reading the others. Guards, accounting checks and stores that refuse bad data keep their existing refusal behavior. If a malformed field is subject to one of those refusals, the affected operation still fails closed even when the loader reports the bad record and continues reading other records. A check that accepts input, or decides whether a record is eligible, names what it accepts (the types, the status or mode values, whether a list may be empty) and refuses or skips everything else. For each field that the check reads, its tests include an empty list, an unknown value of a field with a fixed set of values, and an object of a type the code does not support. A value that the check accepts, such as a fractional count, is tested through each place that uses it, such as a slice bound, an index or a range. Where a test pins a fallback or a pass-through for an unknown value, such as a setting that takes its default or a message role that an adapter forwards, that behavior stays. Use text that UTF-8 cannot encode, such as a lone surrogate (the JSON escape `\ud800`), to test each text field that reaches a hash or an ID, a file, a provider request or a JSON response, and test any request field copied into a response through the rendered response, verifying that the endpoint returns HTTP 400 or 422, library or command-line code raises its own validation error naming the field, or the loader reports the malformed record as described above, as applicable, without returning HTTP 500 or allowing an uncaught `UnicodeEncodeError`.
2. Test decisions about who owns a stored value in uninstall, restore, migrate and doctor across sequences of state: install, a user edit, a second install or uninstall, a backup from an earlier cycle, a value equal to one from another cycle, and an environment setting. If ownership is unclear, keep the user's value.
3. When you add or tighten a validator, release gate, workflow or topology test, write one regression test for each way the check could be defeated, and confirm that each regression test fails against the weak check. Cover masked exit codes (`|| true`, `; exit 0`, `continue-on-error`), test selection and disabling flags (`-k`, `-m`, `--deselect`, `--ignore`, `--no-cov`), omitted paths, extra arguments, `env` at step, job and workflow level, `shell` and `working-directory` at step level, `defaults` at workflow and job level, `PYTEST_ADDOPTS`, earlier writes to `GITHUB_ENV` or `PATH`, coverage configuration and `conftest.py`. Also cover a step added or changed before the checked command, such as a new `uses:` action or new inputs of a checkout or setup action, and configuration files that the checked tool reads from the repository, such as `.npmrc` in an audited directory. Where the workflow allows it, the test pins the job through the checked step. It checks the step order and the full set of keys and expected values for each preceding step and the checked step, including action inputs. It also pins relevant job-level settings such as `runs-on`, `container`, `strategy`, `if`, `continue-on-error` and `concurrency`, workflow-level settings such as `on` and `concurrency`, and `env` and `defaults` at both levels. Pinning the expected settings catches any unexpected change to those controls, including ways to skip or weaken the check that the regression cases do not anticipate. It checks an action by its name and a full commit SHA of any value, so that an update of the action needs no change to the test.

   For a check that a set of inputs is covered (lockfiles, test files, packages), each input it counts as covered is one that the real tool reads: `npm audit` audits one npm lockfile per directory (`npm-shrinkwrap.json` wins over `package-lock.json`), not the tree that `pnpm-lock.yaml` or `yarn.lock` pins, so an audited directory with two lockfiles fails the check.
4. When another TokenPak loader also reads a file, use the same encoding, key handling and merge order as that loader. Test the same inputs through both readers.
5. Scripts that record results, including harnesses, matrices and reports, must fail when they cannot write their output. Test that failure path.
6. After a change under `sdk/src`, run `npm run build` in `sdk/`, commit the `sdk/dist` output, and test through the package entry point (`sdk/dist/index.js`) as well as the source. `.gitignore` ignores `dist/`, so add new build files with `git add -f sdk/dist`. After a change to a SQLite table or index, run `python scripts/release_gate/gen_telemetry_schema.py` from the repository root with this checkout installed (`pip install -e ".[dev]"`). Without `--check` it writes the snapshot; `--check` only compares. Commit `tokenpak/_snapshots/telemetry-schema.json` and run `python -m pytest -q tests/release_gate/test_telemetry_schema_snapshot.py` before pushing.
7. A document that tells a reader to set up or run something (a replay, a qualification, a release step) names the exact versions that the recorded run used (Python, Node, OS), and is checked on each version that it or a file it points to allows: each lockfile installs there and `pip check` passes, or the document names only the versions that work. A syntax check of its commands is not enough.
8. Test a fix through each production caller of the changed code, such as the endpoint, guard or CLI command. When behavior must be preserved under a condition such as a live writer, a commit from another process, a large file or a platform-specific branch, run the same probe on the base and head. Report both results in the Verification section, including latency and errors where applicable.
9. When a fix adds a resource such as a temporary copy or snapshot, a staging file, a lock or another connection, test failure cases on the base and head. Cover applicable cases such as a missing or read-only temporary directory, a full disk, a denied copy, a held lock or a commit during the copy. On failure, preserve the base behavior for file selection and write destinations, and report that the check could not run. Report a file as invalid or missing only when verification establishes that result.
10. Code that seeds, rotates, cleans up or migrates files holding user records acquires its lock before resolving home and file paths and writes through symlinks while preserving them. For an existing record, use its file-specific lookup when one exists. The shared lookup takes the first match in a nonblank `TOKENPAK_HOME` (trim whitespace and expand a leading tilde), then `~/.tpk/`, then `~/.tokenpak/`, skipping duplicate paths. For `monitor.db`, try `TOKENPAK_DB` first, using `TOKENPAK_MONITOR_DB` as the override only when `TOKENPAK_DB` is unset or blank. Then search only the scoped `TOKENPAK_HOME` if set, or search `~/.tpk/monitor.db`, `~/.tokenpak/monitor.db`, and `~/tokenpak/monitor.db` in that order. Use the first usable database with the `requests` table. If none is usable, reads return no path and writes default to the scoped home or `~/.tpk/`. For `license.json`, reads and writes use `TOKENPAK_LICENSE_FILE` when set to a nonempty value, then `<TOKENPAK_HOME>/license.json` when scoped, even if the file is absent. Without either override, prefer an existing `~/.tpk/license.json` over an existing `~/.tokenpak/license.json`. If neither exists, reads use `home()` and writes use `write_home()`. `tokenpak home migrate` uses the two default homes when `TOKENPAK_HOME` is unset or blank and `~/.tokenpak/` exists as a directory. It leaves the legacy tree in place. The dry-run idle probe can checkpoint a WAL for an existing canonical SQLite database. Migration copies and merges require apply while TokenPak is idle. Apply can save conflicting legacy data beside the canonical file as `<name>.legacy` and saves copies of existing targets it changes at `~/.tpk/backups/home-migrate-<UTC timestamp>/<relative path>`. These migration archives are for manual recovery only. Runtime lookup never searches them automatically. Test with a size limit small enough for one operation to rotate more than once, with a concurrent migration, and with symlinked active and backup files. Check that every real record survives each test.
11. A test that guards against a loop that does not end, such as a loop bounded by a value from a catalog, a settings file or a request, runs the call where the test can stop it. The test stops and reaps the call at its time limit and when the test fails or exits early, for example by killing and waiting for a child process in a `finally` block or using a subprocess timeout that kills and waits for the child. The test must not leave the child or thread running. A thread that keeps looping after the test fails stays active and keeps the interpreter busy, so later tests can slow down or reach their time limits. A case that reaches such a loop in the test's own thread carries a short time limit of its own (`@pytest.mark.timeout`), so that a run against the base code does not wait for the suite's limit on each case. A test that waits for a lock, a socket or an event may keep the thread pattern that the suite already uses.
12. Put a new or changed test under `tests/`. CI does not collect `tokenpak/tests/` and runs only the files there that the `python_proxy` job of `.github/workflows/risk-selected-ci.yml` names. `tests/lint/test_uncollected_test_files.py` fails when another file there is added or changed. Do not add a line to `tests/lint/uncollected_test_files.txt`. Replace the hash of a line only when the edit changes no test, and name the file in the pull request description.
