"""Exercise runner environment cleanup in a fresh pytest process."""

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

_PROBE = "TOKENPAK_TEST_RUNNER_ENV_ISOLATION"
_KEPT = {_PROBE: "1", "TOKENPAK_SNAPSHOT_GEN": "1", "TOKENPAK_RENDER_PROBE": "1"}
_LIVE_PATHS = {
    "TOKENPAK_HOME": "home",
    "TOKENPAK_ENTRIES_DIR": "entries",
    "TOKENPAK_VAULT_INDEX_PATH": "vault-index.db",
    "TOKENPAK_COMPANION_JOURNAL_DIR": "journal",
    "TOKENPAK_COMPANION_HOOKS": "hooks",
    "TOKENPAK_CONFIG": "config.yaml",
}
_REMOVED = (*_LIVE_PATHS, "TOKENPAK_PORT", "TOKENPAK_SNAPSHOT_GEN_EXTRA")
_COLLECTION_ENV = {name: os.environ[name] for name in (*_REMOVED, *_KEPT) if name in os.environ}


def test_runner_env_isolated(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    report = tmp_path / "results.xml"
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("TOKENPAK_", "PYTEST_"))
    }
    env.update({name: str(live / path) for name, path in _LIVE_PATHS.items()})
    env.update(_KEPT, TOKENPAK_PORT="18766", TOKENPAK_SNAPSHOT_GEN_EXTRA="1")
    test_file = Path(__file__).resolve()
    root = test_file.parents[2]
    probe_node = f"{test_file.relative_to(root).as_posix()}::test_ingest_with_isolated_env"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-q",
            f"--junitxml={report}",
            probe_node,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cases = ElementTree.parse(report).findall(".//testcase")
    assert len(cases) == 1
    assert cases[0].get("name") == "test_ingest_with_isolated_env"
    assert not list(cases[0]), result.stdout + result.stderr
    assert [path for path in live.rglob("*") if path.is_file()] == []


@pytest.mark.skipif(_COLLECTION_ENV.get(_PROBE) != "1", reason="run by the subprocess test")
def test_ingest_with_isolated_env():
    assert not set(_REMOVED).intersection(_COLLECTION_ENV)
    assert not set(_REMOVED).intersection(os.environ)
    assert {name: _COLLECTION_ENV.get(name) for name in _KEPT} == _KEPT
    assert {name: os.environ.get(name) for name in _KEPT} == _KEPT

    from tokenpak.vault.ingest.api import VAULT_ENTRIES_DIR, Entry, ingest_single

    timestamp = "2025-01-01T00:00:00Z"
    response = ingest_single(
        Entry(model="test-model", tokens=100, cost=0, timestamp=timestamp, agent="pytest")
    )
    assert response.status == "ok"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tokenpak.vault.ingest.api import Entry, ingest_single\n"
            "response = ingest_single(Entry(model='test-model', tokens=100, cost=0, "
            "timestamp='2025-01-01T00:00:00Z', agent='child'))\n"
            "assert response.status == 'ok'\n",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert VAULT_ENTRIES_DIR.is_relative_to(Path.home())
    records = (VAULT_ENTRIES_DIR / "2025-01-01.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(record)["agent"] for record in records] == ["pytest", "child"]
