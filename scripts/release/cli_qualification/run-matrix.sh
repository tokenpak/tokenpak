#!/bin/bash
# Run one phase (A or B) of the CLI qualification matrix. See README.md.
# Exit status: 0 when every case ran and was recorded, whatever the CLI returned;
# 1 when setup is unusable or the guard is not active in the client's Python (no case runs),
# when an evidence path is a link or an evidence file cannot be written or a sentinel file read
# (the phase stops there), or when the client did not start in a case;
# 2 when the phase argument is not A or B.
die(){ printf 'run-matrix.sh: %s\n' "$*" >&2; exit 1; }
phase=${1-}
case $phase in A|B) ;; *) echo "usage: QUAL_WORK=<work directory> bash run-matrix.sh A|B" >&2; exit 2;; esac
for c in timeout sha256sum stat; do command -v "$c" >/dev/null || die "$c not found on PATH; install GNU coreutils"; done
[ -n "${QUAL_WORK-}" ] || die "set QUAL_WORK to the qualification work directory (README.md, Set up step 1)"
# Resolve a relative QUAL_WORK from the invocation directory before changing directory.
case $QUAL_WORK in /*) d=$QUAL_WORK; rel= ;; *) d=./$QUAL_WORK; rel=" (relative to $PWD)" ;; esac
W=$(cd -P -- "$d" 2>/dev/null && pwd -P) || die "QUAL_WORK is not a directory you can enter: $QUAL_WORK$rel (README.md, Set up step 1)"
C=$W/venv-client/bin/tokenpak; E=$W/evidence; T=$W/home/.tokenpak; G=$W/guard/sitecustomize.py
[ -e "$C" ] || die "client not found: $C; create the client environment at $W/venv-client and install the wheels under test (README.md, Set up step 2)"
[[ -f $C && -x $C ]] || die "client is not an executable file: $C (README.md, Set up step 2)"
[[ -r $C ]] || die "client is not readable: $C; Python reads the script to run it, so make it readable (README.md, Set up step 2)"
[[ -f $G && -r $G ]] || die "guard not found: $G; copy guard_sitecustomize.py there (README.md, Set up step 3)"
for x in "$E" "$T"; do
 [[ -d $x && -w $x ]] || die "not a writable directory: $x (README.md, Set up step 4)"
 r=$(cd -P -- "$x" 2>/dev/null && pwd -P) || die "not a directory you can enter: $x (README.md, Set up step 4)"
 # W has no links in it, so a different physical path means a symbolic link inside the work directory.
 [ "$r" = "$x" ] || die "$x leads to $r through a symbolic link, so the phase would write outside the work directory; make it a directory in the work directory (README.md, Set up step 4)"
done
export HOME="$W/home" TOKENPAK_HOME="$T" PYTHONPATH="$W/guard" HTTP_PROXY='' HTTPS_PROXY='' NO_PROXY='*' PYTHONDONTWRITEBYTECODE=1
cd -- "$W" || die "cannot change to $W"
L=$T/license.json; B=$T/license.bin-sentinel
# Evidence I/O: the script writes nothing through a link. A path that exists must be a regular file with one
# hard link, it is checked again before each write, and every write and sentinel read is checked.
nolink(){ # $1 path, $2 start of the message for a symbolic link
 local n
 [[ -L $1 ]] && die "$2: $1; it is a symbolic link, and the script does not write through links. Move the link aside, then rerun phase $phase"
 [[ -f $1 ]] || return 0
 n=$(stat -c %h -- "$1") || die "could not count the hard links of $1, so phase $phase stopped; rerun phase $phase"
 [ "$n" = 1 ] || die "$1 has $n hard links, so writing it would change the same file under its other names; move it aside, then rerun phase $phase"
}
usable(){
 nolink "$1" "evidence path exists but is not a writable regular file"
 [[ -f $1 && -w $1 ]] || [[ ! -e $1 ]] || die "evidence path exists but is not a writable regular file: $1; move it aside, or make it writable if it is a read-only file, then rerun phase $phase"
}
ioerr(){ die "could not write $1 (see the error above), so phase $phase stopped and is not qualification evidence; fix it and rerun phase $phase"; }
put(){ nolink "$1" "evidence path exists but is not a writable regular file"; printf '%s\n' "$2" >>"$1" || ioerr "$1"; }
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
 # Replace the case outputs with new files before starting the client, so an output error is not taken for a
 # CLI exit code. With noclobber set, ">" creates a missing file and fails if any path appeared there since.
 for f in "$E/$n.out" "$E/$n.err"; do nolink "$f" "evidence path exists but is not a writable regular file"; rm -f -- "$f" || ioerr "$f"; done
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
  $1 A1-version "$C" --version
  $1 A2-license-json "$C" license --json
  $1 A3-activate-malformed "$C" activate SYNTHETIC-MALFORMED-TOKEN-0000
  $1 A4-plan "$C" plan
  $1 A5-doctor "$C" doctor
 else
  $1 B1-license "$C" license --json
  $1 B2-version "$C" --version
  $1 B3-compress "$C" compress --help
  $1 B4-activate-short "$C" activate bad
 fi
}
usable "$E/matrix.txt"; usable "$E/sentinels.txt"; cases check
for s in "$L" "$B"; do
 nolink "$s" "sentinel path exists but is not a regular file"
 [[ -f $s ]] || [[ ! -e $s ]] || die "sentinel path exists but is not a regular file: $s; move it aside, then rerun phase $phase"
done
# Check the guard in the client's own Python before any write or case. Start the interpreter the way the
# client starts: by its #! line and that line's one argument, or by the /bin/sh exec line that pip and uv
# write when the interpreter path is long or has a space. Run the check below in place of the client script.
l1=''; l2=''; { IFS= read -r l1; IFS= read -r l2; } <"$C"
case $l1 in
 '#!/bin/sh')
  # shellcheck disable=SC2016 # the literal text of the exec line, which ends with "$0" "$@"
  [[ $l2 == "'''exec' "*' "$0" "$@"' ]] || die "client is a shell script, not the Python console script that pip installs: $C (README.md, Set up step 2)"
  start=(/bin/sh -c "$l2"); how=$l2 ;;
 '#!'*)
  read -r i a <<<"${l1#'#!'}"
  [ -n "$i" ] || die "client's #! line names no interpreter: $C (README.md, Set up step 2)"
  start=("$i" ${a:+"$a"}); how=$l1 ;;
 *) die "client does not start with a #! line, so it is not the Python console script that pip installs: $C (README.md, Set up step 2)" ;;
esac
# The check calls only functions that the guard defined, never a real socket or key generation function.
probe='import os, socket, sys
m = sys.modules.get("sitecustomize"); f = getattr(m, "__file__", None) or ""
if not (os.path.isfile(f) and os.path.samefile(f, sys.argv[1])):
    sys.exit("sitecustomize did not load from %s (loaded: %s)" % (sys.argv[1], f or "none"))
fns = [(OSError, "socket." + n, getattr(socket, n)) for n in ("create_connection", "getaddrinfo")]
fns += [(OSError, "socket.socket." + n, getattr(socket.socket, n)) for n in ("connect", "connect_ex")]
try:
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
except ImportError:
    pass
else:
    fns += [(RuntimeError, "rsa.generate_private_key", rsa.generate_private_key),
            (RuntimeError, "ed25519.Ed25519PrivateKey.generate", ed25519.Ed25519PrivateKey.generate),
            (RuntimeError, "ec.generate_private_key", ec.generate_private_key)]
for err, name, fn in fns:
    ok = False
    if getattr(fn, "__module__", None) == "sitecustomize":
        try:
            fn(None, None)
        except err as e:
            ok = "QUALIFICATION-GUARD" in str(e)
        except Exception:
            pass
    if not ok:
        sys.exit("%s is not blocked by the guard" % name)
print("guard active")'
out=$(timeout 30 "${start[@]}" -c "$probe" "$G" </dev/null 2>&1); rc=$?; why=${out##*$'\n'}
case $rc in
 0) [ "$out" = "guard active" ] || die "the guard check printed unexpected output in the client's Python: ${why:-nothing} (README.md, Set up step 3)" ;;
 124) die "the guard check did not finish in 30 seconds in the client's Python, started as: $how (README.md, Set up step 2)" ;;
 125|126|127) die "the client cannot start: its interpreter did not run (exit $rc): $why; the client starts it with: $how. If the work directory moved after Set up step 2, create the client environment again (README.md, Set up step 2)" ;;
 *) die "the guard is not active in the client's Python, so no case ran: $why; the client starts it with: $how, and it must load $G as sitecustomize (README.md, Set up step 3)" ;;
esac
set -C
[ -f "$L" ] || printf '{"synthetic": "sentinel-not-a-license", "signature": "UNSIGNED"}\n' > "$L" || die "cannot write $L"
[ -f "$B" ] || printf '\x00\x01\xffSYNTHETIC-BINARY-SENTINEL\x00' > "$B" || die "cannot write $B"
sentinel before
cases run
sentinel "after-$phase"
[ "$nostart" = 0 ] || die "the client did not start in at least one phase $phase case, so this phase is not qualification evidence; see $E/matrix.txt"
