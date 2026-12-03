# CLI qualification harness

Runs the real `tokenpak` CLI as subprocesses against an isolated home, with outbound sockets and key generation blocked, and records each exit code plus a before and after hash of synthetic license files. It contacts no service and creates no key.

## Targets

Qualify each Python version that the release workflow tests: CPython 3.10, 3.11, 3.12 and 3.13 on Linux x86-64. These are the versions in the `test` job of `.github/workflows/release.yml`, which runs on `ubuntu-latest`, and they match the package's `requires-python = ">=3.10"` and its version classifiers. Give each target its own `QUAL_WORK`, with a `venv-client` built from that target's Python, and keep each target's `evidence` directory.

Run the harness on Linux. The script needs bash, the GNU coreutils `timeout` and `sha256sum`, and a virtual environment with a `bin/` directory. Windows virtual environments use `Scripts\` instead, so the script does not run there as written.

The client lock must give every target its full dependency closure. Python 3.10 also needs `tomli`, `exceptiongroup` and `async-timeout`, which apply only below Python 3.11.

## Set up

Run every Set up and Run command from `scripts/release/cli_qualification` in a checkout of this repository. The commands name `requirements-client.lock.txt`, `guard_sitecustomize.py` and `run-matrix.sh` by paths relative to that directory. Repeat these steps for each target.

1. Choose a work directory, export its path as `QUAL_WORK` and create it, for example `export QUAL_WORK="$HOME/tokenpak-qual/py3.12"` and then `mkdir -p "$QUAL_WORK"`. The path can be absolute or relative, and it can contain spaces. `run-matrix.sh` resolves a relative path from the directory you run it in, before it changes directory, so a relative path works only when Set up and Run use the same directory.
2. Create the client environment at `$QUAL_WORK/venv-client` with the target's Python, for example `python3.12 -m venv "$QUAL_WORK/venv-client"`. `run-matrix.sh` runs the CLI from `$QUAL_WORK/venv-client/bin/tokenpak`, so the client must be at that path. Do not move or copy the work directory after this step: the environment's scripts start Python by its absolute path. Install the pinned client closure, which is selected from `uv.lock` (official PyPI, wheel hashes):
   `"$QUAL_WORK/venv-client/bin/python" -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-client.lock.txt`.
   Then install the wheels under test with `--no-deps --no-index` and run `"$QUAL_WORK/venv-client/bin/python" -m pip check` to confirm the dependency closure.
3. Copy the guard into the work directory: `mkdir -p "$QUAL_WORK/guard"` and then `cp guard_sitecustomize.py "$QUAL_WORK/guard/sitecustomize.py"`. The script puts that directory on `PYTHONPATH`, so every child process blocks outbound sockets and key generation.
4. Create the home and evidence directories: `mkdir -p "$QUAL_WORK/home/.tokenpak" "$QUAL_WORK/evidence"`.

## Refresh the client lock

Refresh `requirements-client.lock.txt` manually when the qualification client's dependencies change. Dependabot's pip requirements updater can replace hashes for a new pin using package-index metadata. This harness needs the full client dependency closure and wheel hashes selected from the repository's resolved `uv.lock`. [Dependabot requirements updater](https://github.com/dependabot/dependabot-core/blob/main/python/lib/dependabot/python/file_updater/requirement_replacer.rb)

1. Start from the repository's updated `uv.lock`. Review the dependencies of the client wheels under test, including transitives and markers for every target in Targets.
2. For each changed or added dependency, copy the exact version and the SHA-256 hashes from the matching official PyPI `wheels` entries in `uv.lock`. Include the wheels needed by the qualification environments. Each requirement must have an exact `name==version` pin and at least one `--hash=sha256:…`. Remove entries that have left the client closure.
3. In a fresh virtual environment for each qualification target, install the refreshed lock with `python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-client.lock.txt`. Install the wheels under test with the flags in Set up, run `python -m pip check` to check the dependency closure, then rerun both qualification phases.

## Run

With `QUAL_WORK` exported, run `bash run-matrix.sh A` and then `bash run-matrix.sh B` from the directory you used for Set up.

- Phase A: `--version`, `license --json`, `activate` with a synthetic key that passes the shape check, `plan` and `doctor`.
- Phase B: `license --json`, `--version`, `compress --help` and `activate` with a key that is too short.

`run-matrix.sh` reads `QUAL_WORK` and runs every case with `$QUAL_WORK/venv-client/bin/tokenpak`, the client environment from Set up step 2. It does not activate an environment or look up `tokenpak` on `PATH`. Before any case runs, it checks the setup. It exits 1 with a message that names what to fix when:

- `QUAL_WORK` is unset or empty, or is not a directory it can enter.
- `$QUAL_WORK/venv-client/bin/tokenpak` is missing, is not an executable file, or is not readable. Python reads the script to run it, so a client without read permission cannot start.
- The client does not start with a `#!` line, or it is a `/bin/sh` script other than the one that pip and uv write when the interpreter path is long or contains a space. The client must be the console script that pip installs in Set up step 2.
- The client's interpreter does not start, for example because the work directory moved after Set up step 2, or the guard is not active in it. See the guard check below.
- `$QUAL_WORK/guard/sitecustomize.py` is missing or unreadable.
- `$QUAL_WORK/evidence` or `$QUAL_WORK/home/.tokenpak` is not a writable directory, or a symbolic link in the work directory leads to it, so the phase would write outside the work directory. Create both with `mkdir` as in Set up step 4.
- An evidence file the phase writes (`matrix.txt`, `sentinels.txt`, or a case's `<case>.out` or `<case>.err`) exists but is not a writable regular file. Examples are a directory, a read-only file, a FIFO, and a symbolic link, including a link to a regular file, a device or a missing path. Move it aside, or make it writable if it is a read-only file, then run the phase again.
- A sentinel file in `$QUAL_WORK/home/.tokenpak` (`license.json` or `license.bin-sentinel`) exists but is not a regular file, or is a symbolic link.
- An evidence file or a sentinel file has more than one hard link. Writing it would change the same file under its other names.
- `timeout`, `sha256sum` or `stat` is not on `PATH`.

It exits 2 when the phase argument is not `A` or `B`.

The script sets these variables, using the resolved absolute path of `QUAL_WORK`, and then runs from `$QUAL_WORK`:

- `HOME` to `$QUAL_WORK/home` and `TOKENPAK_HOME` to `$QUAL_WORK/home/.tokenpak`.
- `PYTHONPATH` to `$QUAL_WORK/guard`, replacing any value from your shell.
- `HTTP_PROXY` and `HTTPS_PROXY` to empty values, and `NO_PROXY` to `*`.
- `PYTHONDONTWRITEBYTECODE` to `1`.

Every other variable comes from your shell, including `PATH`, any other `TOKENPAK_*` variable and lowercase proxy variables such as `https_proxy`. To run without them, start the script with an empty environment, for example `env -i PATH="$PATH" QUAL_WORK="$QUAL_WORK" bash run-matrix.sh A`.

After the path checks and before it writes anything, the script checks the guard in the client's own Python. It reads the client's first line and starts the interpreter that line names, with that line's argument if it has one. When the first line is `#!/bin/sh` and the second is the `'''exec'` line that pip and uv write, it runs that line instead. The interpreter starts with the variables above and from `$QUAL_WORK`, as in a case, but runs a check in place of the client script. The check passes when Python loaded `sitecustomize` from `$QUAL_WORK/guard/sitecustomize.py`, and when each socket function that the guard replaces, and each key generation function if `cryptography` is installed, is the guard's replacement and raises the guard's error. The check calls only those replacements, so it opens no socket and creates no key. If the check fails, the script exits 1 with the reason and runs no case. It fails for a guard file that does not load or does not block, for an interpreter started with an option such as `-E`, `-I` or `-S` that skips `PYTHONPATH` or `sitecustomize`, and for an interpreter that is missing.

Each case writes `<case>.out` and `<case>.err` under `evidence/` and appends its exit code to `evidence/matrix.txt`. Each phase adds the license and binary sentinel hashes to `evidence/sentinels.txt` before and after its cases. The script records each exit code from the CLI as a case result, failures included, and exits 0 when every case has run. It flags exit code 2 as a usage error, not a product outcome. If the client does not start in a case (exit code 125, 126 or 127 from `timeout`), the script marks that case `ERROR`, finishes the phase and exits 1, because the phase is not qualification evidence. The guard check finds a missing interpreter before any case runs, so this applies only to a start that fails during the phase.

Before it starts the client for a case, the script removes that case's `.out` and `.err` from an earlier run and creates them again. It refuses to create a file where any path appeared in between, so a CLI exit code is recorded only for a case whose output files were created. The script writes nothing through a link: before each write, it checks again that the evidence path is not a symbolic link and has one hard link, and it creates a missing sentinel file only where no path exists. It checks every line it appends to `matrix.txt` and `sentinels.txt`, and it records a sentinel hash only after it has read the file. If an evidence path becomes a link during the phase, or the script cannot create or write an evidence file or read a sentinel file, it stops the phase at once, starts no further case and exits 1 with a message that names the path. The phase is not qualification evidence. Lines that the phase already appended stay in `matrix.txt` and `sentinels.txt`, the last one possibly cut short, and `sentinels.txt` has no complete `after-` line for that run. Fix the path and run the phase again.

## What to expect

`tokenpak activate <key>` with a key that passes the shape check stores and stages it: exit 0, status `pending_validation`. It rewrites a license file that is not a current paid license, so the license sentinel's hash changes after phase A. A key that fails the shape check (empty, fewer than 16 characters, characters outside the allowed set, or a placeholder string) exits 1 and leaves the file's bytes unchanged.

## Limits

The sentinel license is not a signed license, so unchanged bytes do not show that a valid signed license is preserved. The OSS CLI has no signature-failure path without the Pro daemon, and a staged activation is not one. The harness does not qualify any server environment.

The client writes its own output to the case's `.out` and `.err` files, so the script cannot see a write error inside the client, such as a full disk during a case. Such an error shows only in the case's exit code and output.

The guard check shows that the guard is active when the client's Python starts. It does not run the client, so it cannot show that client code leaves the guard's replacements in place after startup.
