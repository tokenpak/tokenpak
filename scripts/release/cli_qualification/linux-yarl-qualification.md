# Linux CLI qualification: yarl closure repair

Run: 2026-12-03 UTC (2026-12-02 Pacific). Base: `2d631ea89001dd3ede9196e75bd90e1119b33906`.
Ubuntu 24.04.4 LTS, Linux 7.0.0-38-generic x86_64, CPython 3.12.3.
Both virtual environments exclude system site packages. The final candidate was run with
an empty inherited environment, UTF-8 locale, isolated HOME/TOKENPAK_HOME and synthetic sentinels.

## Result and scope

The base qualification lock installs successfully but fails `pip check`: aiohttp 3.14.4
requires yarl >=1.25.1,<2.0; the harness pinned 1.24.2. Update only that entry to 1.25.1,
copying all 137 wheel hashes verbatim from the existing official-PyPI `uv.lock` record.
This is the minimum version satisfying the installed aiohttp requirement. No resolver-wide
refresh, certifi change, runtime change, deadline change or workflow change is needed.

The candidate passes dependency closure and all nine CLI outcomes. Four socket guards and
three key-generation guards pass. A3 stages the shape-valid synthetic key with
`pending_validation`; B4 rejects the short key with exit 1 and preserves the staged file.
The binary sentinel remains unchanged throughout. These unsigned fixtures do not qualify
signed-license preservation, online activation or the Pro daemon.

## Earlier failures, recorded separately

