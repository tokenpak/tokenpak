#!/bin/bash
# Run phase A or B of the CLI qualification matrix. See README.md.
# Exit 0: every case ran and is recorded, whatever the CLI returned. Exit 1: the setup is incomplete, an
# evidence file cannot be opened or the client did not start. Exit 2: the phase is not A or B.
die(){ echo "run-matrix.sh: $*" >&2; exit 1; }
phase=$1
case $phase in A|B) ;; *) echo "usage: QUAL_WORK=<work directory> bash run-matrix.sh A|B" >&2; exit 2;; esac
[ -n "$QUAL_WORK" ] || die "set QUAL_WORK to the qualification work directory (Set up step 1)"
W=$(CDPATH='' cd -- "$QUAL_WORK" 2>/dev/null && pwd) || die "QUAL_WORK is not a directory: $QUAL_WORK (Set up step 1)"
C=$W/venv-client/bin/tokenpak; E=$W/evidence
[ -f "$C" ] && [ -x "$C" ] || die "client is missing or not executable: $C (Set up step 2)"
[ -f "$W/guard/sitecustomize.py" ] && [ -r "$W/guard/sitecustomize.py" ] || die "guard is missing or not readable: $W/guard/sitecustomize.py (Set up step 3)"
for d in "$W/home/.tokenpak" "$E"; do [ -d "$d" ] && [ -w "$d" ] || die "not a writable directory: $d (Set up step 4)"; done
export HOME="$W/home" TOKENPAK_HOME="$W/home/.tokenpak" PYTHONPATH="$W/guard" HTTP_PROXY='' HTTPS_PROXY='' NO_PROXY='*' PYTHONDONTWRITEBYTECODE=1
cd -- "$W" || die "cannot enter $W"
L=$TOKENPAK_HOME/license.json; B=$TOKENPAK_HOME/license.bin-sentinel
[ -f "$L" ] || printf '{"synthetic": "sentinel-not-a-license", "signature": "UNSIGNED"}\n' > "$L" || die "cannot write $L"
[ -f "$B" ] || printf '\x00\x01\xffSYNTHETIC-BINARY-SENTINEL\x00' > "$B" || die "cannot write $B"
sentinel(){
 l=$(sha256sum < "$L") && b=$(sha256sum < "$B") || die "cannot hash the license files in $TOKENPAK_HOME"
 echo "$1 ${l:0:64} ${b:0:64}" >> "$E/sentinels.txt" || die "cannot write $E/sentinels.txt"
}
record(){ echo "$1"; echo "$1" >> "$E/matrix.txt" || die "cannot write $E/matrix.txt"; }
nostart=
run(){
 n=$1; shift
 # Without this check, a failed redirection would be recorded as an exit code of the CLI.
 : > "$E/$n.out" && : > "$E/$n.err" || die "cannot write $E/$n.out and $E/$n.err"
 timeout 30 "$C" "$@" > "$E/$n.out" 2> "$E/$n.err"; rc=$?
 record "$n exit=$rc : $C $*"
 case $rc in
  2) record "WARNING $n exit 2 = usage error, NOT a product outcome" ;;
  125|126|127) nostart=1; record "ERROR $n exit $rc = the client did not start, NOT a product outcome" ;;
 esac
}
sentinel before
if [ "$phase" = A ]; then
 run A1-version --version
 run A2-license-json license --json
 run A3-activate-malformed activate SYNTHETIC-MALFORMED-TOKEN-0000
 run A4-plan plan
 run A5-doctor doctor
else
 run B1-license license --json
 run B2-version --version
 run B3-compress compress --help
 run B4-activate-short activate bad
fi
sentinel "after-$phase"
[ -z "$nostart" ] || die "the client did not start in at least one case; phase $phase is not qualification evidence, see $E/matrix.txt"
