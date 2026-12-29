# CLI qualification harness

Runs the real `tokenpak` CLI as subprocesses against an isolated home, with outbound sockets and key generation blocked, and records each exit code plus a before and after hash of synthetic license files. It contacts no service and creates no key.

## Targets

Qualify each Python version that the release workflow tests: CPython 3.10, 3.11, 3.12 and 3.13 on Linux x86-64. These are the versions in the `test` job of `.github/workflows/release.yml`, which runs on `ubuntu-latest`, and they match the package's `requires-python = ">=3.10"` and its version classifiers. Give each target its own `QUAL_WORK`, with a `venv-client` built from that target's Python, and keep each target's `evidence` directory.

Run the harness on Linux. The script needs bash, the GNU coreutils `timeout` and `sha256sum`, and a virtual environment with a `bin/` directory. Windows virtual environments use `Scripts\` instead, so the script does not run there as written.

The client lock must give every target its full dependency closure. Python 3.10 also needs `tomli`, `exceptiongroup` and `async-timeout`, which apply only below Python 3.11.

## Set up

Repeat these steps for each target.

1. Choose a work directory and export it as `QUAL_WORK`.
2. Create the client environment at `$QUAL_WORK/venv-client` with the target's Python, for example `python3.12 -m venv "$QUAL_WORK/venv-client"`. `run-matrix.sh` runs the CLI from this path. From this directory, install the pinned client closure, which is selected from `uv.lock` (official PyPI, wheel hashes):
   `"$QUAL_WORK/venv-client/bin/python" -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-client.lock.txt`.
   Then install the wheels under test with `--no-deps --no-index` and run `"$QUAL_WORK/venv-client/bin/python" -m pip check` to confirm the dependency closure.
3. Copy `guard_sitecustomize.py` to `$QUAL_WORK/guard/sitecustomize.py`. The script puts that directory on `PYTHONPATH`, so every child process blocks outbound sockets and key generation.
4. Inside `$QUAL_WORK`, create the directories `home/.tokenpak` and `evidence`.

## Refresh the client lock

Refresh `requirements-client.lock.txt` manually when the qualification client's dependencies change. Dependabot's pip requirements updater can replace hashes for a new pin using package-index metadata. This harness needs the full client dependency closure and wheel hashes selected from the repository's resolved `uv.lock`. [Dependabot requirements updater](https://github.com/dependabot/dependabot-core/blob/main/python/lib/dependabot/python/file_updater/requirement_replacer.rb)

1. Start from the repository's updated `uv.lock`. Review the dependencies of the client wheels under test, including transitives and markers for every target in Targets.
2. For each changed or added dependency, copy the exact version and the SHA-256 hashes from the matching official PyPI `wheels` entries in `uv.lock`. Include the wheels needed by the qualification environments. Each requirement must have an exact `name==version` pin and at least one `--hash=sha256:…`. Remove entries that have left the client closure.
3. In a fresh virtual environment for each qualification target, install the refreshed lock with `python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-client.lock.txt`. Install the wheels under test with the flags in Set up, run `python -m pip check` to check the dependency closure, then rerun both qualification phases.

## Run

`run-matrix.sh` reads `QUAL_WORK` and runs every case with `$QUAL_WORK/venv-client/bin/tokenpak`, the client environment from Set up step 2. It does not activate an environment or look up `tokenpak` on `PATH`, so the client environment must be at that path. The script sets `HOME` to `$QUAL_WORK/home` and `TOKENPAK_HOME` to `$QUAL_WORK/home/.tokenpak`, puts `$QUAL_WORK/guard` on `PYTHONPATH`, empties `HTTP_PROXY` and `HTTPS_PROXY`, and runs from `$QUAL_WORK`. It leaves other `TOKENPAK_*` variables in place, so run it from a shell where none are set.

With `QUAL_WORK` exported, run `bash run-matrix.sh A` and then `bash run-matrix.sh B`. Each case writes `<case>.out` and `<case>.err` under `evidence/`, appends its exit code to `evidence/matrix.txt` (an exit code of 2 is flagged as a usage error, not a product outcome) and adds the license and binary sentinel hashes to `evidence/sentinels.txt`.

- Phase A: `--version`, `license --json`, `activate` with a synthetic key that passes the shape check, `plan` and `doctor`.
- Phase B: `license --json`, `--version`, `compress --help` and `activate` with a key that is too short.

Before the first case, the script checks the setup: `QUAL_WORK`, the client, the guard and the two directories of step 4. If a part is missing it names the part and the step, runs no case and exits 1. It also exits 1 when it cannot open an evidence file, or when the client does not start in a case (exit code 125, 126 or 127 from `timeout`, marked `ERROR` in `matrix.txt`). It exits 2 when the phase is not `A` or `B`. Exit 0 means that every case ran and is recorded, whatever exit code the CLI returned. It does not notice a disk that becomes full while a case writes its output: make sure that there is free space. The script checks that the guard file is there, not that the client's Python loads it.

## What to expect

`tokenpak activate <key>` with a key that passes the shape check stores and stages it: exit 0, status `pending_validation`. It rewrites a license file that is not a current paid license, so the license sentinel's hash changes after phase A. A key that fails the shape check (empty, fewer than 16 characters, characters outside the allowed set, or a placeholder string) exits 1 and leaves the file's bytes unchanged.

## Limits

The sentinel license is not a signed license, so unchanged bytes do not show that a valid signed license is preserved. The harness does not cover the signature check of `tokenpak activate <file>`, and a staged activation is not one. The harness does not qualify any server environment.
