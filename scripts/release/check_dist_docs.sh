#!/usr/bin/env bash
# Check the wheel and sdist in dist/ against their commit and the guides, with the last
# public wheel from PyPI. Usage: check_dist_docs.sh MANIFEST (a new file outside dist/).
# The commit needs a local tag of its version. Nothing is uploaded.
set -euo pipefail
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
python -m pip download -q --no-deps --only-binary :all: --dest "$work" tokenpak
args=()
for role in published-wheel wheel sdist; do
  case "$role" in
    published-wheel) file=("$work"/*.whl) ;;
    wheel) file=(dist/*.whl) ;;
    sdist) file=(dist/*.tar.gz) ;;
  esac
  args+=("--$role" "${file[0]}" "--$role-sha256" "$(sha256sum < "${file[0]}" | cut -d' ' -f1)")
  if [ "$role" != published-wheel ]; then
    python -m venv "$work/$role"
    bin="$work/$role/bin"
    [ -d "$bin" ] || bin="$work/$role/Scripts"  # Windows
    "$bin/python" -m pip install -q "${file[0]}"
    args+=("--$role-python" "$bin/python")
  fi
done
python scripts/release/verify_artifact_docs.py --revision "$(git rev-parse HEAD)" \
  "${args[@]}" --output "$1"
