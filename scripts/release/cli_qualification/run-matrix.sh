#!/bin/bash
# Run one phase (A or B) of the CLI qualification matrix. See README.md.
# Exit status: 0 when every case ran and was recorded, whatever the CLI returned;
# 1 when setup is unusable (no case runs), when an evidence file cannot be written
# or a sentinel file read (the phase stops there), or when the client did not start in a case;
# 2 when the phase argument is not A or B.
die(){ printf 'run-matrix.sh: %s\n' "$*" >&2; exit 1; }
phase=${1-}
case $phase in A|B) ;; *) echo "usage: QUAL_WORK=<work directory> bash run-matrix.sh A|B" >&2; exit 2;; esac
for c in timeout sha256sum; do command -v "$c" >/dev/null || die "$c not found on PATH; install GNU coreutils"; done
[ -n "${QUAL_WORK-}" ] || die "set QUAL_WORK to the qualification work directory (README.md, Set up step 1)"
# Resolve a relative QUAL_WORK from the invocation directory before changing directory.
case $QUAL_WORK in /*) d=$QUAL_WORK; rel= ;; *) d=./$QUAL_WORK; rel=" (relative to $PWD)" ;; esac
W=$(cd -P -- "$d" 2>/dev/null && pwd -P) || die "QUAL_WORK is not a directory you can enter: $QUAL_WORK$rel (README.md, Set up step 1)"
P=$W/venv-client/bin; E=$W/evidence; T=$W/home/.tokenpak; G=$W/guard/sitecustomize.py
[ -e "$P/tokenpak" ] || die "client not found: $P/tokenpak; create the client environment at $W/venv-client and install the wheels under test (README.md, Set up step 2)"
[[ -f $P/tokenpak && -x $P/tokenpak ]] || die "client is not an executable file: $P/tokenpak (README.md, Set up step 2)"
[[ -f $G && -r $G ]] || die "guard not found: $G; copy guard_sitecustomize.py there (README.md, Set up step 3)"
for x in "$E" "$T"; do [[ -d $x && -w $x ]] || die "not a writable directory: $x (README.md, Set up step 4)"; done
export HOME="$W/home" TOKENPAK_HOME="$T" PYTHONPATH="$W/guard" HTTP_PROXY='' HTTPS_PROXY='' NO_PROXY='*' PYTHONDONTWRITEBYTECODE=1
cd -- "$W" || die "cannot change to $W"
L=$T/license.json; B=$T/license.bin-sentinel
# Evidence I/O: a path that exists must be a regular file, and every write and sentinel read is checked.
usable(){ [[ -f $1 && -w $1 ]] || [[ ! -e $1 && ! -L $1 ]] || die "evidence path exists but is not a writable regular file: $1; move it aside, or make it writable if it is a read-only file, then rerun phase $phase"; }
ioerr(){ die "could not write $1 (see the error above), so phase $phase stopped and is not qualification evidence; fix it and rerun phase $phase"; }
put(){ printf '%s\n' "$2" >>"$1" || ioerr "$1"; }
rec(){ echo "$1"; put "$E/matrix.txt" "$1"; }
sentinel(){
 local l b
 l=$(sha256sum <"$L") || die "could not read $L to record its hash, so phase $phase is not qualification evidence"
 b=$(sha256sum <"$B") || die "could not read $B to record its hash, so phase $phase is not qualification evidence"
 put "$E/sentinels.txt" "$1 ${l:0:64} ${b:0:64}"
}
nostart=0
run(){
 n=$1; shift
 # Open the case outputs before starting the client, so an output error is not taken for a CLI exit code.
 exec 3>"$E/$n.out" || ioerr "$E/$n.out"
 exec 4>"$E/$n.err" || ioerr "$E/$n.err"
 timeout 30 "$@" >&3 2>&4 3>&- 4>&-; rc=$?
 exec 3>&- 4>&-
 rec "$n exit=$rc : $*"
 [ $rc -eq 2 ] && rec "WARNING $n exit 2 = usage error, NOT a product outcome"
 case $rc in 125|126|127) nostart=1; rec "ERROR $n exit $rc = the client did not start, NOT a product outcome; see evidence/$n.err" ;; esac
 return 0
}
check(){ usable "$E/$1.out"; usable "$E/$1.err"; }
cases(){ # $1 is check (before any write) or run
 if [ "$phase" = A ]; then
  $1 A1-version "$P/tokenpak" --version
  $1 A2-license-json "$P/tokenpak" license --json
  $1 A3-activate-malformed "$P/tokenpak" activate SYNTHETIC-MALFORMED-TOKEN-0000
  $1 A4-plan "$P/tokenpak" plan
  $1 A5-doctor "$P/tokenpak" doctor
 else
  $1 B1-license "$P/tokenpak" license --json
  $1 B2-version "$P/tokenpak" --version
  $1 B3-compress "$P/tokenpak" compress --help
  $1 B4-activate-short "$P/tokenpak" activate bad
 fi
}
usable "$E/matrix.txt"; usable "$E/sentinels.txt"; cases check
for s in "$L" "$B"; do [[ -f $s ]] || [[ ! -e $s && ! -L $s ]] || die "sentinel path exists but is not a regular file: $s; move it aside, then rerun phase $phase"; done
[ -f "$L" ] || printf '{"synthetic": "sentinel-not-a-license", "signature": "UNSIGNED"}\n' > "$L" || die "cannot write $L"
[ -f "$B" ] || printf '\x00\x01\xffSYNTHETIC-BINARY-SENTINEL\x00' > "$B" || die "cannot write $B"
sentinel before
cases run
sentinel "after-$phase"
[ "$nostart" = 0 ] || die "the client did not start in at least one phase $phase case, so this phase is not qualification evidence; see $E/matrix.txt"