[PR #398](https://github.com/tokenpak/tokenpak/pull/398) reports 30-second timeouts for
A1, A2, A3 and A5 on another Linux host, with CPython 3.12.3, 31 hashed client dependencies
and a locally built wheel installed with `--no-deps --no-index`.
Its base was `fae1b55de4d5cc57b83e6cf289cc29ffa9c14bf1`; its candidate was
`bdba3319b3c0b2e433fabf8b6a82b0f279c85be5`. Raw logs and precise runtime state from that
host were unavailable. Those timeouts are **not reproduced here**: both the conflicting
baseline and repaired candidate complete both phases under the unchanged 30-second deadline.
The dependency conflict therefore does not explain the earlier timeouts on this host;
no root cause or timeout fix is claimed.

PR #398 also reports an unrelated `test_pak_create_missing_source_exits_nonzero` timeout
in a 72-pass/1-fail test selection, reproduced on both its base and candidate. That separate
test selection was not rerun for this qualification-lock-only patch and is not declared fixed.

## Commands and timing method

Commands below were run from the repository root unless a `cd` is shown. Setup and package
installation may access PyPI; the CLI runs use the unchanged qualification guard and contact
no service. The raw logs were local to this run. Per-case times below are differences between
the Bash `EPOCHREALTIME` trace before `timeout 30` and the immediately following exit capture.
Phase totals use `/usr/bin/time -p`.
The harness returns zero even for adverse case exits, so every case's exit and sentinel
transition was separately asserted. No timeout or exit 2 occurred.

The historical baseline phases inherited the caller's environment, subject to the
harness's exports. The historical candidate phases started with `env -i` and the
explicit variables shown below. To reproduce the setup, use the base commit above
and switch only `requirements-client.lock.txt` to the version from
[PR #471](https://github.com/tokenpak/tokenpak/pull/471) at the indicated step.

```bash
mkdir -p /tmp/tokenpak-qual-300-linux/baseline/{home/.tokenpak,evidence,guard} /tmp/tokenpak-qual-300-linux/logs
cp scripts/release/cli_qualification/guard_sitecustomize.py /tmp/tokenpak-qual-300-linux/baseline/guard/sitecustomize.py
python3 -m venv /tmp/tokenpak-qual-300-linux/baseline/venv-client
# Before changing the yarl line:
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/python -m pip install --require-hashes --only-binary=:all: --no-deps -r scripts/release/cli_qualification/requirements-client.lock.txt
/usr/bin/time -p uv build --wheel --out-dir /tmp/tokenpak-qual-300-linux/dist
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/python -m pip install --no-deps --no-index /tmp/tokenpak-qual-300-linux/dist/tokenpak-1.31.1-py3-none-any.whl
QUAL_WORK=/tmp/tokenpak-qual-300-linux/baseline PS4='+ ${EPOCHREALTIME} ' /usr/bin/time -p bash -x scripts/release/cli_qualification/run-matrix.sh A
QUAL_WORK=/tmp/tokenpak-qual-300-linux/baseline PS4='+ ${EPOCHREALTIME} ' /usr/bin/time -p bash -x scripts/release/cli_qualification/run-matrix.sh B
# After changing only the yarl line:
mkdir -p /tmp/tokenpak-qual-300-linux/candidate/{home/.tokenpak,evidence,guard}
cp scripts/release/cli_qualification/guard_sitecustomize.py /tmp/tokenpak-qual-300-linux/candidate/guard/sitecustomize.py
python3 -m venv /tmp/tokenpak-qual-300-linux/candidate/venv-client
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/python -m pip install --require-hashes --only-binary=:all: --no-deps -r scripts/release/cli_qualification/requirements-client.lock.txt
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/python -m pip install --no-deps --no-index /tmp/tokenpak-qual-300-linux/dist/tokenpak-1.31.1-py3-none-any.whl
env -i PATH=/usr/bin:/bin LANG=C.UTF-8 QUAL_WORK=/tmp/tokenpak-qual-300-linux/candidate PS4='+ ${EPOCHREALTIME} ' /usr/bin/time -p bash -x scripts/release/cli_qualification/run-matrix.sh A
env -i PATH=/usr/bin:/bin LANG=C.UTF-8 QUAL_WORK=/tmp/tokenpak-qual-300-linux/candidate PS4='+ ${EPOCHREALTIME} ' /usr/bin/time -p bash -x scripts/release/cli_qualification/run-matrix.sh B
```

To replay both variants with an empty inherited environment, use the base
commit and candidate lock from PR #471 as described above. In fresh work
directories, complete the setup for **both** variants before starting the loop.
For each variant, create `home/.tokenpak` and `evidence`, copy the guard to
`guard/sitecustomize.py`, and create `venv-client` with CPython 3.12, the
minor version used in the historical run. Use `python3.12 -m venv` in both
setup commands. Both historical locks omit `tomli`, `exceptiongroup`, and
`async-timeout`, which the harness requires for dependency closure on Python 3.10.
Install the original hashed lock into the baseline environment and the repaired
hashed lock into the candidate environment. Build the base wheel and install
that same wheel into both environments using the commands above. Skip the four
historical phase invocations during setup so the loop starts with fresh sentinel
state. Run the loop from the repository root on Linux.

```sh
for variant in baseline candidate; do
  for phase in A B; do
    env -i PATH=/usr/bin:/bin LANG=C.UTF-8 QUAL_WORK="/tmp/tokenpak-qual-300-linux/$variant" PS4='+ ${EPOCHREALTIME} ' /usr/bin/time -p bash -x scripts/release/cli_qualification/run-matrix.sh "$phase"
  done
done
```

The timings and outputs below are from the historical run.

The same source wheel is used for both: no wheel source changed in this patch.
Wheel SHA-256: `7fd3ccb46ca992dc0228e7428bb33bcbebe78ddf04349612322ae1bd416d5a7f`.
The baseline lock install took 9.33s, wheel build 3.51s, baseline wheel install 2.73s;
the candidate lock install took 7.34s. All these commands exited 0.
Candidate wheel install output:

```text
Processing /tmp/tokenpak-qual-300-linux/dist/tokenpak-1.31.1-py3-none-any.whl
Installing collected packages: tokenpak
Successfully installed tokenpak-1.31.1
real 2.72
user 2.49
sys 0.21
```
## Baseline dependency check

```sh
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/python -m pip check
```

```text
aiohttp 3.14.4 has requirement yarl<2.0,>=1.25.1, but you have yarl 1.24.2.
real 0.64
user 0.59
sys 0.04
exit=1
```
## Candidate dependency check

```sh
/usr/bin/time -p /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/python -m pip check
```

```text
No broken requirements found.
real 0.58
user 0.53
sys 0.04
exit=0
```
## Per-case outcomes

| Case | Baseline exit | Baseline seconds | Candidate exit | Candidate seconds |
|---|---:|---:|---:|---:|
| A1-version | 0 | 0.385255 | 0 | 0.349675 |
| A2-license-json | 0 | 0.402071 | 0 | 0.394862 |
| A3-activate-malformed | 0 | 0.406985 | 0 | 0.400573 |
| A4-plan | 0 | 0.406122 | 0 | 0.399484 |
| A5-doctor | 0 | 0.544754 | 0 | 0.546607 |
| B1-license | 0 | 0.404992 | 0 | 0.394586 |
| B2-version | 0 | 0.351522 | 0 | 0.352681 |
| B3-compress | 0 | 0.416042 | 0 | 0.397486 |
| B4-activate-short | 1 | 0.396364 | 1 | 0.419271 |

Baseline phase totals: A 2.17s; B 1.59s. Candidate phase totals: A 2.11s; B 1.58s.
## Preservation and guard checks

```text
PASS: only yarl changed; all 137 hashes match uv.lock; certifi, uv.lock, harness and guards unchanged
unchanged non-yarl lock bytes sha256: 10735d222455e750bcd2df3e69ac6fce8038ca2ecde9fcdb9bb07781a2aa7e67
certifi lock entry: certifi==2026.10.19 --hash=sha256:42d35340cc5b9ba78e818ddbff0c5b1c2b779de448a340fd1b989f5fa8670e1b
PASS: baseline: nine expected exits, no timeout or usage error; sentinel and activation assertions passed
PASS: candidate: nine expected exits, no timeout or usage error; sentinel and activation assertions passed
```
The guard probe asserted function identity before invoking each patched function, so a missing guard would fail before any socket or key generation call. It also loaded the installed certifi bundle into an SSL context and checked the affected and unaffected root subjects.

```sh
cd /tmp/tokenpak-qual-300-linux/candidate
env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME=/tmp/tokenpak-qual-300-linux/candidate/home TOKENPAK_HOME=/tmp/tokenpak-qual-300-linux/candidate/home/.tokenpak PYTHONPATH=/tmp/tokenpak-qual-300-linux/candidate/guard PYTHONDONTWRITEBYTECODE=1 /usr/bin/time -p /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/python /tmp/tokenpak-qual-300-linux/verify-guards.py
```

```text
socket.connect: QUALIFICATION-GUARD: outbound socket blocked
socket.connect_ex: QUALIFICATION-GUARD: outbound socket blocked
socket.getaddrinfo: QUALIFICATION-GUARD: outbound socket blocked
socket.create_connection: QUALIFICATION-GUARD: outbound socket blocked
rsa.generate_private_key: QUALIFICATION-GUARD: key generation blocked
ed25519.generate: QUALIFICATION-GUARD: key generation blocked
ec.generate_private_key: QUALIFICATION-GUARD: key generation blocked
certifi 2026.10.19: SSL context loads; G3 absent; G1 retained
certifi bundle sha256: 50f79f98dac192b20dbf73f35c56f0b0c557ab267ff5199d1117cc1180b70785
All seven guards passed
real 0.12
user 0.10
sys 0.01
```
<details>
<summary>Exact guard probe source</summary>

```python
import hashlib
import json
import socket
import ssl
from pathlib import Path

import certifi
import sitecustomize
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

assert Path(sitecustomize.__file__).resolve() == Path.cwd() / "guard/sitecustomize.py"
operations = [
    ("socket.connect", socket.socket.connect, sitecustomize._deny),
    ("socket.connect_ex", socket.socket.connect_ex, sitecustomize._deny),
    ("socket.getaddrinfo", socket.getaddrinfo, sitecustomize._deny),
    ("socket.create_connection", socket.create_connection, sitecustomize._deny),
    ("rsa.generate_private_key", rsa.generate_private_key, sitecustomize._k),
    ("ed25519.generate", ed25519.Ed25519PrivateKey.generate, sitecustomize._k),
    ("ec.generate_private_key", ec.generate_private_key, sitecustomize._k),
]
for name, operation, expected in operations:
    # Fail before calling an unguarded function; no actual key generation or sockets.
    assert operation is expected, name
    try:
        operation()
    except (OSError, RuntimeError) as exc:
        assert "QUALIFICATION-GUARD:" in str(exc)
        print(f"{name}: {exc}")
    else:
        raise AssertionError(name)

context = ssl.create_default_context(cafile=certifi.where())
common_names = {
    value
    for certificate in context.get_ca_certs()
    for rdn in certificate["subject"]
    for key, value in rdn
    if key == "commonName"
}
assert "emSign ECC Root CA - G3" not in common_names
assert "emSign Root CA - G1" in common_names
print(f"certifi {certifi.__version__}: SSL context loads; G3 absent; G1 retained")
print("certifi bundle sha256:", hashlib.sha256(Path(certifi.where()).read_bytes()).hexdigest())
print("All seven guards passed")
```
</details>

### Baseline sentinel hashes

Columns: stage, license JSON SHA-256, binary sentinel SHA-256.

```text
before 90f13488cb06ad9a6e0aec38cd08fca656b5a03b8c8eb0a93209ef0693bfe59d 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
after-A 3f89cfe23a4f2013e5236430659e6a2e7e666ae1ae3798bf90525717eaa853be 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
before 3f89cfe23a4f2013e5236430659e6a2e7e666ae1ae3798bf90525717eaa853be 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
after-B 3f89cfe23a4f2013e5236430659e6a2e7e666ae1ae3798bf90525717eaa853be 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
```

### Candidate sentinel hashes

Columns: stage, license JSON SHA-256, binary sentinel SHA-256.

```text
before 90f13488cb06ad9a6e0aec38cd08fca656b5a03b8c8eb0a93209ef0693bfe59d 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
after-A a54aefb07bba1c530d92d0ab57b5245d64044977473e2864f1c93aa8e56941b9 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
before a54aefb07bba1c530d92d0ab57b5245d64044977473e2864f1c93aa8e56941b9 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
after-B a54aefb07bba1c530d92d0ab57b5245d64044977473e2864f1c93aa8e56941b9 37db4ac415836ad391c3160795dc5900839c7211f7b079d23414cd9209869a79
```

## Exact CLI commands and output

Each command ran with the environment exported by the unchanged `run-matrix.sh`. Empty stdout/stderr is explicitly marked.

Output excerpts below normalize disposable home paths to `<baseline-home>` and
`<candidate-home>`, meaning `/tmp/tokenpak-qual-300-linux/baseline/home` and
`/tmp/tokenpak-qual-300-linux/candidate/home`, respectively. These placeholders are
editorial substitutions, not literal CLI output. Reproduction commands, measured results,
hashes and qualification limits are unchanged.

<details>
<summary>baseline: A1-version, exit 0, 0.385255s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak --version
```

stdout:

```text
tokenpak 1.31.1

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: A2-license-json, exit 0, 0.402071s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak license --json
```

stdout:

```text
{
  "tier": "free",
  "tier_label": "TokenPak",
  "status": "active",
  "email": "",
  "activated_at": null,
  "expires_at": null,
  "seats": 1,
  "has_key": false,
  "license_path": "<baseline-home>/.tokenpak/license.json",
  "gated_feature_count": 52,
  "enabled_gated_count": 0
}

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: A3-activate-malformed, exit 0, 0.406985s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak activate SYNTHETIC-MALFORMED-TOKEN-0000
```

stdout:

```text
👋 Welcome to TokenPak! It looks like this is your first time.
   First measured receipt: https://github.com/tokenpak/tokenpak/blob/main/docs/first-receipt.md
   Offline fixture (no provider request): `tokenpak demo`
   Run `tokenpak help` to see all available commands.


  ✅ License key stored. Pro daemon not running — Pro features remain locked until the daemon is reachable and verification succeeds.
  stored at: <baseline-home>/.tokenpak/license.json
  activated: 2026-12-03T02:25:34Z


```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: A4-plan, exit 0, 0.406122s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak plan
```

stdout:

```text

  TOKENPAK editions
  ────────────────────────────────────────
  You are on:  TokenPak  (status: pending_validation)

  Editions:
    TokenPak        (0 gated features)
                    Proxy, vault, compression, dashboard and savings tracking. Everything shipped today.
    TokenPak Pro    (52 gated features)
                    Adds advanced compression, smart routing, session telemetry, trace + replay, CSV/JSON export, budget enforcement, OAuth, real-time stats API, shared vault, handoff system, workflow budgets, A/B testing, shadow mode, regression detection, FinOps + audit pages, DLP/PII scanning, connection pooling.

  TokenPak Pro is not publicly available yet.

  Use:
    tokenpak features            see every feature + entitlement state
    tokenpak activate <key>      install a license key you were issued


```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: A5-doctor, exit 0, 0.544754s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak doctor
```

stdout:

```text

TOKENPAK  |  Doctor
──────────────────────────────

┌───────────────────────────────────────────────────────────────┐
│ TokenPak lifecycle                                            │
├───────────────────────────────────────────────────────────────┤
│ ✅ Installed  v1.31.1                                         │
│ ⚠️  Setup      no config  →  Run: tokenpak setup             │
│ ⚠️  Routed     not routed  →  Run: tokenpak integrate        │
│ ⚠️  Proxy      Unknown  →  Run: tokenpak status              │
│ ⚠️  Update     not checked  →  Run: tokenpak update --check  │
└───────────────────────────────────────────────────────────────┘

⚠️   ~/.tpk/ boundary    legacy: <baseline-home>/.tokenpak
✅  Custom providers    0/0 registered
⚠️   Proxy not reachable port 8766 — check failed
   ·  Routing             Claude Code → TokenPak proxy (not routed) — run: tokenpak integrate claude-code
   ·  Monitor DB          not found — <baseline-home>/.tokenpak/monitor.db (starts populating on first request)
✅  Shadow reader       enabled by resolved proxy configuration
✅  Trace mode          enabled (profile default: balanced)
⚠️   Vault index         not found (run: tokenpak index <path>)
✅  Vault paths        no registered paths (index one with: tokenpak index <path>)
   ·  Recent error rate   monitor.db not found
   ·  Token savings       monitor.db not found
✅  Env var conflicts   none detected
✅  Python version      3.12.3 — OK
⚠️   Config file         <baseline-home>/.tokenpak/config.yaml — not found
✅  Disk usage          0.0 MB — OK
⚠️   Dependencies        missing optional: fastapi (install for full features)
✅  Debug log           (not present)
✅  API keys            none set — optional; authenticated clients may use OAuth/session auth
✅  Failover config     not configured (optional)
✅  Spend Guard         enabled — block=$0/500K, hard=$0/1M, session=$0/60min (audit-db not yet created)
   ·  Required dirs       missing: cache
✅  Companion hooks     not installed (no hook commands found)
✅  Claude Code persistent tier:  standard
✅  Codex persistent tier:        standard
✅  Claude Code launcher default: inherit
✅  Codex launcher default:       inherit
✅  Legacy full-bypass alias:     disabled

──────────────────────────────
0 errors, 5 warnings.

TokenPak is not set up yet — 5 checks above (marked ·) are waiting on that, not faults.
Run: tokenpak setup

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: B1-license, exit 0, 0.404992s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak license --json
```

stdout:

```text
{
  "tier": "free",
  "tier_label": "TokenPak",
  "status": "pending_validation",
  "email": "",
  "activated_at": "2026-12-03T02:25:34Z",
  "expires_at": null,
  "seats": 1,
  "has_key": true,
  "license_path": "<baseline-home>/.tokenpak/license.json",
  "gated_feature_count": 52,
  "enabled_gated_count": 0
}

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: B2-version, exit 0, 0.351522s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak --version
```

stdout:

```text
tokenpak 1.31.1

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: B3-compress, exit 0, 0.416042s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak compress --help
```

stdout:

```text
usage: tokenpak compress [-h] [--file FILE] [--verbose] [--json]

Compress a piece of text, JSON, or code using TokenPak's compression. Shows
token savings and compressed output. The default HTTP proxy does not invoke
this body-compaction path. Use this command explicitly to compress arbitrary
content. Example: tokenpak compress < myfile.json echo '{"data": "...large
JSON..."}' | tokenpak compress --verbose

options:
  -h, --help            show this help message and exit
  --file FILE, -f FILE  Input file path (reads from stdin if omitted)
  --verbose, -v         Show compression blocks
  --json                Output as machine-readable JSON

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>baseline: B4-activate-short, exit 1, 0.396364s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/baseline/venv-client/bin/tokenpak activate bad
```

stdout:

```text
(empty)
```

stderr:

```text
✖ activate failed: License key is implausibly short (need ≥ 16 characters). Paste the full key from your purchase confirmation.
  detail: key_too_short

```
</details>

<details>
<summary>candidate: A1-version, exit 0, 0.349675s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak --version
```

stdout:

```text
tokenpak 1.31.1

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: A2-license-json, exit 0, 0.394862s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak license --json
```

stdout:

```text
{
  "tier": "free",
  "tier_label": "TokenPak",
  "status": "active",
  "email": "",
  "activated_at": null,
  "expires_at": null,
  "seats": 1,
  "has_key": false,
  "license_path": "<candidate-home>/.tokenpak/license.json",
  "gated_feature_count": 52,
  "enabled_gated_count": 0
}

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: A3-activate-malformed, exit 0, 0.400573s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak activate SYNTHETIC-MALFORMED-TOKEN-0000
```

stdout:

```text
👋 Welcome to TokenPak! It looks like this is your first time.
   First measured receipt: https://github.com/tokenpak/tokenpak/blob/main/docs/first-receipt.md
   Offline fixture (no provider request): `tokenpak demo`
   Run `tokenpak help` to see all available commands.


  ✅ License key stored. Pro daemon not running — Pro features remain locked until the daemon is reachable and verification succeeds.
  stored at: <candidate-home>/.tokenpak/license.json
  activated: 2026-12-03T02:27:14Z


```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: A4-plan, exit 0, 0.399484s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak plan
```

stdout:

```text

  TOKENPAK editions
  ────────────────────────────────────────
  You are on:  TokenPak  (status: pending_validation)

  Editions:
    TokenPak        (0 gated features)
                    Proxy, vault, compression, dashboard and savings tracking. Everything shipped today.
    TokenPak Pro    (52 gated features)
                    Adds advanced compression, smart routing, session telemetry, trace + replay, CSV/JSON export, budget enforcement, OAuth, real-time stats API, shared vault, handoff system, workflow budgets, A/B testing, shadow mode, regression detection, FinOps + audit pages, DLP/PII scanning, connection pooling.

  TokenPak Pro is not publicly available yet.

  Use:
    tokenpak features            see every feature + entitlement state
    tokenpak activate <key>      install a license key you were issued


```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: A5-doctor, exit 0, 0.546607s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak doctor
```

stdout:

```text

TOKENPAK  |  Doctor
──────────────────────────────

┌───────────────────────────────────────────────────────────────┐
│ TokenPak lifecycle                                            │
├───────────────────────────────────────────────────────────────┤
│ ✅ Installed  v1.31.1                                         │
│ ⚠️  Setup      no config  →  Run: tokenpak setup             │
│ ⚠️  Routed     not routed  →  Run: tokenpak integrate        │
│ ⚠️  Proxy      Unknown  →  Run: tokenpak status              │
│ ⚠️  Update     not checked  →  Run: tokenpak update --check  │
└───────────────────────────────────────────────────────────────┘

⚠️   ~/.tpk/ boundary    legacy: <candidate-home>/.tokenpak
✅  Custom providers    0/0 registered
⚠️   Proxy not reachable port 8766 — check failed
   ·  Routing             Claude Code → TokenPak proxy (not routed) — run: tokenpak integrate claude-code
   ·  Monitor DB          not found — <candidate-home>/.tokenpak/monitor.db (starts populating on first request)
✅  Shadow reader       enabled by resolved proxy configuration
✅  Trace mode          enabled (profile default: balanced)
⚠️   Vault index         not found (run: tokenpak index <path>)
✅  Vault paths        no registered paths (index one with: tokenpak index <path>)
   ·  Recent error rate   monitor.db not found
   ·  Token savings       monitor.db not found
✅  Env var conflicts   none detected
✅  Python version      3.12.3 — OK
⚠️   Config file         <candidate-home>/.tokenpak/config.yaml — not found
✅  Disk usage          0.0 MB — OK
⚠️   Dependencies        missing optional: fastapi (install for full features)
✅  Debug log           (not present)
✅  API keys            none set — optional; authenticated clients may use OAuth/session auth
✅  Failover config     not configured (optional)
✅  Spend Guard         enabled — block=$0/500K, hard=$0/1M, session=$0/60min (audit-db not yet created)
   ·  Required dirs       missing: cache
✅  Companion hooks     not installed (no hook commands found)
✅  Claude Code persistent tier:  standard
✅  Codex persistent tier:        standard
✅  Claude Code launcher default: inherit
✅  Codex launcher default:       inherit
✅  Legacy full-bypass alias:     disabled

──────────────────────────────
0 errors, 5 warnings.

TokenPak is not set up yet — 5 checks above (marked ·) are waiting on that, not faults.
Run: tokenpak setup

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: B1-license, exit 0, 0.394586s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak license --json
```

stdout:

```text
{
  "tier": "free",
  "tier_label": "TokenPak",
  "status": "pending_validation",
  "email": "",
  "activated_at": "2026-12-03T02:27:14Z",
  "expires_at": null,
  "seats": 1,
  "has_key": true,
  "license_path": "<candidate-home>/.tokenpak/license.json",
  "gated_feature_count": 52,
  "enabled_gated_count": 0
}

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: B2-version, exit 0, 0.352681s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak --version
```

stdout:

```text
tokenpak 1.31.1

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: B3-compress, exit 0, 0.397486s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak compress --help
```

stdout:

```text
usage: tokenpak compress [-h] [--file FILE] [--verbose] [--json]

Compress a piece of text, JSON, or code using TokenPak's compression. Shows
token savings and compressed output. The default HTTP proxy does not invoke
this body-compaction path. Use this command explicitly to compress arbitrary
content. Example: tokenpak compress < myfile.json echo '{"data": "...large
JSON..."}' | tokenpak compress --verbose

options:
  -h, --help            show this help message and exit
  --file FILE, -f FILE  Input file path (reads from stdin if omitted)
  --verbose, -v         Show compression blocks
  --json                Output as machine-readable JSON

```

stderr:

```text
(empty)
```
</details>

<details>
<summary>candidate: B4-activate-short, exit 1, 0.419271s</summary>

```sh
timeout 30 /tmp/tokenpak-qual-300-linux/candidate/venv-client/bin/tokenpak activate bad
```

stdout:

```text
(empty)
```

stderr:

```text
✖ activate failed: License key is implausibly short (need ≥ 16 characters). Paste the full key from your purchase confirmation.
  detail: key_too_short

```
</details>
