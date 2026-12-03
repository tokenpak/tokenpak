import subprocess
import sys
from pathlib import Path

import pytest

_CHECK_SHARED_STATS = """
import importlib
import os
import sys
from pathlib import Path

checkout, first_name, second_name = sys.argv[1:]
sys.path.insert(0, checkout)
os.environ["TOKENPAK_HOME"] = os.getcwd()

assert first_name not in sys.modules and second_name not in sys.modules
first = importlib.import_module(first_name)
second = importlib.import_module(second_name)
assert Path(first.__file__).resolve().is_relative_to(Path(checkout) / "tokenpak")
assert Path(second.__file__).resolve().is_relative_to(Path(checkout) / "tokenpak")
assert first is second, "the import paths must return the same module object"

for source, peer in ((first, second), (second, first)):
    previous = source.get_stats_collector()
    assert peer.get_stats_collector() is previous
    source.reset_stats_collector()
    current = source.get_stats_collector()
    assert current is not previous, "reset must replace the collector"
    assert peer.get_stats_collector() is current, "reset must be visible through the peer import"
    assert peer.STATS is current, "reset must update the peer's module-level collector"

    original = source.get_stats_collector
    def patched_get_stats_collector():
        return current

    source.get_stats_collector = patched_get_stats_collector
    try:
        assert peer.get_stats_collector is patched_get_stats_collector, (
            "monkeypatch must be visible through the peer import"
        )
    finally:
        source.get_stats_collector = original
"""


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("tokenpak.proxy.stats", "tokenpak.telemetry._proxy_stats"),
        ("tokenpak.telemetry._proxy_stats", "tokenpak.proxy.stats"),
    ],
    ids=["proxy-first", "telemetry-first"],
)
def test_proxy_stats_imports_share_state(first, second, tmp_path):
    checkout = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CHECK_SHARED_STATS, str(checkout), first, second],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
