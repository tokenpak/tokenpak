# Build and check Teacher Pack recipes

The Teacher Pack builder is a legacy Python interface scheduled for
removal in TokenPak 2.0. This guide covers the 1.x repository script.
It reads Markdown notes and the names of Python command files, then
produces a list of suggested notes for each command. It never imports or
executes those command files.

## Try it with two local folders

Run the following with TokenPak installed, from the root of a repository
checkout. Create a new `recipe-demo` directory for this example. These
commands use a POSIX shell.

```bash
mkdir -p recipe-demo/notes recipe-demo/commands
printf '%s\n' '# Deploy' 'Review the release checklist.' > recipe-demo/notes/release.md
touch recipe-demo/commands/deploy.py
python scripts/generate_teacher_recipes.py \
  --source-root recipe-demo/notes \
  --command-root recipe-demo/commands \
  --output-root recipe-demo/reports \
  --strict
```

Expect one recipe, zero missing sources and zero unresolved links.
Open `recipe-demo/reports/v1/intent_recipes.json` and look for `deploy`
under `intent` and the release note under `required_blocks`. Change
`Deploy` to `Review` in that note and run the script again. The source
fingerprint changes, the command loses its required note and the strict
check exits with status 1.

## Choose inputs

Repeat `--source-root` or `--command-root` to include additional directories.
For each option you omit, the script uses `vault`, `commands` or
`teacher-output` under the active TokenPak home. When the active home
does not have that directory, the script uses the first of `~/.tpk` and
`~/.tokenpak` that has it, so the 1.x location `~/.tokenpak` still works.
Set `TOKENPAK_HOME` to keep a project separate. The script then reads and
writes only under that directory. To keep a previous custom directory
layout, pass the three paths explicitly.

The builder searches Markdown recursively. It looks for `.py` command
filenames immediately inside each command directory, ignores names starting
with `__` and converts underscores to hyphens. For example,
`review_changes.py` matches `review-changes` in a note or tag. It considers
roots in the supplied order and sorts paths within each root. The first two
matching notes are required and up to three more are optional.

## Understand the report

Each run writes two JSON files under `v1/` in the output directory. It
replaces previous reports there. The files contain local paths, so review
them before sharing. Run one build at a time for each output directory.
Two runs at the same time can leave the two files from different runs.
The printed summary and the exit status always describe the run itself.

- `intent_recipes.json` lists the selected notes, estimated token cost
  and target. The default budget is 1,600 tokens per recipe. Estimates
  use word counts and can understate dense code and multilingual text.
- `validation_report.json` lists commands without notes, unresolved
  local file links and over-budget recipes. It checks paths relative
  to each note, including percent-encoded names, Windows drive paths
  such as `C:/notes/a.md` and common `[[Note#Heading|label]]` links.
  A wiki link names an existing file such as `[[LICENSE]]`, or else the
  note with `.md` added. It does not check URL reachability or whether a
  heading exists inside a file.

The two reports carry the same `source_fingerprint`. Compare that field
across runs to detect changed notes or command names. It covers the
decoded text of each note and the command names after underscores
become hyphens, so renaming `save_draft.py` to `save-draft.py` keeps it.
A note reached through two source roots counts once. The generation
timestamp can change between identical runs. Existing 1.x reports should
be regenerated once because the fingerprint now includes note contents.

With `--strict`, the script still writes the reports and exits with status
1 for no recipes, missing sources or unresolved links. Budget warnings
remain advisory. Without that option the script prints the same summary
and leaves validation decisions to the caller.
