#!/bin/bash
# Run one phase (A or B) of the CLI qualification matrix. See README.md.
# Exit status: 0 when every case ran and was recorded, whatever the CLI returned;
# 1 when setup is unusable (no case runs) or the client did not start in a case;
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
[ -f "$L" ] || printf '{"synthetic": "sentinel-not-a-license", "signature": "UNSIGNED"}\n' > "$L" || die "cannot write $L"
[ -f "$B" ] || printf '\x00\x01\xffSYNTHETIC-BINARY-SENTINEL\x00' > "$B" || die "cannot write $B"
echo "before $(sha256sum < "$L" | cut -c1-64) $(sha256sum < "$B" | cut -c1-64)" >> "$E/sentinels.txt"
nostart=0
run(){
 n=$1; shift; timeout 30 "$@" >"$E/$n.out" 2>"$E/$n.err"; rc=$?
 echo "$n exit=$rc : $*" | tee -a "$E/matrix.txt"
 [ $rc -eq 2 ] && echo "WARNING $n exit 2 = usage error, NOT a product outcome" | tee -a "$E/matrix.txt"
 case $rc in 125|126|127) nostart=1; echo "ERROR $n exit $rc = the client did not start, NOT a product outcome; see evidence/$n.err" | tee -a "$E/matrix.txt" ;; esac
 return 0
}
if [ "$phase" = A ]; then
 run A1-version "$P/tokenpak" --version
 run A2-license-json "$P/tokenpak" license --json
 run A3-activate-malformed "$P/tokenpak" activate SYNTHETIC-MALFORMED-TOKEN-0000
 run A4-plan "$P/tokenpak" plan
 run A5-doctor "$P/tokenpak" doctor
else
 run B1-license "$P/tokenpak" license --json
 run B2-version "$P/tokenpak" --version
 run B3-compress "$P/tokenpak" compress --help
 run B4-activate-short "$P/tokenpak" activate bad
fi
echo "after-$phase $(sha256sum < "$L" | cut -c1-64) $(sha256sum < "$B" | cut -c1-64)" >> "$E/sentinels.txt"
[ "$nostart" = 0 ] || die "the client did not start in at least one phase $phase case, so this phase is not qualification evidence; see $E/matrix.txt"
