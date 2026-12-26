# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 26 blocker regressions (R26-B1 and R26-B2)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(install, "PROXY_URL", PROXY_1)
    monkeypatch.setattr(install, "auto_detect_mode", lambda: "cli")
    monkeypatch.setattr(setup, "PROXY_URL", PROXY_1)
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", PROXY_1)
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    return home


def _stub_all_destructive_callbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], list[str], list[str], list[str], Path]:
    codex_calls: list[str] = []
    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []
    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.json"
    cfg.write_text('{"keep": true}', encoding="utf-8")

    monkeypatch.setattr(
        uninstall,
        "_teardown_codex",
        lambda: (codex_calls.append("codex"), ("done", "removed codex"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_stop_proxy",
        lambda: (stop_calls.append("stop"), ("done", "stopped"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_check_no_proxy",
        lambda: (check_calls.append("check"), ("done", "verified"))[1],
    )
    monkeypatch.setattr(
        uninstall,
        "_remove_package",
        lambda receipt, pkg: pkg_calls.append(getattr(pkg, "text", "pkg")),
    )
    return codex_calls, stop_calls, check_calls, pkg_calls, cfg


def _channel_keys(channel: str) -> tuple[str, str, str, str, str, str, str, str]:
    if channel == "anthropic":
        return (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
            PROXY_2,
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
            PROXY_1,
        )
    return (
        "OPENAI_BASE_URL",
        install._INSTALLED_OPENAI_BASE_URL_KEY,
        install._INSTALLED_OPENAI_ROUTE_KEY,
        PROXY_1,
        "ANTHROPIC_BASE_URL",
        install._INSTALLED_BASE_URL_KEY,
        install._INSTALLED_MODE_KEY,
        PROXY_2,
    )


# ---------------------------------------------------------------------------
# 1. Codex R26-B1: Colliding candidates MUST NOT activate stamps or expand
#    references that indirectly establish a boundary suppressing their errors.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("collision_order", ["normal", "swapped"])
def test_r26_b1_colliding_backup_cannot_indirectly_establish_boundary_to_suppress_own_error(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    collision_order: str,
) -> None:
    """Exact Codex R26-B1 repro in BOTH channel directions and BOTH `.1000`/`.01000` content orderings."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    ordinary_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    route_zero_bytes = json.dumps(
        {
            "env": {
                live_url: live_proxy,
                live_inst: live_proxy,
                live_route: "route:0",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")

    if collision_order == "normal":
        settings.with_name("settings.json.bak.01000").write_bytes(ordinary_bytes)
        settings.with_name("settings.json.bak.1000").write_bytes(route_zero_bytes)
    else:
        settings.with_name("settings.json.bak.01000").write_bytes(route_zero_bytes)
        settings.with_name("settings.json.bak.1000").write_bytes(ordinary_bytes)

    # 1500: malformed provenance.
    settings.with_name("settings.json.bak.1500").write_text(
        json.dumps({"env": {live_route: "route:notadigit"}}),
        encoding="utf-8",
    )

    # 2000: `{}` boundary ONLY reachable if colliding 1000 activates stamp `1000` -> 3000!
    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 3000: references `1000` on live channel and `2000` (`{}`) on other channel.
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:1000",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:2000:{h2000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Live: `route:0` on live channel.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Both `_routing_status` and `run_uninstall(hard=True)` MUST fail closed.
    status_label, _detail = uninstall._routing_status()
    assert status_label != "active \u2192 un-route"

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r26_b1_independently_reachable_empty_boundary_still_excludes_obsolete_collision(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
) -> None:
    """Positive control: when `3000` reaches `2000` (`{}`) via live's `route:0` independently of colliding `1000`, recovery succeeds."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    ordinary_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.with_name("settings.json.bak.01000").write_bytes(ordinary_bytes)
    settings.with_name("settings.json.bak.1000").write_bytes(ordinary_bytes)

    settings.with_name("settings.json.bak.1500").write_text(
        json.dumps({"env": {live_route: "route:notadigit"}}),
        encoding="utf-8",
    )

    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 3000 shares live's `route:0` directly -> reaches `2000` (`{}`) independently of colliding `1000`!
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:2000:{h2000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert live_url not in json.loads(settings.read_bytes()).get("env", {})


# ---------------------------------------------------------------------------
# 2. Codex R26-B2: Deferred zero-origin intervals MUST run in O(N log N)
#    (heap + coalescing), NEVER O(N^2) linear list scans.
# ---------------------------------------------------------------------------


def _measure_closure_selection_work(settings: Path) -> tuple[int, int]:
    """Measure Python calls inside `uninstall.py` and `bisect_right` interval scans during `_unroute_changes`."""
    data = json.loads(settings.read_bytes())
    uninstall_file = str(Path(uninstall.__file__).resolve())
    uninstall_calls = 0
    bisect_calls = 0
    orig_bisect_right = uninstall.bisect.bisect_right

    def _counting_bisect_right(*args, **kwargs):
        nonlocal bisect_calls
        bisect_calls += 1
        return orig_bisect_right(*args, **kwargs)

    def _profiler(frame, event: str, _arg) -> None:
        nonlocal uninstall_calls
        if event == "call" and frame.f_code.co_filename == uninstall_file:
            uninstall_calls += 1

    prev = sys.getprofile()
    uninstall.bisect.bisect_right = _counting_bisect_right
    sys.setprofile(_profiler)
    try:
        changes, _note = uninstall._unroute_changes(data["env"], settings, settings_data=data)
    finally:
        sys.setprofile(prev)
        uninstall.bisect.bisect_right = orig_bisect_right
    assert "ANTHROPIC_BASE_URL" in changes
    return uninstall_calls, bisect_calls


def test_r26_b2_repeated_route_zero_backups_avoid_quadratic_interval_selection(
    isolated: Path,
) -> None:
    """Exact Codex R26-B2 repro: 512 vs 1,024 repeated valid `route:0` backups scale linearly (no N(N+1)/2 scan)."""

    def _run_for(n_backups: int) -> tuple[int, int]:
        sub = isolated / f"run_zero_{n_backups}" / ".claude"
        sub.mkdir(parents=True)
        settings = sub / "settings.json"
        doc_bytes = json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: "route:0",
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        for i in range(1, n_backups + 1):
            settings.with_name(f"settings.json.bak.{1000 + i}").write_bytes(doc_bytes)
        settings.write_bytes(doc_bytes)
        return _measure_closure_selection_work(settings)

    calls_512, bisects_512 = _run_for(512)
    calls_1024, bisects_1024 = _run_for(1024)
    # Quadratic selection alone added 524,800+ extra calls inside uninstall.py at N=1,024 (ratio ~3.9x)
    # plus 1,025 redundant bisect_right interval scans. Heap + coalescing keeps work strictly O(N).
    assert bisects_512 <= 4 and bisects_1024 <= 4, (
        f"Redundant zero-origin intervals were not coalesced: bisects(512)={bisects_512}, bisects(1024)={bisects_1024}"
    )
    assert calls_1024 < 60_000, f"Excessive uninstall.py calls at N=1024: {calls_1024}"
    ratio = calls_1024 / max(calls_512, 1)
    assert ratio < 2.3, (
        f"Super-linear scaling detected: calls(512)={calls_512}, "
        f"calls(1024)={calls_1024}, ratio={ratio:.2f}x"
    )


def test_r26_b2_chained_cross_channel_route_zero_intervals_scale_linearly(
    isolated: Path,
) -> None:
    """Distinct `pending_zero_intervals` from N chained backups each carrying cross-channel `route:0` stay O(N log N)."""

    def _run_for(n_backups: int) -> tuple[int, int]:
        sub = isolated / f"run_chain_{n_backups}" / ".claude"
        sub.mkdir(parents=True)
        settings = sub / "settings.json"
        base_bytes = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
        settings.with_name("settings.json.bak.1000").write_bytes(base_bytes)
        prev_ts = 1000
        prev_hash = hashlib.sha256(base_bytes).hexdigest()
        for i in range(1, n_backups + 1):
            ts = 1000 + i
            raw = json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": PROXY_2,
                        install._INSTALLED_BASE_URL_KEY: PROXY_2,
                        install._INSTALLED_MODE_KEY: f"route:{prev_ts}:{prev_hash}",
                        "OPENAI_BASE_URL": PROXY_1,
                        install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                        install._INSTALLED_OPENAI_ROUTE_KEY: "route:0",
                        "KEEP": "yes",
                    }
                }
            ).encode("utf-8")
            settings.with_name(f"settings.json.bak.{ts}").write_bytes(raw)
            prev_ts = ts
            prev_hash = hashlib.sha256(raw).hexdigest()
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": PROXY_2,
                        install._INSTALLED_BASE_URL_KEY: PROXY_2,
                        install._INSTALLED_MODE_KEY: f"route:{prev_ts}:{prev_hash}",
                        "KEEP": "yes",
                    }
                }
            ),
            encoding="utf-8",
        )
        return _measure_closure_selection_work(settings)

    calls_512, bisects_512 = _run_for(512)
    calls_1024, bisects_1024 = _run_for(1024)
    # Without heap + coalescing, N=1,024 chained cross-channel `route:0` backups exceeded
    # 2,100,000 calls inside uninstall.py (ratio ~3.9x); with heap + coalescing it stays ~77k (~2.0x)
    # and exactly `2*N + 1` interval scans (1,024 pinned + 1,024 child + 1 coalesced zero-origin).
    assert calls_1024 < 120_000, f"Excessive uninstall.py calls at N=1024: {calls_1024}"
    assert bisects_1024 <= 2_100, f"Excessive interval scans at N=1024: {bisects_1024}"
    ratio = calls_1024 / max(calls_512, 1)
    assert ratio < 2.3, (
        f"Super-linear scaling detected: calls(512)={calls_512}, "
        f"calls(1024)={calls_1024}, ratio={ratio:.2f}x (bisects={bisects_512}->{bisects_1024})"
    )
