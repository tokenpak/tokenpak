#!/usr/bin/env bash
# Check the wheel and sdist in dist/ against the SHA256SUMS of their build, their commit
# and the guides, with the last public wheel from PyPI. Nothing is uploaded.
# Usage: check_dist_docs.sh MANIFEST (a new file outside dist/).
# The commit needs a local tag of its version.
set -euo pipefail
# Before any installation: exactly one wheel and one sdist, as the build listed them.
names="$(sed -E 's/^[0-9a-f]{64} [ *]//' SHA256SUMS | LC_ALL=C sort)"
if [ "$names" != "$(ls -A dist | LC_ALL=C sort)" ] ||
  ! [[ "$names" =~ ^[^[:space:]/]+\.whl[[:space:]][^[:space:]/]+\.tar\.gz$ ]] ||
  ! (cd dist && sha256sum --check --strict ../SHA256SUMS); then
  echo "::error::dist/ is not the exact file set of SHA256SUMS" >&2
  exit 1
fi
args=()
for role in wheel sdist; do
  case "$role" in wheel) file=(dist/*.whl) ;; sdist) file=(dist/*.tar.gz) ;; esac
  args+=("--$role" "${file[0]}" "--$role-sha256" "$(grep -F "${file[0]#dist/}" SHA256SUMS | cut -c1-64)")
done
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
python -m pip download -q --no-deps --only-binary :all: --dest "$work" tokenpak
public=("$work"/*.whl)
args+=(--published-wheel "${public[0]}")
args+=(--published-wheel-sha256 "$(sha256sum < "${public[0]}" | cut -c1-64)")
for role in wheel sdist; do
  case "$role" in wheel) file=(dist/*.whl) ;; sdist) file=(dist/*.tar.gz) ;; esac
  python -m venv "$work/$role"
  bin="$work/$role/bin"
  [ -d "$bin" ] || bin="$work/$role/Scripts"  # Windows
  "$bin/python" -m pip install -q "${file[0]}"
  args+=("--$role-python" "$bin/python")
done
python scripts/release/verify_artifact_docs.py --revision "$(git rev-parse HEAD)" \
  "${args[@]}" --output "$1"
