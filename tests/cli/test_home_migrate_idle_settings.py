# SPDX-License-Identifier: Apache-2.0
"""The real idle check looks up the proxy port in settings files it can trust only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate

#: Runs the migration with the real idle check; only the network is replaced.
#: Where there are FIFOs the special file is a real one. Elsewhere a file only claims
#: to be one, and the process ends with 99 when anything opens it.
CHILD = r"""
import argparse, json, os, stat, sys
from pathlib import Path

root = Path(sys.argv[1])
special = root / sys.argv[2] if sys.argv[2] else None
from tokenpak.cli.commands import home_migrate, update_apply
from tokenpak.core.runtime import lifecycle

asked = []
def probe(port, timeout=2.0):
    asked.append(port)
    return False, {}
lifecycle.probe_health = probe

if special is not None:
    if hasattr(os, "mkfifo"):
        os.mkfifo(special)
    else:
        special.write_bytes(b"port: 7777\n")
        real, name = Path.stat, os.path.normcase(str(special))

        def fifo(path, *args, **kwargs):
            result = real(path, *args, **kwargs)
            if path != special:
                return result
            return os.stat_result((stat.S_IFIFO | 0o600, *result[1:]))

        def opened(event, args):
            if event == "open" and isinstance(args[0], (str, os.PathLike)):
                if os.path.normcase(os.fspath(args[0])) == name:
                    os._exit(99)

        Path.stat = fifo
        sys.addaudithook(opened)

apply = sys.argv[3] == "apply"
code = home_migrate.run(argparse.Namespace(apply=apply, as_json=True))
print(json.dumps(asked), file=sys.stderr)
sys.exit(code)
"""


def _migrate(root: Path, special: str, mode: str) -> tuple[int, dict, list[int]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(HOME=str(root), USERPROFILE=str(root))
    env["TOKENPAK_COMPANION_JOURNAL_DIR"] = str(root / "journal")
    proc = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", CHILD, str(root), special, mode],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 99, "the special file was opened"
    assert proc.stdout, proc.stderr[-800:]
    return proc.returncode, json.loads(proc.stdout), json.loads(proc.stderr.splitlines()[-1])


@pytest.fixture
def homes(tmp_path):
    legacy, canonical = tmp_path / ".tokenpak", tmp_path / ".tpk"
    legacy.mkdir()
    canonical.mkdir()
    (legacy / "alert_state.json").write_text("{}")
    return legacy, canonical


@pytest.mark.parametrize("mode", ["plan", "apply"])
@pytest.mark.parametrize(
    "special", [".tpk/config.yaml", ".tpk/config.yml", ".tpk/config.json", ".tokenpak/config.yaml"]
)
def test_special_settings_file_does_not_stop_the_idle_check(homes, tmp_path, special, mode):
    legacy, canonical = homes
    other = canonical if special.startswith(".tokenpak") else legacy
    (other / "config.yaml").write_text("proxy:\n  port: 9001\n")
    code, report, asked = _migrate(tmp_path, special, mode)
    assert report["busy"] == [] and "idle_check_error" not in report
    # The port that the readable file names, and the default.
    assert set(asked) == {9001, 8766}
    names = [item["path"] for item in report["unresolved"]]
    assert names == (["config.yaml"] if special.endswith("config.yaml") else [])
    assert code == (1 if names and mode == "apply" else 0)
    if names:
        assert "is a FIFO, socket or device" in report["unresolved"][0]["detail"]
    # Everything else still migrates.
    assert (canonical / "alert_state.json").exists() == (mode == "apply")


def test_special_daemon_file_is_not_opened(homes, tmp_path):
    legacy, canonical = homes
    (canonical / "pro").mkdir()
    code, report, asked = _migrate(tmp_path, ".tpk/pro/daemon.sock-info", "plan")
    assert code == 0 and asked == []
    assert "is a FIFO, socket or device" in report["idle_check_error"]


@pytest.mark.parametrize("mode", ["plan", "apply"])
def test_settings_past_the_limits_still_give_their_port(homes, tmp_path, mode):
    legacy, canonical = homes
    levels = "".join(f"m{n}: &m{n} {{<<: [*m{n - 1}, *m{n - 1}]}}\n" for n in range(1, 60))
    deep = "deep: " + "{a: " * 100 + "1" + "}" * 100 + "\n"
    (canonical / "config.yaml").write_text(f"m0: &m0 {{a: 1}}\n{levels}{deep}port: 9002\n")
    _, report, asked = _migrate(tmp_path, "", mode)
    assert report["busy"] == [] and "idle_check_error" not in report
    assert set(asked) == {9002, 8766}


def test_ordinary_settings_use_the_normal_lookup(homes, tmp_path):
    legacy, canonical = homes
    (canonical / "config.yaml").write_text("base: &b {port: 9003}\nproxy: {<<: *b}\n")
    (legacy / "config.yaml").write_text("port: 9004\n")
    _, _, asked = _migrate(tmp_path, "", "plan")
    assert asked == [9003, 8766]


@pytest.mark.parametrize(
    ("text", "ports"),
    [
        ("port: 9001\nproxy: {port: '9002', host: x}\n", [9001, 9002]),
        ("a: [{port: 1}]\nb: {proxy: {port: 2}}\n? {port: 3}\n: 4\nport: 9\n", [9]),
        ("port: no\nproxy: {port: 70000}\n", []),
        ('{"proxy": {"port": 9005}}', [9005]),
        ("port: 9006\nbad: [\n", [9006]),
        ("- port: 9007\n", []),
        ("port: &p 9008\nproxy: {port: *p}\n", [9008]),
        ("", []),
    ],
)
def test_written_ports(text, ports):
    assert home_migrate._written_ports(text) == ports
