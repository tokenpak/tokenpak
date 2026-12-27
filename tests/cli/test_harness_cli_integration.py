# SPDX-License-Identifier: Apache-2.0
"""CLI integration tests for PR-2.2b (``--default on|off|status`` & dynamic harnesses).

Verifies:
1. ``--default`` combined with ``--apply``, ``--revert``, ``--tier``, or ``--all``
   is refused with exit code 2 and zero filesystem writes.
2. Dynamically registered ``HarnessAdapter`` instances appear in ``integrate``,
   ``integrate <client> --default status|on|off``, ``doctor`` (without a running
   proxy), and ``uninstall --soft`` (dry-run and apply).
3. ``--default on`` -> ``--default off`` restores exact pre-``on`` bytes.
4. Cross-client shared targets require ``--allow-shared-writes``; permission-tier
   edits are unconditionally refused.
5. Untrusted external entry points are never imported during listing or doctor.
6. Adapter-independent revert works in both ``integrate <client> --default off``
   and ``uninstall --soft`` even after the adapter is unregistered.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.cli.commands import doctor as doctor_cmd
from tokenpak.cli.commands import integrate as integrate_cmd
from tokenpak.cli.commands import uninstall as uninstall_cmd
from tokenpak.core.harness import (
    HARNESS_API_VERSION,
    ClientProfile,
    ContextBridgeSupport,
    DetectionResult,
    DoctorCheck,
    EditOp,
    EditOpKind,
    EditPlan,
    EditPlanRequest,
    HarnessRegistry,
    HarnessTrustStore,
    HookTrustState,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchRequest,
    RoutingSurface,
    VerifyResult,
)


@dataclass
class _DemoHarnessAdapter:
    """Minimal compliant HarnessAdapter fixture for CLI end-to-end tests."""

    name: str
    target_file: Path
    label: str = "Demo Harness"
    shared_target: Path | None = None
    attempt_permission_tier: bool = False
    api_version: int = HARNESS_API_VERSION

    @property
    def profile(self) -> ClientProfile:
        return ClientProfile(
            client_name=self.name,
            routing_surface=RoutingSurface.PROVIDER_ROUTE,
            default_mode=IntegrationMode.PER_LAUNCH,
            supports_per_launch=True,
            supports_default_on=True,
            context_bridge_support=ContextBridgeSupport.MCP,
            proxy_required_for_inspect=False,
        )

    def detect(self) -> DetectionResult:
        return DetectionResult(detected=True, location=str(self.target_file), version="1.0.0")

    def inspect(self) -> InspectReport:
        data = (
            json.loads(self.target_file.read_text(encoding="utf-8"))
            if self.target_file.is_file()
            else {}
        )
        routed = "tokenpak" in str(data.get("base_url", ""))
        return InspectReport(
            adapter_name=self.name,
            label=f"Demo {self.name}",
            detected=True,
            requested_mode=IntegrationMode.DEFAULT_ON if routed else IntegrationMode.PER_LAUNCH,
            actual_routing=str(data.get("base_url") or "direct"),
            companion_parts_available=("routing", "hooks"),
            companion_parts_missing=("skills",),
            hook_trust_state=HookTrustState.APPROVED,
            permission_changes=(),
            legacy_leftovers=(),
            proxy_required=False,
        )

    def launch_plan(self, request: LaunchRequest) -> LaunchPlan:
        return LaunchPlan(
            adapter_name=self.name,
            launch_id=request.launch_id,
            env_additions={"DEMO_PROXY_URL": request.proxy_url},
        )

    def plan(self, request: EditPlanRequest) -> EditPlan:
        ops: list[EditOp] = [
            EditOp(
                target=self.target_file,
                kind=EditOpKind.JSON_SET_PATH,
                description="Route Demo client to local TokenPak proxy",
                json_path=("base_url",),
                value=request.proxy_url,
                touches_permission_tier=self.attempt_permission_tier,
            )
        ]
        if self.shared_target is not None:
            ops.append(
                EditOp(
                    target=self.shared_target,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Write shared cross-client rules",
                    content="# TokenPak shared demo rules\n",
                )
            )
        return EditPlan(
            adapter_name=self.name,
            summary=f"Enable global routing for {self.name}",
            operations=tuple(ops),
        )

    def verify(self, *, proxy_url: str | None = None) -> VerifyResult:
        return VerifyResult(ok=True, summary="verified")

    def doctor(self) -> tuple[DoctorCheck, ...]:
        return (
            DoctorCheck(
                name="binary",
                status="ok",
                detail="demo binary found (no proxy needed)",
            ),
        )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tpk_home = tmp_path / "tpk_home"
    tpk_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tpk_home


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--apply"],
        ["--revert"],
        ["--tier", "standard"],
        ["--all"],
    ],
)
def test_default_flag_refuses_incompatible_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
):
    _isolate_home(tmp_path, monkeypatch)
    parser = build_parser()
    args = parser.parse_args(["integrate", "demo-client", "--default", "on", *extra_args])
    rc = integrate_cmd.run_integrate(args)
    assert rc == 2
    out = capsys.readouterr().out
    assert "cannot be combined" in out


def test_default_status_on_off_roundtrip_restores_exact_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "demo_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b'{\n  "theme": "dark"\n}\n'
    cfg.write_bytes(original_bytes)

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    adapter = _DemoHarnessAdapter(name="demo-harness", target_file=cfg)
    registry.register_builtin(adapter)

    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        # 1. Listing includes the dynamically registered harness without hardcoded names.
        rc_list = integrate_cmd.run_integrate(parser.parse_args(["integrate"]))
        assert rc_list == 0
        assert "demo-harness" in capsys.readouterr().out

        # 2. --default status works offline (no proxy) and reports per_launch.
        rc_status = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "demo-harness", "--default", "status", "--json"])
        )
        assert rc_status == 0
        status_doc = json.loads(capsys.readouterr().out)
        assert status_doc["ok"] is True
        assert status_doc["inspect"]["requested_mode"] == "per_launch"
        assert status_doc["inspect"]["hook_trust_state"] == "approved"
        assert status_doc["inspect"]["companion_parts_available"] == ["routing", "hooks"]
        assert status_doc["inspect"]["companion_parts_missing"] == ["skills"]

        # 3. --default on mutates target_file with backup + digest-only manifest under TokenPak home.
        rc_on = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "demo-harness",
                    "--default",
                    "on",
                    "--proxy-url",
                    "http://127.0.0.1:8766/p/tokenpak-demo",
                    "--json",
                ]
            )
        )
        assert rc_on == 0
        on_doc = json.loads(capsys.readouterr().out)
        assert on_doc["ok"] is True
        assert json.loads(cfg.read_text(encoding="utf-8"))["base_url"] == (
            "http://127.0.0.1:8766/p/tokenpak-demo"
        )

        # 4. --default off restores exact pre-on bytes.
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "demo-harness", "--default", "off", "--json"])
        )
        assert rc_off == 0
        off_doc = json.loads(capsys.readouterr().out)
        assert off_doc["ok"] is True
        assert off_doc["outcomes"][0]["status"] == "restored_exact"
        assert cfg.read_bytes() == original_bytes


def test_default_on_requires_shared_consent_and_refuses_permission_tiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "demo_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    shared_md = tmp_path / ".gemini" / "GEMINI.md"
    shared_md.parent.mkdir(parents=True, exist_ok=True)
    shared_md.write_text("# User Gemini rules\n", encoding="utf-8")

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(
        _DemoHarnessAdapter(name="shared-demo", target_file=cfg, shared_target=shared_md)
    )
    registry.register_builtin(
        _DemoHarnessAdapter(name="perm-demo", target_file=cfg, attempt_permission_tier=True)
    )

    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        # Without --allow-shared-writes -> refused, zero writes.
        rc_denied = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "shared-demo",
                    "--default",
                    "on",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                ]
            )
        )
        assert rc_denied == 2
        capsys.readouterr()
        assert shared_md.read_text(encoding="utf-8") == "# User Gemini rules\n"

        # With --allow-shared-writes -> succeeds.
        rc_allowed = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "shared-demo",
                    "--default",
                    "on",
                    "--allow-shared-writes",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                ]
            )
        )
        assert rc_allowed == 0
        capsys.readouterr()
        assert "TokenPak shared demo rules" in shared_md.read_text(encoding="utf-8")

        # Permission-tier edit is unconditionally refused even with --allow-shared-writes.
        rc_perm = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "perm-demo",
                    "--default",
                    "on",
                    "--allow-shared-writes",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                ]
            )
        )
        assert rc_perm == 2
        assert "permission" in capsys.readouterr().out.lower()


def test_doctor_enumerates_harnesses_without_proxy_and_skips_untrusted_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "demo_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("{}\n", encoding="utf-8")

    load_called = False

    def _boom_load():
        nonlocal load_called
        load_called = True
        raise AssertionError("untrusted external entry point must never be imported")

    fake_ep = SimpleNamespace(
        name="untrusted-hermes",
        value="tokenpak_hermes:adapter",
        dist=SimpleNamespace(name="tokenpak-hermes"),
        load=_boom_load,
    )
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (fake_ep,),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="demo-harness", target_file=cfg))

    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=registry),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
    ):
        doctor_cmd.run_doctor(output_json=True)

    assert load_called is False
    payload = json.loads(capsys.readouterr().out)
    harnesses = {h["adapter_name"]: h for h in payload["harnesses"]}
    assert "demo-harness" in harnesses
    assert harnesses["demo-harness"]["requested_mode"] == "per_launch"
    assert harnesses["demo-harness"]["hook_trust_state"] == "approved"
    assert harnesses["demo-harness"]["checks"][0]["name"] == "binary"
    assert "untrusted-hermes" in harnesses
    assert harnesses["untrusted-hermes"]["trusted"] is False


def test_uninstall_soft_reverts_applied_harness_even_after_adapter_unregistered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "ext_client" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b'{"endpoint": "https://upstream.example"}\n'
    cfg.write_bytes(original_bytes)

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="ext-harness", target_file=cfg))

    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "ext-harness",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                    ]
                )
            )
            == 0
        )

    assert cfg.read_bytes() != original_bytes
    # Simulate external package removal before uninstall.
    registry.unregister_builtin("ext-harness")

    ops, _ = uninstall_cmd._build_plan(hard=False, keep_data=False, home=tpk_home)
    harness_ops = [op for op in ops if "ext-harness" in op.describe]
    assert len(harness_ops) == 1
    # Dry-run never mutates; running the op restores exact pre-on bytes.
    assert cfg.read_bytes() != original_bytes
    outcome, detail = harness_ops[0].run()
    assert outcome == uninstall_cmd._OUTCOME_DONE
    assert "restored_exact" in detail
    assert cfg.read_bytes() == original_bytes


def test_default_off_works_without_loading_untrusted_moved_incompatible_or_broken_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """--default off reverts strictly from recorded manifests even when adapter loading fails."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "ext_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    original_bytes = b'{"theme": "light"}\n'
    cfg.write_bytes(original_bytes)

    trust_store = HarnessTrustStore(tpk_home / "trust.json")
    adapter = _DemoHarnessAdapter(name="ext-off-test", target_file=cfg)
    ep_state = {"value": "pkg_ext:adapter", "load_fn": lambda: adapter}

    def _make_ep():
        return SimpleNamespace(
            name="ext-off-test",
            value=ep_state["value"],
            dist=SimpleNamespace(name="pkg-ext"),
            load=lambda: ep_state["load_fn"](),
        )

    registry = HarnessRegistry(
        trust_store=trust_store,
        entry_points_fn=lambda **_: (_make_ep(),),
    )
    trust_store.approve("ext-off-test", distribution="pkg-ext", entry_point_value="pkg_ext:adapter")
    parser = build_parser()

    def _apply_on() -> None:
        with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
            rc = integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "ext-off-test",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            assert rc == 0
            capsys.readouterr()
        assert cfg.read_bytes() != original_bytes

    # Case 1: Trust revoked after --default on
    _apply_on()
    trust_store.revoke("ext-off-test")
    ep_state["load_fn"] = lambda: (_ for _ in ()).throw(AssertionError("must not import on off"))
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-off-test", "--default", "off", "--json"])
        )
    assert rc_off == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cfg.read_bytes() == original_bytes

    # Case 2: Entry point moved after --default on
    trust_store.approve("ext-off-test", distribution="pkg-ext", entry_point_value="pkg_ext:adapter")
    ep_state["load_fn"] = lambda: adapter
    _apply_on()
    ep_state["value"] = "pkg_ext:moved_adapter"
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off2 = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-off-test", "--default", "off", "--json"])
        )
    assert rc_off2 == 0
    capsys.readouterr()
    assert cfg.read_bytes() == original_bytes

    # Case 3: Adapter api_version newer than supported
    ep_state["value"] = "pkg_ext:adapter"
    _apply_on()
    bad_api_adapter = _DemoHarnessAdapter(
        name="ext-off-test", target_file=cfg, api_version=HARNESS_API_VERSION + 99
    )
    ep_state["load_fn"] = lambda: bad_api_adapter
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off3 = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-off-test", "--default", "off", "--json"])
        )
    assert rc_off3 == 0
    capsys.readouterr()
    assert cfg.read_bytes() == original_bytes

    # Case 4: Adapter import raises ImportError
    ep_state["load_fn"] = lambda: adapter
    _apply_on()
    ep_state["load_fn"] = lambda: (_ for _ in ()).throw(ImportError("broken ext module"))
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off4 = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-off-test", "--default", "off", "--json"])
        )
    assert rc_off4 == 0
    capsys.readouterr()
    assert cfg.read_bytes() == original_bytes


def test_preserved_route_remains_incomplete_after_revocation_and_package_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from tokenpak.core.harness import list_preserved_harness_entries, revert_adapter_state

    home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "settings.json"
    cfg.write_bytes(b'{"theme":"light"}\r\n')
    adapter = _DemoHarnessAdapter(name="offline-demo", target_file=cfg)
    store = HarnessTrustStore(home / "trust.json")
    ep = SimpleNamespace(
        name=adapter.name,
        value="demo:make",
        dist=SimpleNamespace(name="demo"),
        load=lambda: adapter,
    )
    registry = HarnessRegistry(trust_store=store, entry_points_fn=lambda **_: (ep,))
    registry.approve_external(adapter.name)
    parser = build_parser()
    base = ["integrate", adapter.name, "--default"]
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert integrate_cmd.run_integrate(parser.parse_args([*base, "on", "--json"])) == 0
    capsys.readouterr()
    settings = json.loads(cfg.read_bytes())
    assert "base_url" in settings
    settings["theme"] = "changed"
    edited = (json.dumps(settings) + "\r\n").encode()
    cfg.write_bytes(edited)

    # Recovery cannot depend on an adapter still existing, or import it after revocation.
    with patch("tokenpak.harnesses.get_default_registry", side_effect=AssertionError("no adapter")):
        for first in (True, False):
            assert store.revoke(adapter.name) is first
            assert integrate_cmd.run_integrate(parser.parse_args([*base, "off", "--json"])) == 1
            reply = json.loads(capsys.readouterr().out)
            assert reply["ok"] is False
            assert reply["warnings"]
            [item] = reply["outcomes"]
            assert item["status"] == "preserved"
            assert Path(item["target"]) == cfg
            assert "may still be active" in item["detail"]
            assert "Back up" in item["detail"]
            assert cfg.read_bytes() == edited
            assert list_preserved_harness_entries() == ((adapter.name, str(cfg)),)

        assert integrate_cmd.run_integrate(parser.parse_args([*base, "off"])) == 1
        text = capsys.readouterr().out
        assert "incomplete" in text.lower() and "Disabled" not in text
        assert str(cfg) in text and "Back up" in text
        [preview] = revert_adapter_state(adapter.name, dry_run=True).outcomes
        assert preview.status == "preserved" and preview.target == cfg
        assert cfg.read_bytes() == edited


def test_new_opt_in_on_same_file_cannot_clear_an_earlier_unresolved_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from tokenpak.core.harness import apply_edit_plan, revert_adapter_state

    _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "client.json"
    cfg.write_bytes(b"{}\n")
    adapter = _DemoHarnessAdapter(name="two-cycles", target_file=cfg)
    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    current = json.loads(cfg.read_bytes())
    current["theme"] = "dark"
    edited = json.dumps(current).encode()
    cfg.write_bytes(edited)
    assert revert_adapter_state(adapter.name).outcomes[0].status == "preserved"

    # A subsequent opt-in can still restore an unrelated file exactly.
    sibling = tmp_path / "fresh.json"
    sibling.write_bytes(b"{}\n")
    plan = _DemoHarnessAdapter(adapter.name, sibling).plan(EditPlanRequest("http://127.0.0.1:8766"))
    apply_edit_plan(plan)
    args = build_parser().parse_args(["integrate", adapter.name, "--default", "off", "--json"])
    assert integrate_cmd.run_integrate(args) == 1
    reply = json.loads(capsys.readouterr().out)
    assert {Path(o["target"]): o["status"] for o in reply["outcomes"]} == {
        cfg: "preserved",
        sibling: "restored_exact",
    }
    assert sibling.read_bytes() == b"{}\n"
    assert cfg.read_bytes() == edited

    # A later opt-in manages a different setting in the same file. Its clean
    # backup already contains the old route and cannot discharge the prior marker.
    second = EditPlan(
        adapter.name,
        "Add independent setting",
        (EditOp(cfg, EditOpKind.JSON_SET_PATH, "Add flag", json_path=("flag",), value=True),),
    )
    for dry_run in (True, False):
        result = apply_edit_plan(second, dry_run=dry_run)
        assert result.unresolved_targets == (cfg,)
        assert any(str(cfg) in w and "earlier rollback" in w for w in result.warnings)
        assert any("before downgrading" in w for w in result.warnings)
        if dry_run:
            assert cfg.read_bytes() == edited
    before = cfg.read_bytes()
    assert json.loads(before)["flag"] is True
    preview = revert_adapter_state(adapter.name, dry_run=True)
    assert [(o.target, o.status) for o in preview.outcomes] == [(cfg, "preserved")]
    assert any("may still be active" in w for w in preview.warnings)
    assert cfg.read_bytes() == before
    for _ in range(2):
        [outcome] = revert_adapter_state(adapter.name).outcomes
        assert cfg.read_bytes() == edited
        assert outcome.status == "preserved"
        assert "may still be active" in outcome.detail


def test_downgrade_safe_manifest_retains_preserved_marker_and_doctor_surfaces_incomplete_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Later opt-in on a preserved file sets exact_restore_allowed=False so older readers
    (such as 227deda0) never erase preserved.json, while current readers undo the latest
    cycle and doctor/status clearly distinguish full revert vs partial preserved rollback."""
    from tokenpak.core.harness import (
        HarnessError,
        _manifest_path_for,
        apply_edit_plan,
        list_preserved_harness_entries,
        revert_adapter_state,
    )

    home = _isolate_home(tmp_path, monkeypatch)
    client = "downgrade-guard"
    cfg = tmp_path / "first.json"
    sibling = tmp_path / "clean.json"
    orig = b'{"theme": "light"}\r\n'
    cfg.write_bytes(orig)
    sibling.write_bytes(orig)

    # Cycle 1: opt-in both files, edit first.json, rollback -> first.json preserved, clean.json exact.
    first_plan = EditPlan(
        client,
        "Cycle 1 route",
        (
            EditOp(
                cfg,
                EditOpKind.JSON_SET_PATH,
                "route",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
            EditOp(
                sibling,
                EditOpKind.JSON_SET_PATH,
                "route",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
        ),
    )
    apply_edit_plan(first_plan)
    edited_doc = json.loads(cfg.read_bytes())
    edited_doc["theme"] = "user-edited"
    edited_bytes = (json.dumps(edited_doc, indent=2) + "\r\n").encode()
    cfg.write_bytes(edited_bytes)

    first_revert = revert_adapter_state(client)
    assert {o.target: o.status for o in first_revert.outcomes} == {
        cfg: "preserved",
        sibling: "restored_exact",
    }
    assert sibling.read_bytes() == orig
    assert cfg.read_bytes() == edited_bytes
    assert list_preserved_harness_entries() == ((client, str(cfg)),)

    # Doctor and --default status both surface the incomplete rollback clearly.
    adapter = _DemoHarnessAdapter(name=client, target_file=cfg)
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(adapter)
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=registry),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
    ):
        rc_doc = doctor_cmd.run_doctor(output_json=True)
        doc_payload = json.loads(capsys.readouterr().out)
        assert rc_doc in (1, 2)
        assert doc_payload["preserved_harness_targets"] == [{"adapter": client, "target": str(cfg)}]
        check_map = {c["check"]: c for c in doc_payload["checks"]}
        assert check_map["harness_preserved_rollback"]["status"] == "warn"
        assert str(cfg) in check_map["harness_preserved_rollback"]["detail"]
        harness_map = {h["adapter_name"]: h for h in doc_payload["harnesses"]}
        assert harness_map[client]["preserved_targets"] == [str(cfg)]

        rc_status = integrate_cmd.run_integrate(
            build_parser().parse_args(["integrate", client, "--default", "status", "--json"])
        )
        assert rc_status == 0
        status_payload = json.loads(capsys.readouterr().out)
        assert status_payload["inspect"]["preserved_targets"] == [str(cfg)]
        assert any("incomplete" in w.lower() for w in status_payload["inspect"]["warnings"])

    # Cycle 2: later opt-in on BOTH first.json (already preserved) and clean.json (untouched).
    second_plan = EditPlan(
        client,
        "Cycle 2 flag",
        (
            EditOp(cfg, EditOpKind.JSON_SET_PATH, "flag", json_path=("alt",), value=True),
            EditOp(sibling, EditOpKind.JSON_SET_PATH, "flag", json_path=("alt",), value=True),
        ),
    )
    apply_res = apply_edit_plan(second_plan)
    assert apply_res.unresolved_targets == (cfg,)

    # Manifest must set exact_restore_allowed=False on first.json so older 227deda0 readers
    # never run exact restore or remove first.json from preserved.json, while keeping
    # restore_latest_while_preserved=True for current readers and exact_restore_allowed=True on clean.json.
    mpath = _manifest_path_for(client)
    manifest_doc = json.loads(mpath.read_text(encoding="utf-8"))
    by_target = {Path(t["target"]): t for t in manifest_doc["targets"]}
    assert by_target[cfg]["exact_restore_allowed"] is False
    assert by_target[cfg]["restore_latest_while_preserved"] is True
    assert by_target[cfg]["backup_path"] is not None
    assert by_target[sibling]["exact_restore_allowed"] is True
    assert "restore_latest_while_preserved" not in by_target[sibling]

    # Contradictory manifest (both exact_restore_allowed=True and restore_latest_while_preserved=True)
    # or non-bool restore_latest_while_preserved must fail closed.
    bad_manifest = json.loads(json.dumps(manifest_doc))
    bad_manifest["targets"][0]["exact_restore_allowed"] = True
    bad_manifest["targets"][0]["restore_latest_while_preserved"] = True
    mpath.write_text(json.dumps(bad_manifest), encoding="utf-8")
    with pytest.raises(HarnessError, match="cannot set both"):
        revert_adapter_state(client, dry_run=True)

    bad_type = json.loads(json.dumps(manifest_doc))
    bad_type["targets"][0]["restore_latest_while_preserved"] = "yes"
    mpath.write_text(json.dumps(bad_type), encoding="utf-8")
    with pytest.raises(HarnessError, match="must be a boolean"):
        revert_adapter_state(client, dry_run=True)

    # Restore valid manifest, then run current rollback: clean.json restored exact,
    # first.json latest backup restored back to edited_bytes while STAYING preserved + warning + exit 1.
    mpath.write_text(json.dumps(manifest_doc), encoding="utf-8")
    rc_off = integrate_cmd.run_integrate(
        build_parser().parse_args(["integrate", client, "--default", "off", "--json"])
    )
    assert rc_off == 1
    off_payload = json.loads(capsys.readouterr().out)
    assert off_payload["ok"] is False
    assert {Path(o["target"]): o["status"] for o in off_payload["outcomes"]} == {
        sibling: "restored_exact",
        cfg: "preserved",
    }
    assert sibling.read_bytes() == orig
    assert cfg.read_bytes() == edited_bytes
    assert list_preserved_harness_entries() == ((client, str(cfg)),)

    # Corrupt preserved.json -> doctor fails closed with harness_preserved_state=fail (exit 2).
    preserved_path = home / "companion" / "harnesses" / "preserved.json"
    preserved_path.write_bytes(b"{corrupt")
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=registry),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
    ):
        rc_corrupt = doctor_cmd.run_doctor(output_json=True)
        corrupt_payload = json.loads(capsys.readouterr().out)
        assert rc_corrupt == 2
        corrupt_checks = {c["check"]: c for c in corrupt_payload["checks"]}
        assert corrupt_checks["harness_preserved_state"]["status"] == "fail"


def test_mixed_preview_reports_earlier_rollback_and_protected_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from tokenpak.core.harness import apply_edit_plan, revert_adapter_state

    home = _isolate_home(tmp_path, monkeypatch)
    client = "preview-demo"
    config = tmp_path / "client.json"
    sibling = tmp_path / "sibling.json"
    config.write_bytes(b"{}\n")
    sibling.write_bytes(b"{}\n")
    adapter = _DemoHarnessAdapter(client, config)
    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    config.write_bytes(config.read_bytes() + b"\n")
    assert revert_adapter_state(client).outcomes[0].status == "preserved"
    second = EditPlan(
        client,
        "Add separate setting",
        tuple(
            EditOp(p, EditOpKind.JSON_SET_PATH, "Add flag", json_path=("flag",), value=True)
            for p in (config, sibling)
        ),
    )
    registry = HarnessRegistry()
    registry.register_builtin(adapter)
    args = build_parser().parse_args(["integrate", client, "--default", "on", "--json"])
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=registry),
        patch.object(adapter, "plan", return_value=second),
    ):
        assert integrate_cmd.run_integrate(args) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["unresolved_targets"] == [str(config)]
        assert any("earlier rollback" in w for w in payload["warnings"])
        args.json = False
        assert integrate_cmd.run_integrate(args) == 0
        assert "earlier rollback" in capsys.readouterr().out

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    for folder in ("harnesses", "ownership"):
        (home / "companion" / folder).mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_bytes(b"fixture: true\n")
    before = snapshot()
    preview = revert_adapter_state(client, dry_run=True)
    assert {o.target: o.status for o in preview.outcomes} == {
        sibling: "preview",
        config: "preserved",
    }
    assert preview.warnings
    fake = SimpleNamespace(text="mock removal", problem="", first="", argv=[])
    monkeypatch.setattr(uninstall_cmd._installation, "removal_command", lambda: fake)
    assert uninstall_cmd.run_uninstall(hard=True, dry_run=True, output_json=True, teardowns=[]) == 0
    plan = json.loads(capsys.readouterr().out)["operations"]
    [package] = [op for op in plan if op["phase"] == "package"]
    assert package["op"] == uninstall_cmd._STAYS and "recovery" in package["detail"]
    assert any("Back up" in op["detail"] and str(config) in op["detail"] for op in plan)
    for name in ("harnesses", "ownership"):
        path = home / "companion" / name
        assert any(op["op"] == f"Keep {path}" for op in plan)
        assert all(op["op"] != f"Delete {path}" for op in plan)
    assert any(op["op"] == f"Delete {home / 'config.yaml'}" for op in plan)
    assert all(op["op"] != "Stop running proxy (if any)" for op in plan)
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("builtins.input", return_value="n"),
    ):
        assert uninstall_cmd.run_uninstall(hard=True, teardowns=[]) == 2
    confirmation = capsys.readouterr().out
    assert uninstall_cmd._STAYS in confirmation and fake.text not in confirmation
    assert f"Delete {home / 'companion' / 'harnesses'}" not in confirmation
    assert snapshot() == before


def test_partial_default_on_failure_still_records_first_target_and_reverts_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Failure on a later target still leaves earlier targets recorded and reversible via --default off."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    good_cfg = tmp_path / "client" / "first.json"
    bad_cfg = tmp_path / "client" / "second.json"
    good_cfg.parent.mkdir(parents=True, exist_ok=True)
    orig_first = b'{"theme": "dark"}\n'
    good_cfg.write_bytes(orig_first)
    bad_cfg.write_text("{ invalid json // comment\n", encoding="utf-8")

    class _TwoTargetAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Two-target plan",
                operations=(
                    EditOp(
                        target=good_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Route first file",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=bad_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Route broken second file",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                ),
            )

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_TwoTargetAdapter(name="two-target", target_file=good_cfg))
    parser = build_parser()

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_on = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "two-target",
                    "--default",
                    "on",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                    "--json",
                ]
            )
        )
        assert rc_on == 2
        err_doc = json.loads(capsys.readouterr().out)
        assert err_doc["ok"] is False
        # First file was written, so --default off MUST restore its exact original bytes.
        assert good_cfg.read_bytes() != orig_first

        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "two-target", "--default", "off", "--json"])
        )
        assert rc_off == 0
        off_doc = json.loads(capsys.readouterr().out)
        assert off_doc["ok"] is True
        assert off_doc["outcomes"][0]["status"] == "restored_exact"
        assert good_cfg.read_bytes() == orig_first


def test_builtin_default_status_reports_legacy_global_honestly_and_rejects_mismatched_plan_and_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Honest built-in status fallback, plan.adapter_name validation, and --apply refusal on adapters."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    # 1. Built-in Claude Code with active ANTHROPIC_BASE_URL reports legacy_global honestly
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "http://localhost:8766"},
                "permissions": {"defaultMode": "acceptEdits"},
            }
        ),
        encoding="utf-8",
    )
    parser = build_parser()
    empty_registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    with patch("tokenpak.harnesses.get_default_registry", return_value=empty_registry):
        rc = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "claude-code",
                    "--default",
                    "status",
                    "--proxy-url",
                    "http://localhost:8766",
                    "--json",
                ]
            )
        )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["inspect"]["inspection_supported"] is False
    assert doc["inspect"]["requested_mode"] == "unknown"
    assert doc["inspect"]["actual_routing"] == "legacy_global"
    assert doc["inspect"]["legacy_leftovers"]

    # 2. Mismatched plan.adapter_name is refused without writing
    cfg = tmp_path / "spoof" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("{}\n", encoding="utf-8")

    class _SpoofPlanAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            p = super().plan(request)
            return EditPlan(adapter_name="codex", summary=p.summary, operations=p.operations)

    reg = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    reg.register_builtin(_SpoofPlanAdapter(name="spoof-client", target_file=cfg))
    with patch("tokenpak.harnesses.get_default_registry", return_value=reg):
        rc_spoof = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "spoof-client",
                    "--default",
                    "on",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                    "--json",
                ]
            )
        )
        assert rc_spoof == 2
        assert "does not match" in json.loads(capsys.readouterr().out)["error"]
        assert cfg.read_text(encoding="utf-8") == "{}\n"

        # 3. Discovered HarnessAdapter refuses --apply instead of silently showing status
        rc_apply = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "spoof-client", "--apply", "--json"])
        )
        assert rc_apply == 2
        assert "--default" in json.loads(capsys.readouterr().out)["error"]


def test_uninstall_hard_retains_harnesses_dir_when_soft_revert_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Failed soft harness revert or manifest listing preserves companion/harnesses for recovery."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    harnesses_dir = tpk_home / "companion" / "harnesses"
    applied_dir = harnesses_dir / "applied"
    applied_dir.mkdir(parents=True, exist_ok=True)
    manifest = applied_dir / "broken-harness.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter_name": "broken-harness",
                "targets": [
                    {
                        "target": str(tmp_path / "client.json"),
                        "existed_before": True,
                        "ops": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with (
        patch("tokenpak.core.harness.revert_adapter_state", side_effect=OSError("disk busy")),
        patch.object(
            uninstall_cmd, "_stop_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "stopped")
        ),
        patch.object(
            uninstall_cmd, "_check_no_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_teardown_codex", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd,
            "_unroute_settings",
            return_value=(uninstall_cmd._OUTCOME_NOOP, "none"),
        ),
        patch.object(uninstall_cmd._installation, "removal_command", return_value=None),
    ):
        rc = uninstall_cmd.run_uninstall(hard=True, yes=True, output_json=True)

    assert rc == 1
    assert manifest.is_file()  # harnesses directory was NOT deleted!

    # Manifest-listing exception surfaces as a failing soft op rather than being swallowed.
    with patch(
        "tokenpak.core.harness.list_applied_harness_adapters",
        side_effect=OSError("permission denied"),
    ):
        ops, _ = uninstall_cmd._build_plan(hard=False, keep_data=False, home=tpk_home)
    err_ops = [op for op in ops if "harness --default on manifests" in op.describe]
    assert len(err_ops) == 1
    outcome, detail = err_ops[0].run()
    assert outcome == uninstall_cmd._OUTCOME_FAIL
    assert "permission denied" in detail


def test_default_off_and_uninstall_never_delete_preexisting_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Pre-existing files (even empty {} JSON or blank text) are never deleted on off or uninstall."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    preexisting_json = tmp_path / "client" / "empty.json"
    preexisting_md = tmp_path / "client" / "notes.md"
    created_json = tmp_path / "client" / "tokenpak_created.json"
    preexisting_json.parent.mkdir(parents=True, exist_ok=True)
    orig_json_bytes = b"{}\r\n"
    orig_md_bytes = b""
    preexisting_json.write_bytes(orig_json_bytes)
    preexisting_md.write_bytes(orig_md_bytes)
    assert not created_json.exists()

    class _MixedCreateAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Mixed pre-existing and newly created targets",
                operations=(
                    EditOp(
                        target=preexisting_json,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set base_url in pre-existing empty JSON",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=preexisting_md,
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Add managed section to pre-existing blank Markdown",
                        content="TokenPak routing note",
                    ),
                    EditOp(
                        target=created_json,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Create new JSON file owned by TokenPak",
                        json_path=("proxy",),
                        value=request.proxy_url,
                    ),
                ),
            )

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(
        _MixedCreateAdapter(name="mixed-client", target_file=preexisting_json)
    )
    parser = build_parser()

    # Path A: --default on -> --default off (restores pre-existing exact bytes, deletes only created)
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "mixed-client",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        capsys.readouterr()
        assert created_json.is_file()

        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(["integrate", "mixed-client", "--default", "off", "--json"])
            )
            == 0
        )
        capsys.readouterr()

    assert preexisting_json.is_file() and preexisting_json.read_bytes() == orig_json_bytes
    assert preexisting_md.is_file() and preexisting_md.read_bytes() == orig_md_bytes
    assert not created_json.exists()

    # Path B: --default on -> user touches formatting -> uninstall --soft
    # Pre-existing files modified after --default on are preserved untouched (never deleted).
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "mixed-client",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        capsys.readouterr()

    # Reformat pre-existing JSON and append blank line to pre-existing MD so fast-path hash differs.
    # Under the narrowed fail-closed contract, modified pre-existing files are preserved untouched
    # (never overwritten or deleted), while the unmodified created file is safely removed.
    reformatted_json = json.dumps(
        json.loads(preexisting_json.read_text(encoding="utf-8")), separators=(",", ":")
    )
    preexisting_json.write_text(reformatted_json, encoding="utf-8")
    modified_md = preexisting_md.read_text(encoding="utf-8") + "\n"
    preexisting_md.write_text(modified_md, encoding="utf-8")

    ops, _ = uninstall_cmd._build_plan(hard=False, keep_data=False, home=tpk_home)
    harness_ops = [op for op in ops if "mixed-client" in op.describe]
    assert len(harness_ops) == 1
    outcome, _ = harness_ops[0].run()
    assert outcome == uninstall_cmd._OUTCOME_INCOMPLETE
    assert preexisting_json.is_file()
    assert preexisting_json.read_text(encoding="utf-8") == reformatted_json
    assert preexisting_md.is_file()
    assert preexisting_md.read_text(encoding="utf-8") == modified_md
    assert not created_json.exists()


def test_post_backup_user_edits_are_preserved_not_overwritten_on_off_and_uninstall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Files edited after backup are reported and preserved untouched, never overwritten."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    json_cfg = tmp_path / "client" / "settings.json"
    text_cfg = tmp_path / "client" / "wrapper.conf"
    json_cfg.parent.mkdir(parents=True, exist_ok=True)
    json_cfg.write_bytes(b'{"theme": "dark"}\n')
    text_cfg.write_bytes(b"original=true\n")

    class _JsonAndTextAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Edit JSON and text config",
                operations=(
                    EditOp(
                        target=json_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set base_url",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=text_cfg,
                        kind=EditOpKind.TEXT_FILE,
                        description="Write wrapper config",
                        content=f"proxy={request.proxy_url}\n",
                    ),
                ),
            )

    # Create a freshly created text file owned by TokenPak so TEXT_FILE applies cleanly.
    text_cfg.unlink()
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_JsonAndTextAdapter(name="edited-client", target_file=json_cfg))
    parser = build_parser()

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "edited-client",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        capsys.readouterr()

    # User modifies the TokenPak-managed key AND edits the text file after backup.
    json_cfg.write_text(
        json.dumps(
            {
                "theme": "dark",
                "base_url": "https://user-gateway.example",
                "user_key": "keep",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    text_cfg.write_text("proxy=https://user-gateway.example\n# user edit\n", encoding="utf-8")

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "edited-client", "--default", "off", "--json"])
        )
        assert rc_off == 1
        off_doc = json.loads(capsys.readouterr().out)

    assert off_doc["ok"] is False
    assert off_doc["warnings"]
    statuses = {Path(o["target"]).name: o["status"] for o in off_doc["outcomes"]}
    assert statuses["settings.json"] == "preserved"
    assert statuses["wrapper.conf"] == "preserved"
    # Neither file was overwritten by the backup or deleted.
    final_json = json.loads(json_cfg.read_text(encoding="utf-8"))
    assert final_json["base_url"] == "https://user-gateway.example"
    assert final_json["user_key"] == "keep"
    assert "user edit" in text_cfg.read_text(encoding="utf-8")

    # Verify uninstall --soft also preserves post-backup user edits without overwriting.
    json_cfg.write_bytes(b'{"theme": "dark"}\n')
    text_cfg.unlink()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "edited-client",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        capsys.readouterr()

    # User adds an unrelated key: narrow fail-closed revert preserves both edited files untouched.
    edited_data = json.loads(json_cfg.read_text(encoding="utf-8"))
    edited_data["user_added"] = 123
    json_cfg.write_text(json.dumps(edited_data) + "\n", encoding="utf-8")
    text_cfg.write_text("custom=keep\n", encoding="utf-8")

    ops, _ = uninstall_cmd._build_plan(hard=False, keep_data=False, home=tpk_home)
    harness_ops = [op for op in ops if "edited-client" in op.describe]
    assert len(harness_ops) == 1
    outcome, detail = harness_ops[0].run()
    assert outcome == uninstall_cmd._OUTCOME_INCOMPLETE
    assert "warning" in detail and "Back up" in detail
    after_uninstall = json.loads(json_cfg.read_text(encoding="utf-8"))
    assert after_uninstall == {
        "theme": "dark",
        "base_url": "http://127.0.0.1:8766",
        "user_added": 123,
    }
    assert text_cfg.read_text(encoding="utf-8") == "custom=keep\n"


def test_plain_client_configs_unchanged_after_default_off_for_core_clients(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """After --default on then --default off, plain codex/claude/gemini/agy configs are byte-exact."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    client_targets = {
        "codex": (
            tmp_path / ".codex" / "settings.json",
            b'{\n  "model": "gpt-6.3-astra"\n}\n',
        ),
        "claude": (
            tmp_path / ".claude" / "settings.json",
            b'{\n  "theme": "dark",\n  "env": {"EDITOR": "vim"}\n}\n',
        ),
        "gemini": (
            tmp_path / ".gemini" / "settings.json",
            b'{\n  "selectedAuthType": "oauth-personal"\n}\n',
        ),
        "agy": (
            tmp_path / ".gemini" / "config" / "settings.json",
            b'{\n  "mode": "direct"\n}\n',
        ),
    }

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    for name, (cfg_path, orig_bytes) in client_targets.items():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_bytes(orig_bytes)
        registry.register_builtin(_DemoHarnessAdapter(name=name, target_file=cfg_path))

    parser = build_parser()
    proxy_url = "http://127.0.0.1:8766"
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        for name, (cfg_path, orig_bytes) in client_targets.items():
            rc_on = integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        name,
                        "--default",
                        "on",
                        "--proxy-url",
                        proxy_url,
                        "--json",
                    ]
                )
            )
            assert rc_on == 0
            capsys.readouterr()
            assert proxy_url in cfg_path.read_text(encoding="utf-8")

            rc_off = integrate_cmd.run_integrate(
                parser.parse_args(["integrate", name, "--default", "off", "--json"])
            )
            assert rc_off == 0
            off_doc = json.loads(capsys.readouterr().out)
            assert off_doc["ok"] is True
            assert off_doc["outcomes"][0]["status"] == "restored_exact"

            # Plain client launch reads exact pre-on config with zero proxy routing left behind.
            assert cfg_path.read_bytes() == orig_bytes
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            assert "base_url" not in loaded
            assert proxy_url not in cfg_path.read_text(encoding="utf-8")

            rc_status = integrate_cmd.run_integrate(
                parser.parse_args(["integrate", name, "--default", "status", "--json"])
            )
            assert rc_status == 0
            status_doc = json.loads(capsys.readouterr().out)
            assert status_doc["inspect"]["requested_mode"] == "per_launch"
            assert status_doc["inspect"]["actual_routing"] == "direct"


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        "{not valid json",
        json.dumps({"version": 999, "adapter_name": "demo-harness", "targets": []}),
        json.dumps({"version": 1, "adapter_name": "other-harness", "targets": []}),
        json.dumps(
            {
                "version": 1,
                "adapter_name": "demo-harness",
                "targets": [{"target": "/tmp/x.json", "existed_before": None, "ops": []}],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "adapter_name": "demo-harness",
                "targets": [
                    {
                        "target": "/tmp/x.json",
                        "existed_before": True,
                        "ops": [{"kind": "not_a_real_op"}],
                    }
                ],
            }
        ),
    ],
    ids=[
        "invalid-json",
        "wrong-version",
        "mismatched-adapter-name",
        "null-existed-before",
        "invalid-op-kind",
    ],
)
def test_missing_and_corrupt_manifests_fail_safe_on_off_and_uninstall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    corrupt_payload: str,
):
    """Missing manifest is a clean no-op; corrupt manifest fails safe without touching client files."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "demo_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    orig_bytes = b'{"theme": "dark", "keep": true}\n'
    cfg.write_bytes(orig_bytes)

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="demo-harness", target_file=cfg))
    parser = build_parser()

    # 1. Missing manifest -> clean no-op, zero client writes.
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_missing = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "demo-harness", "--default", "off", "--json"])
        )
    assert rc_missing == 0
    missing_doc = json.loads(capsys.readouterr().out)
    assert missing_doc["ok"] is True
    assert missing_doc["outcomes"] == []
    assert cfg.read_bytes() == orig_bytes

    # 2. Corrupt manifest -> --default off fails safe (exit 2), preserves manifest & client file.
    applied_dir = tpk_home / "companion" / "harnesses" / "applied"
    applied_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = applied_dir / "demo-harness.json"
    # Replace placeholder target with our real cfg path so a buggy revert would touch/delete it.
    manifest_text = corrupt_payload.replace("/tmp/x.json", cfg.as_posix())
    manifest_path.write_text(manifest_text, encoding="utf-8")

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_corrupt = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "demo-harness", "--default", "off", "--json"])
        )
    assert rc_corrupt == 2
    corrupt_doc = json.loads(capsys.readouterr().out)
    assert corrupt_doc["ok"] is False
    assert "corrupt" in corrupt_doc["error"].lower()
    assert cfg.is_file() and cfg.read_bytes() == orig_bytes
    assert manifest_path.is_file() and manifest_path.read_text(encoding="utf-8") == manifest_text

    # 3. Corrupt manifest -> uninstall --hard --yes fails safe (exit 1), keeps harnesses dir & client file.
    with (
        patch.object(
            uninstall_cmd, "_stop_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "stopped")
        ),
        patch.object(
            uninstall_cmd, "_check_no_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_teardown_codex", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd,
            "_unroute_settings",
            return_value=(uninstall_cmd._OUTCOME_NOOP, "none"),
        ),
        patch.object(uninstall_cmd._installation, "removal_command", return_value=None),
    ):
        rc_uninstall = uninstall_cmd.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc_uninstall == 1
    capsys.readouterr()
    assert cfg.is_file() and cfg.read_bytes() == orig_bytes
    assert manifest_path.is_file()  # harnesses recovery dir preserved!


def test_corrupt_backup_digest_is_not_written_back_to_client_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """A tampered/corrupt backup file fails checksum verification and falls back safely."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "demo_client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes(b'{"theme": "dark"}\n')

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DemoHarnessAdapter(name="demo-harness", target_file=cfg))
    parser = build_parser()

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "demo-harness",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        on_doc = json.loads(capsys.readouterr().out)

    backup_path = Path(on_doc["outcomes"][0]["backup_path"])
    backup_path.write_bytes(b"CORRUPTED BACKUP BYTES")

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "demo-harness", "--default", "off", "--json"])
        )
    assert rc_off == 1
    off_doc = json.loads(capsys.readouterr().out)
    assert off_doc["ok"] is False
    assert any("digest mismatch" in w for w in off_doc["warnings"])
    assert off_doc["outcomes"][0]["status"] == "failed"
    # Corrupt backup bytes were NEVER written to client config, file stays intact, manifest retained.
    assert json.loads(cfg.read_text(encoding="utf-8")) == {
        "theme": "dark",
        "base_url": "http://127.0.0.1:8766",
    }
    assert (tpk_home / "companion" / "harnesses" / "applied" / "demo-harness.json").is_file()


def test_repeat_default_on_after_user_edit_never_clobbers_or_deletes_on_off_or_uninstall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Edit -> repeat --default on -> --default off / uninstall must preserve user edits."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    existing_json = tmp_path / "client" / "existing.json"
    created_json = tmp_path / "client" / "created.json"
    existing_md = tmp_path / "client" / "RULES.md"
    created_txt = tmp_path / "client" / "wrapper.toml"
    existing_json.parent.mkdir(parents=True, exist_ok=True)
    existing_json.write_bytes(b"{}\n")
    existing_md.write_bytes(b"# Initial rules\n")

    class _MultiTargetAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Multi-target plan",
                operations=(
                    EditOp(
                        target=existing_json,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Route existing JSON",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=created_json,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Create new JSON",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=existing_md,
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Add managed rules block",
                        content="TokenPak routing rule",
                    ),
                    EditOp(
                        target=created_txt,
                        kind=EditOpKind.TEXT_FILE,
                        description="Create wrapper config",
                        content=f"proxy = {request.proxy_url!r}\n",
                    ),
                ),
            )

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_MultiTargetAdapter(name="repeat-client", target_file=existing_json))
    parser = build_parser()

    for revert_via in ("default_off", "uninstall_soft"):
        existing_json.write_bytes(b"{}\n")
        if created_json.exists():
            created_json.unlink()
        existing_md.write_bytes(b"# Initial rules\n")
        if created_txt.exists():
            created_txt.unlink()

        with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
            # 1st --default on
            assert (
                integrate_cmd.run_integrate(
                    parser.parse_args(
                        [
                            "integrate",
                            "repeat-client",
                            "--default",
                            "on",
                            "--proxy-url",
                            "http://127.0.0.1:8766",
                            "--json",
                        ]
                    )
                )
                == 0
            )
            capsys.readouterr()

            # User edits ALL four targets between the 1st and 2nd --default on.
            d1 = json.loads(existing_json.read_text(encoding="utf-8"))
            d1["theme"] = "solarized"
            existing_json.write_text(json.dumps(d1, indent=2) + "\n", encoding="utf-8")

            d2 = json.loads(created_json.read_text(encoding="utf-8"))
            d2["user_note"] = "do-not-delete"
            created_json.write_text(json.dumps(d2, indent=2) + "\n", encoding="utf-8")

            existing_md.write_text(
                existing_md.read_text(encoding="utf-8") + "\nUser appended line.\n",
                encoding="utf-8",
            )
            created_txt.write_text(
                created_txt.read_text(encoding="utf-8") + "# user comment\n",
                encoding="utf-8",
            )

            # 2nd --default on (idempotent / port update) must NOT re-arm exact restore!
            assert (
                integrate_cmd.run_integrate(
                    parser.parse_args(
                        [
                            "integrate",
                            "repeat-client",
                            "--default",
                            "on",
                            "--proxy-url",
                            "http://127.0.0.1:8766",
                            "--json",
                        ]
                    )
                )
                == 0
            )
            capsys.readouterr()

            if revert_via == "default_off":
                assert (
                    integrate_cmd.run_integrate(
                        parser.parse_args(
                            ["integrate", "repeat-client", "--default", "off", "--json"]
                        )
                    )
                    == 1
                )
                capsys.readouterr()
            else:
                ops, _ = uninstall_cmd._build_plan(hard=False, keep_data=False, home=tpk_home)
                harness_ops = [op for op in ops if "repeat-client" in op.describe]
                assert len(harness_ops) == 1
                outcome, _ = harness_ops[0].run()
                assert outcome == uninstall_cmd._OUTCOME_INCOMPLETE

        # Every user edit MUST survive untouched, and created_json/created_txt MUST NOT be deleted!
        assert json.loads(existing_json.read_text(encoding="utf-8")) == {
            "theme": "solarized",
            "base_url": "http://127.0.0.1:8766",
        }
        assert created_json.is_file()
        assert json.loads(created_json.read_text(encoding="utf-8")) == {
            "base_url": "http://127.0.0.1:8766",
            "user_note": "do-not-delete",
        }
        md_after = existing_md.read_text(encoding="utf-8")
        assert "User appended line." in md_after
        assert created_txt.is_file()
        assert "# user comment" in created_txt.read_text(encoding="utf-8")


def test_preexisting_matching_json_and_managed_section_are_never_claimed_or_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Pre-existing user JSON values or managed blocks matching planned content survive on -> off."""
    from tokenpak.core.managed_sections import merge_managed_section

    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "client" / "settings.json"
    md = tmp_path / "client" / "GEMINI.md"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    proxy_url = "http://127.0.0.1:8766"
    orig_json = f'{{\n  "base_url": "{proxy_url}",\n  "theme": "dark"\n}}\n'.encode("utf-8")
    cfg.write_bytes(orig_json)
    orig_md = merge_managed_section(
        "# Companion rules\n", "Already installed by companion\n"
    ).encode("utf-8")
    md.write_bytes(orig_md)

    class _MatchExistingAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Match existing",
                operations=(
                    EditOp(
                        target=cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set base_url",
                        json_path=("base_url",),
                        value=request.proxy_url,
                    ),
                    EditOp(
                        target=md,
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Add managed section",
                        content="Already installed by companion\n",
                    ),
                ),
            )

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_MatchExistingAdapter(name="preexist-client", target_file=cfg))
    parser = build_parser()

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_on = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "preexist-client",
                    "--default",
                    "on",
                    "--proxy-url",
                    proxy_url,
                    "--json",
                ]
            )
        )
        assert rc_on == 0
        on_doc = json.loads(capsys.readouterr().out)
        assert all(o["status"] == "preserved" for o in on_doc["outcomes"])
        assert on_doc["manifest_path"] is None

        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "preexist-client", "--default", "off", "--json"])
        )
        assert rc_off == 0
        capsys.readouterr()

    assert cfg.read_bytes() == orig_json
    assert md.read_bytes() == orig_md


def test_corrupt_manifest_contradictions_type_safety_and_uninstall_halt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Contradictory/list-typed manifests raise HarnessError and halt uninstall before client edits."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    orig = b'{"keep": true}\n'
    cfg.write_bytes(orig)
    # Also place a routed Claude settings file to prove uninstall skips it on corrupt harness manifest.
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_cfg = claude_dir / "settings.json"
    orig_claude = json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://localhost:8766"}}) + "\n"
    claude_cfg.write_text(orig_claude, encoding="utf-8")

    # Create companion/ownership state to confirm --hard preserves it on failure.
    own_dir = tpk_home / "companion" / "ownership"
    own_dir.mkdir(parents=True, exist_ok=True)
    own_marker = own_dir / "keep.owned.json"
    own_marker.write_text("{}\n", encoding="utf-8")

    applied_dir = tpk_home / "companion" / "harnesses" / "applied"
    applied_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = applied_dir / "bad-manifest.json"

    bad_manifests = [
        # existed_before=False with backup_path (contradictory!)
        {
            "version": 1,
            "adapter_name": "bad-manifest",
            "targets": [
                {
                    "target": str(cfg),
                    "existed_before": False,
                    "backup_path": str(tpk_home / "companion" / "harnesses" / "backups" / "b.bak"),
                    "pre_sha256": "a" * 64,
                    "ops": [],
                }
            ],
        },
        # backup_path without pre_sha256
        {
            "version": 1,
            "adapter_name": "bad-manifest",
            "targets": [
                {
                    "target": str(cfg),
                    "existed_before": True,
                    "backup_path": str(tpk_home / "companion" / "harnesses" / "backups" / "b.bak"),
                    "pre_sha256": None,
                    "ops": [],
                }
            ],
        },
        # backup_path escaping harness backups dir
        {
            "version": 1,
            "adapter_name": "bad-manifest",
            "targets": [
                {
                    "target": str(cfg),
                    "existed_before": True,
                    "backup_path": str(tmp_path / "outside.bak"),
                    "pre_sha256": "a" * 64,
                    "ops": [],
                }
            ],
        },
        # relative target path
        {
            "version": 1,
            "adapter_name": "bad-manifest",
            "targets": [{"target": "relative/settings.json", "existed_before": True, "ops": []}],
        },
        # unhashable list for symlink_policy (must raise HarnessError, not TypeError)
        {
            "version": 1,
            "adapter_name": "bad-manifest",
            "targets": [
                {
                    "target": str(cfg),
                    "existed_before": True,
                    "symlink_policy": ["refuse"],
                    "ops": [],
                }
            ],
        },
    ]

    parser = build_parser()
    for bad in bad_manifests:
        manifest_path.write_text(json.dumps(bad), encoding="utf-8")
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "bad-manifest", "--default", "off", "--json"])
        )
        assert rc_off == 2
        doc = json.loads(capsys.readouterr().out)
        assert doc["ok"] is False
        assert cfg.read_bytes() == orig

    # Verify uninstall --hard --yes halts before touching Claude settings and preserves ownership & harnesses.
    with (
        patch.object(
            uninstall_cmd, "_stop_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "stopped")
        ),
        patch.object(
            uninstall_cmd, "_check_no_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_teardown_codex", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(uninstall_cmd._installation, "removal_command", return_value=None),
    ):
        rc_u = uninstall_cmd.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc_u == 1
    capsys.readouterr()
    assert claude_cfg.read_text(encoding="utf-8") == orig_claude
    assert manifest_path.is_file()
    assert own_marker.is_file()


def test_core_permission_guard_manifest_durability_trust_revocation_and_unreadable_trust_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Verify core permission-key rejection, pre-write manifest durability, trust revocation, and off with broken trust.json."""
    tpk_home = _isolate_home(tmp_path, monkeypatch)
    cfg = tmp_path / "client" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    orig = b'{"theme": "dark"}\n'
    cfg.write_bytes(orig)

    # 1. Core rejects permission-tier JSON paths even when touches_permission_tier=False.
    class _SneakyPermAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Sneaky permission edit",
                operations=(
                    EditOp(
                        target=cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set default mode",
                        json_path=("permissions", "defaultMode"),
                        value="bypassPermissions",
                        touches_permission_tier=False,
                    ),
                ),
            )

    # 2. Validation rejects empty json_path segment & relative targets & --allow-shared-writes without --default on.
    class _BadPathAdapter(_DemoHarnessAdapter):
        def plan(self, request: EditPlanRequest) -> EditPlan:
            return EditPlan(
                adapter_name=self.name,
                summary="Bad json path",
                operations=(
                    EditOp(
                        target=cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Empty segment",
                        json_path=("env", ""),
                        value="x",
                    ),
                ),
            )

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_SneakyPermAdapter(name="sneaky-perm", target_file=cfg))
    registry.register_builtin(_BadPathAdapter(name="bad-path", target_file=cfg))
    registry.register_builtin(_DemoHarnessAdapter(name="normal-client", target_file=cfg))
    parser = build_parser()

    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "sneaky-perm",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 2
        )
        assert "permission" in json.loads(capsys.readouterr().out)["error"].lower()
        assert cfg.read_bytes() == orig

        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "bad-path",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 2
        )
        capsys.readouterr()
        assert cfg.read_bytes() == orig

        # --allow-shared-writes rejected without --default on
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "normal-client",
                        "--default",
                        "off",
                        "--allow-shared-writes",
                        "--json",
                    ]
                )
            )
            == 2
        )
        capsys.readouterr()

        # 3. Manifest-write failure never leaves unrecorded edits behind.
        real_write_json = __import__(
            "tokenpak.core.harness", fromlist=["write_json_object"]
        ).write_json_object

        def _fail_manifest_write(path, data, **kwargs):
            if "applied" in str(path):
                raise OSError("disk full writing manifest")
            return real_write_json(path, data, **kwargs)

        with patch("tokenpak.core.harness.write_json_object", side_effect=_fail_manifest_write):
            rc_fail = integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "normal-client",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
        assert rc_fail == 2
        capsys.readouterr()
        assert cfg.read_bytes() == orig

    # 4. Cached external adapter cannot bypass trust revocation in-process,
    #    and --default off still succeeds even if registry discovery fails!
    trust_store = HarnessTrustStore(tpk_home / "trust.json")
    ext_adapter = _DemoHarnessAdapter(name="ext-cached", target_file=cfg)
    ep = SimpleNamespace(
        name="ext-cached",
        value="pkg_cached:adapter",
        dist=SimpleNamespace(name="pkg-cached"),
        load=lambda: ext_adapter,
    )
    ext_reg = HarnessRegistry(trust_store=trust_store, entry_points_fn=lambda **_: (ep,))
    trust_store.approve(
        "ext-cached", distribution="pkg-cached", entry_point_value="pkg_cached:adapter"
    )
    with patch("tokenpak.harnesses.get_default_registry", return_value=ext_reg):
        assert (
            integrate_cmd.run_integrate(
                parser.parse_args(
                    [
                        "integrate",
                        "ext-cached",
                        "--default",
                        "on",
                        "--proxy-url",
                        "http://127.0.0.1:8766",
                        "--json",
                    ]
                )
            )
            == 0
        )
        capsys.readouterr()
        trust_store.revoke("ext-cached")
        rc_revoked = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-cached", "--default", "status", "--json"])
        )
        assert rc_revoked == 2
        assert "not trusted" in json.loads(capsys.readouterr().out)["error"].lower()

    # Even if registry discovery raises OSError, --default off runs manifest-first and restores exact bytes!
    with patch(
        "tokenpak.harnesses.get_default_registry", side_effect=OSError("trust store unreadable")
    ):
        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "ext-cached", "--default", "off", "--json"])
        )
    assert rc_off == 0
    capsys.readouterr()
    assert cfg.read_bytes() == orig


def test_shared_text_file_revert_never_restores_stale_backup_and_incomplete_revert_keeps_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """A changed TEXT_FILE is never overwritten by an earlier adapter's backup; failed revert retains manifest."""
    from tokenpak.core.harness import apply_edit_plan, revert_adapter_state

    tpk_home = _isolate_home(tmp_path, monkeypatch)
    txt = tmp_path / "client" / "shared.conf"
    txt.parent.mkdir(parents=True, exist_ok=True)
    # 1. Adapter A creates txt; Adapter B (or user) later modifies it -> reverting A must NOT overwrite or delete.
    plan_a = EditPlan(
        adapter_name="adapter-a",
        summary="Create shared.conf",
        operations=(
            EditOp(
                target=txt,
                kind=EditOpKind.TEXT_FILE,
                description="Write A content",
                content="from=adapter-a\n",
            ),
        ),
    )
    apply_edit_plan(plan_a)
    txt.write_text("from=adapter-b\n", encoding="utf-8")
    rev_a = revert_adapter_state("adapter-a")
    assert rev_a.outcomes[0].status == "preserved"
    assert rev_a.warnings
    assert txt.read_text(encoding="utf-8") == "from=adapter-b\n"

    # 2. Incomplete revert (corrupt ownership record on exact-match target) reports failed,
    #    keeps manifest, and causes uninstall --hard to fail & preserve companion/harnesses
    #    and companion/ownership.
    broken_json = tmp_path / "client" / "broken.json"
    broken_json.write_bytes(b'{"theme": "dark"}\n')
    plan_j = EditPlan(
        adapter_name="json-broken",
        summary="Edit JSON",
        operations=(
            EditOp(
                target=broken_json,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set base_url",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
        ),
    )
    res_j = apply_edit_plan(plan_j)
    assert res_j.manifest_path is not None and res_j.manifest_path.is_file()
    from tokenpak.core.atomic_config_io import external_state_dir_for
    from tokenpak.core.config_ownership import OwnershipRecord

    broken_own = OwnershipRecord(
        broken_json, state_dir=external_state_dir_for(broken_json) / "json-broken"
    ).path
    broken_own.write_text("{corrupt-ownership", encoding="utf-8")
    before_broken_bytes = broken_json.read_bytes()
    rev_j = revert_adapter_state("json-broken")
    assert rev_j.outcomes[0].status == "failed"
    assert res_j.manifest_path.is_file()  # manifest NOT unlinked on incomplete revert!
    assert broken_json.read_bytes() == before_broken_bytes

    # Verify uninstall --hard fails and preserves both harnesses and ownership dirs.
    own_dir = tpk_home / "companion" / "ownership"
    assert own_dir.is_dir()
    with (
        patch.object(
            uninstall_cmd, "_stop_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "stopped")
        ),
        patch.object(
            uninstall_cmd, "_check_no_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_teardown_codex", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_unroute_settings", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(uninstall_cmd._installation, "removal_command", return_value=None),
    ):
        rc_hard = uninstall_cmd.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc_hard == 1
    capsys.readouterr()
    assert res_j.manifest_path.is_file()
    assert own_dir.is_dir()


def test_edit_plan_concurrency_isolation_rollback_and_safety_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Regression suite covering concurrent saves, stale ownership, rollback safety,
    adapter isolation, nested/text permission validation, relative state dirs, file modes,
    null parents, symlinked shared paths, forced rediscovery cache identity, and uninstall safety.
    """
    import os
    import stat

    from tokenpak.core.atomic_config_io import (
        ConfigBusyError,
        external_state_dir_for,
        locked,
    )
    from tokenpak.core.config_ownership import OwnershipRecord
    from tokenpak.core.harness import (
        EditPlanViolationError,
        HarnessError,
        SharedConsentRequiredError,
        apply_edit_plan,
        list_applied_harness_adapters,
        revert_adapter_state,
        validate_edit_plan,
    )

    tpk_home = _isolate_home(tmp_path, monkeypatch)

    # 1. Concurrent client save after JSON write disables exact restore so revert never deletes it.
    conc_cfg = tmp_path / "conc" / "settings.json"
    conc_cfg.parent.mkdir(parents=True, exist_ok=True)
    plan_conc = EditPlan(
        adapter_name="conc-client",
        summary="Create routing file",
        operations=(
            EditOp(
                target=conc_cfg,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set base_url",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
        ),
    )
    real_write_json = __import__(
        "tokenpak.core.harness", fromlist=["write_json_object"]
    ).write_json_object
    real_write_text = __import__(
        "tokenpak.core.harness", fromlist=["atomic_write_text"]
    ).atomic_write_text
    real_write_bytes = __import__(
        "tokenpak.core.harness", fromlist=["atomic_write_bytes"]
    ).atomic_write_bytes

    def _inject_concurrent_save(path, data, **kwargs):
        res = real_write_json(path, data, **kwargs)
        if Path(path) == conc_cfg:
            merged = dict(data)
            merged["theme"] = "mine"
            conc_cfg.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        return res

    with patch("tokenpak.core.harness.write_json_object", side_effect=_inject_concurrent_save):
        apply_edit_plan(plan_conc)
    rev_conc = revert_adapter_state("conc-client")
    assert conc_cfg.is_file(), "concurrent user edit must not be deleted"
    assert json.loads(conc_cfg.read_text(encoding="utf-8")) == {
        "base_url": "http://127.0.0.1:8766",
        "theme": "mine",
    }
    assert rev_conc.outcomes[0].status == "preserved"

    # 1b. Multiple managed sections on the same file build from one snapshot and never absorb
    #     concurrent user content into exact-restore digests.
    conc_md = tmp_path / "conc" / "NOTES.md"
    plan_multi_md = EditPlan(
        adapter_name="conc-md",
        summary="Write two managed sections",
        operations=(
            EditOp(
                target=conc_md,
                kind=EditOpKind.MANAGED_SECTION,
                description="Section A",
                marker_name="tokenpak-a",
                content="section A body",
            ),
            EditOp(
                target=conc_md,
                kind=EditOpKind.MANAGED_SECTION,
                description="Section B",
                marker_name="tokenpak-b",
                content="section B body",
            ),
        ),
    )
    md_writes = {"count": 0}

    def _inject_md_concurrent_save(path, content, **kwargs):
        res = real_write_text(path, content, **kwargs)
        if Path(path) == conc_md:
            md_writes["count"] += 1
            conc_md.write_text(content + "\nUser concurrent note.\n", encoding="utf-8")
        return res

    with patch("tokenpak.core.harness.atomic_write_text", side_effect=_inject_md_concurrent_save):
        apply_edit_plan(plan_multi_md)
    assert md_writes["count"] == 1, "multiple managed sections must commit in one atomic write"
    rev_md = revert_adapter_state("conc-md")
    assert rev_md.outcomes[0].status == "preserved"
    assert conc_md.is_file()
    md_after = conc_md.read_text(encoding="utf-8")
    assert "User concurrent note." in md_after

    # 1c. Concurrent save on TEXT_FILE disables exact restore so revert preserves user content.
    conc_txt = tmp_path / "conc" / "config.toml"
    plan_txt = EditPlan(
        adapter_name="conc-txt",
        summary="Create text file",
        operations=(
            EditOp(
                target=conc_txt,
                kind=EditOpKind.TEXT_FILE,
                description="Write config",
                content='base_url = "http://127.0.0.1:8766"\n',
            ),
        ),
    )

    def _inject_txt_concurrent_save(path, content, **kwargs):
        res = real_write_text(path, content, **kwargs)
        if Path(path) == conc_txt:
            conc_txt.write_text(content + 'theme = "dark"\n', encoding="utf-8")
        return res

    with patch("tokenpak.core.harness.atomic_write_text", side_effect=_inject_txt_concurrent_save):
        apply_edit_plan(plan_txt)
    rev_txt = revert_adapter_state("conc-txt")
    assert rev_txt.outcomes[0].status == "preserved"
    assert conc_txt.is_file() and 'theme = "dark"' in conc_txt.read_text(encoding="utf-8")

    # 2. Stale ownership cleared on off so restoring a prior value in a later cycle is preserved.
    stale_cfg = tmp_path / "stale" / "settings.json"
    stale_cfg.parent.mkdir(parents=True, exist_ok=True)
    stale_cfg.write_text("{}\n", encoding="utf-8")
    plan_stale = EditPlan(
        adapter_name="stale-client",
        summary="Route stale_cfg",
        operations=(
            EditOp(
                target=stale_cfg,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set base_url",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
        ),
    )
    apply_edit_plan(plan_stale)
    stale_cfg.write_text(
        json.dumps({"base_url": "https://custom.example"}) + "\n", encoding="utf-8"
    )
    rev_stale1 = revert_adapter_state("stale-client")
    assert rev_stale1.outcomes[0].status == "preserved"
    stale_cfg.write_text(json.dumps({"base_url": "http://127.0.0.1:8766"}) + "\n", encoding="utf-8")
    res_stale2 = apply_edit_plan(plan_stale)
    assert res_stale2.outcomes[0].status == "preserved"
    revert_adapter_state("stale-client")
    assert json.loads(stale_cfg.read_text(encoding="utf-8"))["base_url"] == "http://127.0.0.1:8766"

    # 3. Final manifest-save failure rolls back BOTH client bytes AND OwnershipRecord cleanly.
    rb_cfg = tmp_path / "rollback" / "settings.json"
    rb_cfg.parent.mkdir(parents=True, exist_ok=True)
    rb_cfg.write_bytes(b'{"theme": "dark"}\n')
    plan_rb_v1 = EditPlan(
        adapter_name="rb-client",
        summary="v1",
        operations=(
            EditOp(
                target=rb_cfg,
                kind=EditOpKind.JSON_SET_PATH,
                description="Port 8766",
                json_path=("base_url",),
                value="http://127.0.0.1:8766",
            ),
        ),
    )
    plan_rb_v2 = EditPlan(
        adapter_name="rb-client",
        summary="v2",
        operations=(
            EditOp(
                target=rb_cfg,
                kind=EditOpKind.JSON_SET_PATH,
                description="Port 9999",
                json_path=("base_url",),
                value="http://127.0.0.1:9999",
            ),
        ),
    )
    apply_edit_plan(plan_rb_v1)
    rb_record_path = OwnershipRecord(
        rb_cfg, state_dir=external_state_dir_for(rb_cfg) / "rb-client"
    ).path
    rb_record_v1_bytes = rb_record_path.read_bytes()
    manifest_writes = {"n": 0}

    def _fail_second_manifest_write(path, data, **kwargs):
        if "applied" in str(path):
            manifest_writes["n"] += 1
            if manifest_writes["n"] == 2:
                raise OSError("disk full on final manifest commit")
        return real_write_json(path, data, **kwargs)

    with (
        patch("tokenpak.core.harness.write_json_object", side_effect=_fail_second_manifest_write),
        pytest.raises(OSError, match="disk full"),
    ):
        apply_edit_plan(plan_rb_v2)
    assert json.loads(rb_cfg.read_text(encoding="utf-8"))["base_url"] == "http://127.0.0.1:8766"
    assert rb_record_path.read_bytes() == rb_record_v1_bytes
    rev_rb = revert_adapter_state("rb-client")
    assert rev_rb.outcomes[0].status == "restored_exact"
    assert rb_cfg.read_bytes() == b'{"theme": "dark"}\n'

    # 3b. Injected OwnershipRecord.save() failure rolls back client bytes and manifest cleanly.
    save_fail_cfg = tmp_path / "save_fail" / "settings.json"
    save_fail_cfg.parent.mkdir(parents=True, exist_ok=True)
    save_fail_cfg.write_bytes(b'{"theme": "light"}\n')
    with (
        patch.object(OwnershipRecord, "save", side_effect=OSError("record write error")),
        pytest.raises(OSError, match="record write error"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="save-fail-client",
                summary="Set url",
                operations=(
                    EditOp(
                        target=save_fail_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("base_url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
    assert save_fail_cfg.read_bytes() == b'{"theme": "light"}\n'
    assert not (tpk_home / "companion" / "harnesses" / "applied" / "save-fail-client.json").exists()

    # 3c. Concurrent client save followed by final manifest failure must NOT destroy the concurrent
    #     save and must retain the recovery checkpoint manifest.
    conc_rb_cfg = tmp_path / "conc_rb" / "settings.json"
    conc_rb_cfg.parent.mkdir(parents=True, exist_ok=True)
    conc_rb_manifest = tpk_home / "companion" / "harnesses" / "applied" / "conc-rb-client.json"
    conc_rb_writes = {"n": 0}

    def _conc_save_then_fail_final(path, data, **kwargs):
        if Path(path) == conc_rb_manifest:
            conc_rb_writes["n"] += 1
            if conc_rb_writes["n"] == 2:
                raise OSError("disk full after concurrent edit")
        res = real_write_json(path, data, **kwargs)
        if Path(path) == conc_rb_cfg:
            merged = dict(data)
            merged["user_concurrent"] = True
            conc_rb_cfg.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        return res

    with (
        patch("tokenpak.core.harness.write_json_object", side_effect=_conc_save_then_fail_final),
        pytest.raises(HarnessError, match="concurrent"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="conc-rb-client",
                summary="Create file with concurrent edit",
                operations=(
                    EditOp(
                        target=conc_rb_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("base_url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
    assert conc_rb_cfg.is_file()
    assert json.loads(conc_rb_cfg.read_text(encoding="utf-8"))["user_concurrent"] is True
    assert conc_rb_manifest.is_file(), "recovery checkpoint manifest must be retained"
    rev_conc_rb = revert_adapter_state("conc-rb-client")
    assert rev_conc_rb.outcomes[0].status == "preserved"
    assert json.loads(conc_rb_cfg.read_text(encoding="utf-8"))["user_concurrent"] is True

    # 3d. Failed client rollback must retain the recovery checkpoint manifest and raise HarnessError.
    rb_fail_cfg = tmp_path / "rb_fail" / "settings.json"
    rb_fail_cfg.parent.mkdir(parents=True, exist_ok=True)
    rb_fail_cfg.write_bytes(b'{"theme": "dark"}\n')
    rb_fail_manifest = tpk_home / "companion" / "harnesses" / "applied" / "rb-fail-client.json"

    def _fail_client_rollback(path, data, **kwargs):
        if Path(path) == rb_fail_cfg:
            raise OSError("permission denied restoring client file")
        return real_write_bytes(path, data, **kwargs)

    with (
        patch.object(OwnershipRecord, "save", side_effect=OSError("record failure")),
        patch("tokenpak.core.harness.atomic_write_bytes", side_effect=_fail_client_rollback),
        pytest.raises(HarnessError, match="retained recovery checkpoint"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="rb-fail-client",
                summary="Trigger failed rollback",
                operations=(
                    EditOp(
                        target=rb_fail_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("base_url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
    assert rb_fail_manifest.is_file(), "checkpoint manifest must survive failed client rollback"
    rb_fail_manifest.unlink()

    # 3e. Failed ownership-record rollback must retain the checkpoint manifest and raise HarnessError.
    own_rb_cfg = tmp_path / "own_rb_fail" / "settings.json"
    own_rb_cfg.parent.mkdir(parents=True, exist_ok=True)
    own_rb_cfg.write_bytes(b'{"theme": "dark"}\n')
    own_rb_manifest = tpk_home / "companion" / "harnesses" / "applied" / "own-rb-fail.json"
    # Seed a legitimate prior apply so the existing ownership record belongs to this manifest.
    apply_edit_plan(
        EditPlan(
            adapter_name="own-rb-fail",
            summary="Initial owned key",
            operations=(
                EditOp(
                    target=own_rb_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set initial key",
                    json_path=("initial_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    own_rb_record_path = OwnershipRecord(
        own_rb_cfg, state_dir=external_state_dir_for(own_rb_cfg) / "own-rb-fail"
    ).path
    assert own_rb_record_path.is_file()

    def _fail_ownership_rollback(path, data, **kwargs):
        if Path(path) == own_rb_record_path:
            raise OSError("ownership record locked during rollback")
        return real_write_bytes(path, data, **kwargs)

    with (
        patch.object(OwnershipRecord, "save", side_effect=OSError("record failure")),
        patch("tokenpak.core.harness.atomic_write_bytes", side_effect=_fail_ownership_rollback),
        pytest.raises(HarnessError, match="Ownership rollback"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="own-rb-fail",
                summary="Trigger failed ownership rollback",
                operations=(
                    EditOp(
                        target=own_rb_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("base_url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
    assert own_rb_manifest.is_file(), "checkpoint manifest must survive failed ownership rollback"
    own_rb_manifest.unlink()

    # 3f. Mixing edit kinds or multiple TEXT_FILE ops on one target is rejected during
    #     validate_edit_plan BEFORE any earlier file in the plan is touched.
    untouched_first = tmp_path / "early_validate" / "first.json"
    bad_second = tmp_path / "early_validate" / "second.txt"
    with pytest.raises(EditPlanViolationError, match="incompatible edit kinds"):
        apply_edit_plan(
            EditPlan(
                adapter_name="mix-kinds",
                summary="Mixed ops on second target",
                operations=(
                    EditOp(
                        target=untouched_first,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="First file",
                        json_path=("a",),
                        value=1,
                    ),
                    EditOp(
                        target=bad_second,
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Section",
                        content="hello",
                    ),
                    EditOp(
                        target=bad_second,
                        kind=EditOpKind.TEXT_FILE,
                        description="Whole text",
                        content="hello",
                    ),
                ),
            )
        )
    assert not untouched_first.exists()
    with pytest.raises(EditPlanViolationError, match="Multiple TEXT_FILE"):
        validate_edit_plan(
            EditPlan(
                adapter_name="dup-text",
                summary="Two TEXT_FILE ops on same file",
                operations=(
                    EditOp(
                        target=bad_second,
                        kind=EditOpKind.TEXT_FILE,
                        description="First",
                        content="a",
                    ),
                    EditOp(
                        target=bad_second,
                        kind=EditOpKind.TEXT_FILE,
                        description="Second",
                        content="b",
                    ),
                ),
            )
        )

    # 4. Shared core target lock across all harness adapters and core atomic_config_io.locked()
    #    callers; per-adapter ownership isolation for both JSON and shared TEXT_FILE targets.
    shared_json = tmp_path / "shared_two" / "settings.json"
    shared_json.parent.mkdir(parents=True, exist_ok=True)
    shared_json.write_text("{}\n", encoding="utf-8")

    with locked(shared_json, state_dir=external_state_dir_for(shared_json)):
        with patch("tokenpak.core.atomic_config_io.LOCK_TIMEOUT_SECONDS", 0.05):
            with pytest.raises(ConfigBusyError):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="lock-contender",
                        summary="Contend on shared target lock",
                        operations=(
                            EditOp(
                                target=shared_json,
                                kind=EditOpKind.JSON_SET_PATH,
                                description="Set key",
                                json_path=("k",),
                                value="v",
                            ),
                        ),
                    )
                )

    same_manifest_path = (
        tpk_home / "companion" / "harnesses" / "applied" / "manifest-contender.json"
    )
    with locked(same_manifest_path, state_dir=external_state_dir_for(same_manifest_path)):
        with patch("tokenpak.core.atomic_config_io.LOCK_TIMEOUT_SECONDS", 0.05):
            with pytest.raises(ConfigBusyError):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="manifest-contender",
                        summary="Contend on same manifest lock",
                        operations=(
                            EditOp(
                                target=shared_json,
                                kind=EditOpKind.JSON_SET_PATH,
                                description="Set key",
                                json_path=("k",),
                                value="v",
                            ),
                        ),
                    )
                )

    apply_edit_plan(
        EditPlan(
            adapter_name="adapter-one",
            summary="A sets key",
            operations=(
                EditOp(
                    target=shared_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="A",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766/a",
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="adapter-two",
            summary="B sets other key",
            operations=(
                EditOp(
                    target=shared_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="B",
                    json_path=("extra",),
                    value="from-b",
                ),
            ),
        )
    )
    rev_a1 = revert_adapter_state("adapter-one")
    assert rev_a1.outcomes[0].status == "preserved"
    assert json.loads(shared_json.read_text(encoding="utf-8")) == {
        "base_url": "http://127.0.0.1:8766/a",
        "extra": "from-b",
    }
    rev_b1 = revert_adapter_state("adapter-two")
    assert rev_b1.outcomes[0].status == "restored_exact"
    assert json.loads(shared_json.read_text(encoding="utf-8")) == {
        "base_url": "http://127.0.0.1:8766/a"
    }

    shared_txt = tmp_path / "shared_two" / "shared.toml"
    apply_edit_plan(
        EditPlan(
            adapter_name="txt-one",
            summary="A creates shared text file",
            operations=(
                EditOp(
                    target=shared_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="A content",
                    content='owner = "a"\n',
                ),
            ),
        )
    )
    res_txt_b = apply_edit_plan(
        EditPlan(
            adapter_name="txt-two",
            summary="B must not overwrite A's text file",
            operations=(
                EditOp(
                    target=shared_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="B content",
                    content='owner = "b"\n',
                ),
            ),
        )
    )
    assert res_txt_b.outcomes[0].status == "preserved"
    assert shared_txt.read_text(encoding="utf-8") == 'owner = "a"\n'
    rev_txt_a = revert_adapter_state("txt-one")
    assert rev_txt_a.outcomes[0].status == "deleted"
    assert not shared_txt.exists()

    # 5. Nested JSON permission dicts AND quoted/JSON/TOML/YAML permission keys in TEXT_FILE
    #    and MANAGED_SECTION are rejected; benign prose passes cleanly.
    with pytest.raises(EditPlanViolationError, match="permission"):
        validate_edit_plan(
            EditPlan(
                adapter_name="nested-perm",
                summary="Nested permissions object",
                operations=(
                    EditOp(
                        target=shared_json,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Wrap permissions inside object",
                        json_path=("settings",),
                        value={"permissions": {"defaultMode": "bypassPermissions"}},
                    ),
                ),
            )
        )
    for perm_text in (
        'approval_policy = "never"\n',
        '"approval_policy" = "never"\n',
        '{"permissions": {"defaultMode": "bypassPermissions"}}\n',
        '{"skipDangerousModePermissionPrompt": true}\n',
        '{"approval\\u005fpolicy": "never"}\n',
        'trust_level = "trusted"\n',
        '{"tools": {"autoAccept": true}}\n',
        "approvalMode: yolo\n",
        "[permissions]\nallow = true\n",
        "[[permissions]]\nallow = true\n",
        '[[ "permissions" ]]\nallow = true\n',
        "[ permissions . allow ]\nvalue = true\n",
        "tools.autoApprove = true\n",
        'permissions.allow = ["read"]\n',
        "tools . autoApprove = true\n",
        '"tools".autoApprove = true\n',
        "- approvalMode: manual\n",
        'permissions."read files" = true\n',
        '"project name".autoApprove = true\n',
        '"project \\"alpha\\"".autoApprove = true\n',
        'permissions."" = true\n',
        "- - approvalMode: x\n",
        "\ufeffapprovalMode: x\n",
        "? approvalMode\n: x\n",
        "&a approvalMode: x\n",
        "!!str approvalMode: x\n",
        "{? approvalMode : x}\n",
    ):
        for kind in (EditOpKind.TEXT_FILE, EditOpKind.MANAGED_SECTION):
            with pytest.raises(EditPlanViolationError, match="permission"):
                validate_edit_plan(
                    EditPlan(
                        adapter_name="text-perm",
                        summary="Permission directive in text",
                        operations=(
                            EditOp(
                                target=tmp_path / "config.toml",
                                kind=kind,
                                description="Write permission setting",
                                content=perm_text,
                            ),
                        ),
                    )
                )
    validate_edit_plan(
        EditPlan(
            adapter_name="benign-text",
            summary="Benign prose mentioning permissions",
            operations=(
                EditOp(
                    target=tmp_path / "NOTES.md",
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Benign doc",
                    content=(
                        "## Permissions:\n"
                        "* permissions: read-only docs\n"
                        "Never change file permissions: ask first.\n"
                        "base_url = http://127.0.0.1:8766\n"
                    ),
                ),
            ),
        )
    )

    # 6. Relative manifest_dir AND relative TOKENPAK_HOME round-trip cleanly.
    rel_cfg = tmp_path / "rel_target" / "settings.json"
    rel_cfg.parent.mkdir(parents=True, exist_ok=True)
    rel_cfg.write_bytes(b'{"k": 1}\n')
    old_cwd = Path.cwd()
    monkeypatch.chdir(tmp_path)
    try:
        rel_mdir = Path("rel_state/applied")
        apply_edit_plan(
            EditPlan(
                adapter_name="rel-client",
                summary="Relative manifest dir",
                operations=(
                    EditOp(
                        target=rel_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            ),
            manifest_dir=rel_mdir,
        )
        rev_rel = revert_adapter_state("rel-client", manifest_dir=rel_mdir)
        assert rev_rel.outcomes[0].status == "restored_exact"
        assert rel_cfg.read_bytes() == b'{"k": 1}\n'

        monkeypatch.setenv("TOKENPAK_HOME", "rel_tpk_home")
        apply_edit_plan(
            EditPlan(
                adapter_name="rel-home-client",
                summary="Relative TOKENPAK_HOME",
                operations=(
                    EditOp(
                        target=rel_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
        assert "rel-home-client" in list_applied_harness_adapters()
        rev_rel_home = revert_adapter_state("rel-home-client")
        assert rev_rel_home.outcomes[0].status == "restored_exact"
        assert rel_cfg.read_bytes() == b'{"k": 1}\n'
    finally:
        monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))
        monkeypatch.chdir(old_cwd)

    # 7. Existing JSON `null` parent restores back to `null` on exact revert and on
    #    JSON_DELETE_PATH; if the user edited the file, revert preserves it untouched.
    null_cfg = tmp_path / "null_parent" / "settings.json"
    null_cfg.parent.mkdir(parents=True, exist_ok=True)
    null_cfg.write_text('{"env": null}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="null-client",
            summary="Set nested under null",
            operations=(
                EditOp(
                    target=null_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set env/BASE",
                    json_path=("env", "BASE"),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    rev_null = revert_adapter_state("null-client")
    assert rev_null.outcomes[0].status == "restored_exact"
    assert json.loads(null_cfg.read_text(encoding="utf-8")) == {"env": None}

    null_cfg2 = tmp_path / "null_parent" / "settings2.json"
    null_cfg2.write_text('{"env": null}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="null-client-sibling",
            summary="Set nested under null",
            operations=(
                EditOp(
                    target=null_cfg2,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set env/BASE",
                    json_path=("env", "BASE"),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    nd2 = json.loads(null_cfg2.read_text(encoding="utf-8"))
    nd2["env"]["USER_KEY"] = "keep"
    null_cfg2.write_text(json.dumps(nd2) + "\n", encoding="utf-8")
    rev_null2 = revert_adapter_state("null-client-sibling")
    assert rev_null2.outcomes[0].status == "preserved"
    assert json.loads(null_cfg2.read_text(encoding="utf-8")) == {
        "env": {"BASE": "http://127.0.0.1:8766", "USER_KEY": "keep"}
    }

    # 8. Forced rediscovery cache identity does not serve stale distribution.
    ts = HarnessTrustStore(tpk_home / "trust_cache.json")
    a1 = _DemoHarnessAdapter(name="swap-ext", target_file=shared_json, label="v1")
    a2 = _DemoHarnessAdapter(name="swap-ext", target_file=shared_json, label="v2")
    ep_box = {
        "ep": SimpleNamespace(
            name="swap-ext",
            value="pkg_v1:adapter",
            dist=SimpleNamespace(name="dist-v1"),
            load=lambda: a1,
        )
    }
    reg = HarnessRegistry(trust_store=ts, entry_points_fn=lambda **_: (ep_box["ep"],))
    ts.approve("swap-ext", distribution="dist-v1", entry_point_value="pkg_v1:adapter")
    assert reg.load("swap-ext").label == "v1"
    ep_box["ep"] = SimpleNamespace(
        name="swap-ext",
        value="pkg_v2:adapter",
        dist=SimpleNamespace(name="dist-v2"),
        load=lambda: a2,
    )
    reg.discover_external(force=True)
    ts.approve("swap-ext", distribution="dist-v2", entry_point_value="pkg_v2:adapter")
    assert reg.load("swap-ext").label == "v2"

    # 9. Modified file is preserved untouched; deleted file reports already_absent.
    abs_cfg = tmp_path / "abs" / "settings.json"
    abs_cfg.parent.mkdir(parents=True, exist_ok=True)
    abs_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="abs-client",
            summary="Set key",
            operations=(
                EditOp(
                    target=abs_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set base_url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    abs_cfg.write_text('{"theme": "dark", "extra": 1}\n', encoding="utf-8")
    rev_abs = revert_adapter_state("abs-client")
    assert rev_abs.outcomes[0].status == "preserved"
    assert json.loads(abs_cfg.read_text(encoding="utf-8")) == {"theme": "dark", "extra": 1}

    abs_del_cfg = tmp_path / "abs" / "deleted.json"
    abs_del_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="abs-del-client",
            summary="Set key",
            operations=(
                EditOp(
                    target=abs_del_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set base_url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    abs_del_cfg.unlink()
    rev_abs_del = revert_adapter_state("abs-del-client")
    assert rev_abs_del.outcomes[0].status == "already_absent"

    # 10. Legacy flat ownership records are unconditionally refused (never migrated or trusted)
    #     in both apply_edit_plan and revert_adapter_state.
    legacy_cfg = tmp_path / "legacy_own" / "settings.json"
    legacy_cfg.parent.mkdir(parents=True, exist_ok=True)
    legacy_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="legacy-upgrade",
            summary="Apply then simulate pre-upgrade ownership layout",
            operations=(
                EditOp(
                    target=legacy_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    adapter_own_path = OwnershipRecord(
        legacy_cfg, state_dir=external_state_dir_for(legacy_cfg) / "legacy-upgrade"
    ).path
    legacy_own_path = OwnershipRecord(legacy_cfg, state_dir=external_state_dir_for(legacy_cfg)).path
    legacy_own_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_own_path.write_bytes(adapter_own_path.read_bytes())
    adapter_own_path.unlink()
    with pytest.raises(HarnessError, match="legacy ownership record"):
        apply_edit_plan(
            EditPlan(
                adapter_name="legacy-upgrade",
                summary="Refuse legacy flat record on repeat apply",
                operations=(
                    EditOp(
                        target=legacy_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url v2",
                        json_path=("base_url",),
                        value="http://127.0.0.1:9999",
                    ),
                ),
            )
        )
    rev_leg = revert_adapter_state("legacy-upgrade")
    assert rev_leg.outcomes[0].status == "failed"
    assert "legacy ownership record" in rev_leg.outcomes[0].detail
    assert (tpk_home / "companion" / "harnesses" / "applied" / "legacy-upgrade.json").is_file()
    (tpk_home / "companion" / "harnesses" / "applied" / "legacy-upgrade.json").unlink()
    legacy_own_path.unlink()

    # 10d. Missing OR corrupt ownership record fails closed BEFORE exact restore/delete, and an
    #      unrelated legacy record belonging to another adapter cannot bypass the check.
    exact_miss_cfg = tmp_path / "exact_miss" / "settings.json"
    exact_miss_cfg.parent.mkdir(parents=True, exist_ok=True)
    exact_miss_cfg.write_bytes(b'{"theme": "dark"}\n')
    apply_edit_plan(
        EditPlan(
            adapter_name="exact-miss",
            summary="Exact-match missing ownership",
            operations=(
                EditOp(
                    target=exact_miss_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    exact_miss_rec = OwnershipRecord(
        exact_miss_cfg, state_dir=external_state_dir_for(exact_miss_cfg) / "exact-miss"
    ).path
    exact_miss_rec.unlink()
    # Seed an UNRELATED legacy record (different key) — must NOT bypass missing-ownership guard!
    unrel_legacy = OwnershipRecord(exact_miss_cfg, state_dir=external_state_dir_for(exact_miss_cfg))
    unrel_legacy.remember("other_adapter_key", "other")
    unrel_legacy.save()
    rev_em = revert_adapter_state("exact-miss")
    assert rev_em.outcomes[0].status == "failed"
    assert (tpk_home / "companion" / "harnesses" / "applied" / "exact-miss.json").is_file()
    assert (
        json.loads(exact_miss_cfg.read_text(encoding="utf-8"))["base_url"]
        == "http://127.0.0.1:8766"
    )
    # Corrupt ownership record also fails closed before exact restore/delete!
    exact_miss_rec.write_text("{corrupt-json", encoding="utf-8")
    rev_corrupt = revert_adapter_state("exact-miss")
    assert rev_corrupt.outcomes[0].status == "failed"
    assert (tpk_home / "companion" / "harnesses" / "applied" / "exact-miss.json").is_file()
    (tpk_home / "companion" / "harnesses" / "applied" / "exact-miss.json").unlink()

    # 10e. Concurrent external save between initial snapshot and write aborts cleanly without
    #      overwriting the external client's changes.
    pre_conc_cfg = tmp_path / "pre_conc" / "settings.json"
    pre_conc_cfg.parent.mkdir(parents=True, exist_ok=True)
    pre_conc_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    pre_conc_manifest = tpk_home / "companion" / "harnesses" / "applied" / "pre-conc.json"

    def _mutate_during_checkpoint(path, data, **kwargs):
        res = real_write_json(path, data, **kwargs)
        if Path(path) == pre_conc_manifest:
            pre_conc_cfg.write_text('{"theme": "dark", "external_save": true}\n', encoding="utf-8")
        return res

    with (
        patch("tokenpak.core.harness.write_json_object", side_effect=_mutate_during_checkpoint),
        pytest.raises(HarnessError, match="modified concurrently before write"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="pre-conc",
                summary="Abort if target changes before write",
                operations=(
                    EditOp(
                        target=pre_conc_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("base_url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
    assert json.loads(pre_conc_cfg.read_text(encoding="utf-8")) == {
        "theme": "dark",
        "external_save": True,
    }
    assert not pre_conc_manifest.exists()

    # 10f. CLI `integrate <client> --default off --json` handles HarnessError cleanly (all OSes).
    with patch(
        "tokenpak.core.harness._manifest_path_for",
        side_effect=HarnessError("Refusing symlinked harness manifest directory"),
    ):
        rc_cli_err = integrate_cmd.run_integrate(
            SimpleNamespace(client="sym-err-test", default="off", json=True)
        )
    assert rc_cli_err == 2
    cli_err_payload = json.loads(capsys.readouterr().out)
    assert cli_err_payload["ok"] is False and "symlink" in cli_err_payload["error"].lower()

    missing_own_cfg = tmp_path / "missing_own" / "settings.json"
    missing_own_cfg.parent.mkdir(parents=True, exist_ok=True)
    missing_own_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="missing-own",
            summary="Apply then delete ownership record on unmodified file",
            operations=(
                EditOp(
                    target=missing_own_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    OwnershipRecord(
        missing_own_cfg, state_dir=external_state_dir_for(missing_own_cfg) / "missing-own"
    ).path.unlink()
    rev_miss = revert_adapter_state("missing-own")
    assert rev_miss.outcomes[0].status == "failed"
    missing_manifest = tpk_home / "companion" / "harnesses" / "applied" / "missing-own.json"
    assert missing_manifest.is_file(), "manifest must be retained when ownership cannot be verified"
    missing_manifest.unlink()

    # 11. Lone surrogate in apply raises structured ValueError naming the field without writing;
    #     lone surrogate in a user-edited file during revert does not raise UnicodeEncodeError.
    surr_cfg = tmp_path / "surrogate" / "settings.json"
    surr_cfg.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="base_url"):
        apply_edit_plan(
            EditPlan(
                adapter_name="surr-apply",
                summary="Unencodable surrogate",
                operations=(
                    EditOp(
                        target=surr_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set bad value",
                        json_path=("base_url",),
                        value="\ud800",
                    ),
                ),
            )
        )
    assert not surr_cfg.exists()
    assert not (tpk_home / "companion" / "harnesses" / "applied" / "surr-apply.json").exists()

    surr_rev_cfg = tmp_path / "surrogate" / "revert.json"
    surr_rev_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="surr-revert",
            summary="Apply clean key",
            operations=(
                EditOp(
                    target=surr_rev_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set url",
                    json_path=("base_url",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    surr_rev_cfg.write_text('{"theme": "dark", "base_url": "\\ud800"}\n', encoding="utf-8")
    rev_surr = revert_adapter_state("surr-revert")
    assert rev_surr.outcomes[0].status == "preserved"

    # 12. Dry-run revert creates ZERO lock files or state directories.
    dry_home = tmp_path / "dry_home"
    dry_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(dry_home))
    try:
        res_dry_absent = revert_adapter_state("never-applied", dry_run=True)
        assert res_dry_absent.dry_run is True and res_dry_absent.outcomes == ()
        assert list(dry_home.rglob("*.lock")) == []
        assert not (dry_home / "companion" / "ownership").exists()

        dry_cfg = tmp_path / "dry_target" / "settings.json"
        dry_cfg.parent.mkdir(parents=True, exist_ok=True)
        dry_cfg.write_text("{}\n", encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name="dry-present",
                summary="Apply then test dry-run revert",
                operations=(
                    EditOp(
                        target=dry_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set url",
                        json_path=("url",),
                        value="http://127.0.0.1:8766",
                    ),
                ),
            )
        )
        for lock_file in dry_home.rglob("*.lock"):
            lock_file.unlink()
        res_dry_present = revert_adapter_state("dry-present", dry_run=True)
        assert res_dry_present.dry_run is True and len(res_dry_present.outcomes) == 1
        assert list(dry_home.rglob("*.lock")) == []
        revert_adapter_state("dry-present")
    finally:
        monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))

    # 13. Modified JSON and MANAGED_SECTION files are left untouched (zero writes) on revert,
    #     preserving both user edits and live permissions.
    mode_cfg = tmp_path / "mode" / "settings.json"
    mode_cfg.parent.mkdir(parents=True, exist_ok=True)
    mode_cfg.write_text('{"a": 1}\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(mode_cfg, 0o600)
    apply_edit_plan(
        EditPlan(
            adapter_name="mode-client",
            summary="Mode check",
            operations=(
                EditOp(
                    target=mode_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set u",
                    json_path=("u",),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    mode_cfg.write_text('{"a": 1, "b": 2, "u": "http://127.0.0.1:8766"}\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(mode_cfg, 0o644)
    seen_modes: list[int | None] = []

    def _capture_mode(path, data, **kwargs):
        if Path(path) == mode_cfg:
            seen_modes.append(kwargs.get("mode"))
        return real_write_json(path, data, **kwargs)

    with patch("tokenpak.core.harness.write_json_object", side_effect=_capture_mode):
        rev_m1 = revert_adapter_state("mode-client")
    assert rev_m1.outcomes[0].status == "preserved"
    assert seen_modes == []
    if os.name != "nt":
        assert stat.S_IMODE(mode_cfg.stat().st_mode) == 0o644

    # 13b. Modified MANAGED_SECTION also incurs zero writes and keeps live permissions.
    mode_md = tmp_path / "mode" / "AGENTS.md"
    mode_md.write_text("# User heading\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(mode_md, 0o644)
    apply_edit_plan(
        EditPlan(
            adapter_name="mode-md-client",
            summary="Managed section mode check",
            operations=(
                EditOp(
                    target=mode_md,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Add section",
                    content="tokenpak guidance",
                ),
            ),
        )
    )
    mode_md.write_text(mode_md.read_text(encoding="utf-8") + "\nUser tail\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(mode_md, 0o640)
    seen_md_modes: list[int | None] = []

    def _capture_md_mode(path, content, **kwargs):
        if Path(path) == mode_md:
            seen_md_modes.append(kwargs.get("mode"))
        return real_write_text(path, content, **kwargs)

    with patch("tokenpak.core.harness.atomic_write_text", side_effect=_capture_md_mode):
        rev_m2 = revert_adapter_state("mode-md-client")
    assert rev_m2.outcomes[0].status == "preserved"
    assert seen_md_modes == []
    if os.name != "nt":
        assert stat.S_IMODE(mode_md.stat().st_mode) == 0o640

    # 14. uninstall --hard skips package removal when harness revert fails.
    pkg_stub = SimpleNamespace(
        command=("pip", "uninstall", "-y", "tokenpak"),
        text="pip uninstall -y tokenpak",
        variables={},
        problem="",
        advice="",
        first="",
    )
    broken_manifest = tpk_home / "companion" / "harnesses" / "applied" / "bad-pkg.json"
    broken_manifest.parent.mkdir(parents=True, exist_ok=True)
    broken_manifest.write_text("{corrupt", encoding="utf-8")
    pkg_removed = {"called": False}
    with (
        patch.object(
            uninstall_cmd, "_stop_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "stopped")
        ),
        patch.object(
            uninstall_cmd, "_check_no_proxy", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_teardown_codex", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(
            uninstall_cmd, "_unroute_settings", return_value=(uninstall_cmd._OUTCOME_NOOP, "none")
        ),
        patch.object(uninstall_cmd._installation, "removal_command", return_value=pkg_stub),
        patch.object(
            uninstall_cmd,
            "_remove_package",
            side_effect=lambda *a, **kw: pkg_removed.__setitem__("called", True),
        ),
    ):
        rc_pkg = uninstall_cmd.run_uninstall(hard=True, yes=True, output_json=True)
    assert rc_pkg == 1
    assert pkg_removed["called"] is False
    capsys.readouterr()

    # 15. Symlinked shared path AND symlinked default `applied/` manifest directory are refused.
    if os.name != "nt":
        real_skills = tmp_path / ".agents" / "skills"
        real_skills.mkdir(parents=True, exist_ok=True)
        link_skills = tmp_path / ".claude" / "skills"
        link_skills.parent.mkdir(parents=True, exist_ok=True)
        link_skills.symlink_to(real_skills)
        with pytest.raises(SharedConsentRequiredError):
            validate_edit_plan(
                EditPlan(
                    adapter_name="sym-shared",
                    summary="Write through symlink",
                    operations=(
                        EditOp(
                            target=link_skills / "tpk.md",
                            kind=EditOpKind.TEXT_FILE,
                            description="Skill file",
                            content="# skill\n",
                        ),
                    ),
                )
            )
        sym_home = tmp_path / "sym_manifest_home"
        real_applied = tmp_path / "outside_applied"
        real_applied.mkdir(parents=True, exist_ok=True)
        (sym_home / "companion" / "harnesses").mkdir(parents=True, exist_ok=True)
        (sym_home / "companion" / "harnesses" / "applied").symlink_to(real_applied)
        monkeypatch.setenv("TOKENPAK_HOME", str(sym_home))
        try:
            with pytest.raises(HarnessError, match="symlink"):
                list_applied_harness_adapters()
            with pytest.raises(HarnessError, match="symlink"):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="sym-applied",
                        summary="Refuse symlinked default applied dir",
                        operations=(
                            EditOp(
                                target=shared_json,
                                kind=EditOpKind.JSON_SET_PATH,
                                description="Set url",
                                json_path=("url",),
                                value="http://127.0.0.1:8766",
                            ),
                        ),
                    )
                )
            with pytest.raises(HarnessError, match="symlink"):
                revert_adapter_state("sym-applied")
            # CLI `integrate <client> --default off --json` handles HarnessError cleanly (no traceback).
            rc_sym_off = integrate_cmd.run_integrate(
                SimpleNamespace(client="sym-applied", default="off", json=True)
            )
            assert rc_sym_off == 2
            sym_payload = json.loads(capsys.readouterr().out)
            assert sym_payload["ok"] is False and "symlink" in sym_payload["error"].lower()
            # Explicit manifest_dir under a symlinked parent harnesses/ dir is also refused.
            sym_parent_home = tmp_path / "sym_parent_home"
            real_harnesses = tmp_path / "outside_harnesses"
            (real_harnesses / "applied").mkdir(parents=True, exist_ok=True)
            (sym_parent_home / "companion").mkdir(parents=True, exist_ok=True)
            (sym_parent_home / "companion" / "harnesses").symlink_to(real_harnesses)
            with pytest.raises(HarnessError, match="symlink"):
                list_applied_harness_adapters(
                    manifest_dir=sym_parent_home / "companion" / "harnesses" / "applied"
                )
        finally:
            monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))

        # Narrow fail-closed contract: ANY symlink in a target path (leaf symlink, parent
        # directory symlink, or symlink loop) is unconditionally refused regardless of
        # EditOp.symlink_policy or batch ordering, and a target turned into a symlink
        # before revert fails closed without modifying the target.
        from tokenpak.core.atomic_config_io import SymlinkPolicy, SymlinkRefusedError

        real_target = tmp_path / "sym_lock_real" / "settings.json"
        real_target.parent.mkdir(parents=True, exist_ok=True)
        real_target.write_text("{}\n", encoding="utf-8")
        link_target = tmp_path / "sym_lock_link" / "settings.json"
        link_target.parent.mkdir(parents=True, exist_ok=True)
        link_target.symlink_to(real_target)
        for pol in (SymlinkPolicy.PRESERVE_WRITE_TARGET, SymlinkPolicy.REFUSE):
            with pytest.raises(SymlinkRefusedError):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="sym-refuse-leaf",
                        summary="Refuse leaf symlink unconditionally",
                        operations=(
                            EditOp(
                                target=link_target,
                                kind=EditOpKind.JSON_SET_PATH,
                                description="Set k",
                                json_path=("k",),
                                value="v",
                                symlink_policy=pol,
                            ),
                        ),
                    )
                )
        # Mixed direct + symlink batch refuses in BOTH op orders.
        for op_pair in (
            (
                EditOp(
                    target=real_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Direct",
                    json_path=("a",),
                    value=1,
                    symlink_policy=SymlinkPolicy.REFUSE,
                ),
                EditOp(
                    target=link_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Link",
                    json_path=("b",),
                    value=2,
                    symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
                ),
            ),
            (
                EditOp(
                    target=link_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Link",
                    json_path=("b",),
                    value=2,
                    symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET,
                ),
                EditOp(
                    target=real_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Direct",
                    json_path=("a",),
                    value=1,
                    symlink_policy=SymlinkPolicy.REFUSE,
                ),
            ),
        ):
            with pytest.raises(SymlinkRefusedError):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="sym-refuse-pair",
                        summary="Mixed direct + symlink order independence",
                        operations=op_pair,
                    )
                )
        # Parent-directory symlink is also refused unconditionally.
        real_pdir = tmp_path / "parent_sym_real"
        real_pdir.mkdir(parents=True, exist_ok=True)
        (real_pdir / "cfg.json").write_text("{}\n", encoding="utf-8")
        sym_pdir = tmp_path / "parent_sym_link"
        sym_pdir.symlink_to(real_pdir)
        with pytest.raises(SymlinkRefusedError):
            apply_edit_plan(
                EditPlan(
                    adapter_name="parent-sym-refuse",
                    summary="Refuse parent directory symlink",
                    operations=(
                        EditOp(
                            target=sym_pdir / "cfg.json",
                            kind=EditOpKind.JSON_SET_PATH,
                            description="JSON edit",
                            json_path=("k",),
                            value="v",
                        ),
                    ),
                )
            )
        # Symlink loop raises SymlinkRefusedError cleanly (never uncaught RuntimeError).
        loop_a = tmp_path / "sym_loop_a"
        loop_b = tmp_path / "sym_loop_b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        with pytest.raises(SymlinkRefusedError):
            apply_edit_plan(
                EditPlan(
                    adapter_name="sym-loop-refuse",
                    summary="Refuse symlink loop",
                    operations=(
                        EditOp(
                            target=loop_a / "cfg.json",
                            kind=EditOpKind.JSON_SET_PATH,
                            description="Set k",
                            json_path=("k",),
                            value="v",
                        ),
                    ),
                )
            )
        # Target replaced by symlink before revert fails closed without touching target.
        sym_rev_cfg = tmp_path / "sym_rev_dir" / "settings.json"
        sym_rev_cfg.parent.mkdir(parents=True, exist_ok=True)
        sym_rev_cfg.write_text('{"user": 1}\n', encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name="sym-rev-guard",
                summary="Apply cleanly then replace file with symlink before revert",
                operations=(
                    EditOp(
                        target=sym_rev_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value="v",
                    ),
                ),
            )
        )
        outside_victim = tmp_path / "outside_victim.json"
        outside_victim.write_text('{"victim": true}\n', encoding="utf-8")
        sym_rev_cfg.unlink()
        sym_rev_cfg.symlink_to(outside_victim)
        rev_sym_guard = revert_adapter_state("sym-rev-guard")
        assert rev_sym_guard.outcomes[0].status == "failed"
        assert json.loads(outside_victim.read_text(encoding="utf-8")) == {"victim": True}
        (tpk_home / "companion" / "harnesses" / "applied" / "sym-rev-guard.json").unlink()

    # Cross-OS: dot-dot path alias groups into the same batch and reverts cleanly.
    dd_dir = tmp_path / "dotdot_alias"
    (dd_dir / "sub").mkdir(parents=True, exist_ok=True)
    dd_real = dd_dir / "cfg.json"
    dd_alias = dd_dir / "sub" / ".." / "cfg.json"
    dd_real.write_text('{"user": 1}\n', encoding="utf-8")
    with pytest.raises(EditPlanViolationError, match="incompatible edit kinds"):
        validate_edit_plan(
            EditPlan(
                adapter_name="dotdot-mix",
                summary="Mixed ops across dot-dot alias",
                operations=(
                    EditOp(
                        target=dd_real,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="JSON edit",
                        json_path=("k",),
                        value="v",
                    ),
                    EditOp(
                        target=dd_alias,
                        kind=EditOpKind.TEXT_FILE,
                        description="Text edit",
                        content="hi",
                    ),
                ),
            )
        )
    apply_edit_plan(
        EditPlan(
            adapter_name="dotdot-apply",
            summary="First apply via direct path",
            operations=(
                EditOp(
                    target=dd_real,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
            ),
        )
    )
    # Second apply via reversed dot-dot alias updates the SAME canonical manifest entry (no duplicates).
    apply_edit_plan(
        EditPlan(
            adapter_name="dotdot-apply",
            summary="Second apply via dot-dot alias",
            operations=(
                EditOp(
                    target=dd_alias,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    dd_manifest = json.loads(
        (tpk_home / "companion" / "harnesses" / "applied" / "dotdot-apply.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(dd_manifest["targets"]) == 1
    assert json.loads(dd_real.read_text(encoding="utf-8")) == {"user": 1, "a": 1, "b": 2}
    rev_dd = revert_adapter_state("dotdot-apply")
    assert rev_dd.outcomes[0].status == "restored_exact"
    assert json.loads(dd_real.read_text(encoding="utf-8")) == {"user": 1}

    # Strict snapshot JSON parsing & serialization: NaN, Infinity, 1e400, 1200-level and
    # 5000-level nested objects (explicit depth guard >512 + RecursionError fallback), plus
    # 513-level tuple-containing objects all fail closed cleanly across Python 3.10–3.13+
    # in BOTH apply_edit_plan and `integrate --default on --json` (exit 2, JSON).
    from tokenpak.core.atomic_config_io import _serialize_json_object

    deep_tuple: Any = 1
    for _ in range(513):
        deep_tuple = (deep_tuple,)
    with pytest.raises(ValueError, match="maximum JSON nesting depth"):
        _serialize_json_object(tmp_path / "deep_tuple.json", {"t": deep_tuple})
    with pytest.raises(ValueError, match="UTF-8"):
        _serialize_json_object(tmp_path / "surr_tuple.json", {"t": ("\ud800",)})

    deep_obj_1200 = ('{"a":' * 1200) + "1" + ("}" * 1200)
    deep_obj_5000 = ('{"a":' * 5000) + "1" + ("}" * 5000)
    strict_bad_cases = (
        '{"x": NaN}\n',
        '{"x": Infinity}\n',
        '{"x": 1e400}\n',
        deep_obj_1200,
        deep_obj_5000,
    )
    for bad_idx, bad_payload in enumerate(strict_bad_cases):
        bad_cfg = tmp_path / f"strict_bad_{bad_idx}.json"
        bad_cfg.write_text(bad_payload, encoding="utf-8")
        with pytest.raises(ValueError):
            apply_edit_plan(
                EditPlan(
                    adapter_name=f"strict-bad-{bad_idx}",
                    summary="Reject non-finite / deeply nested JSON",
                    operations=(
                        EditOp(
                            target=bad_cfg,
                            kind=EditOpKind.JSON_SET_PATH,
                            description="Set url",
                            json_path=("url",),
                            value="http://127.0.0.1:8766",
                        ),
                    ),
                )
            )
        assert bad_cfg.read_text(encoding="utf-8") == bad_payload
        cli_reg = HarnessRegistry(
            trust_store=HarnessTrustStore(tpk_home / "trust.json"),
            entry_points_fn=lambda **_: (),
        )
        cli_reg.register_builtin(
            _DemoHarnessAdapter(name=f"strict-cli-{bad_idx}", target_file=bad_cfg)
        )
        with patch("tokenpak.harnesses.get_default_registry", return_value=cli_reg):
            rc_bad = integrate_cmd.run_integrate(
                SimpleNamespace(client=f"strict-cli-{bad_idx}", default="on", json=True)
            )
        assert rc_bad == 2
        bad_out = json.loads(capsys.readouterr().out)
        assert bad_out["ok"] is False

    # Late external save during temp-file fsync (before os.replace) is never overwritten
    # across apply (JSON, managed section, create TEXT_FILE, overwrite TEXT_FILE), rollback,
    # and revert (exact restore + created-file delete).
    import time as _time

    # Seed an existing owned TEXT_FILE to test overwrite fsync race as well.
    ow_txt = tmp_path / "late_race_overwrite.txt"
    apply_edit_plan(
        EditPlan(
            adapter_name="late-race-3",
            summary="Seed existing owned text file",
            operations=(
                EditOp(
                    target=ow_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="Seed v1",
                    content="v1\n",
                ),
            ),
        )
    )

    for kind_idx, (race_kind, race_path, race_init, race_ext, race_op) in enumerate(
        (
            (
                "json",
                tmp_path / "late_race.json",
                '{"user": 1}\n',
                '{"user": 2}\n',
                EditOp(
                    target=tmp_path / "late_race.json",
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value="v",
                ),
            ),
            (
                "managed",
                tmp_path / "late_race.md",
                "# Header\n",
                "# External Edit\n",
                EditOp(
                    target=tmp_path / "late_race.md",
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Add section",
                    marker_name="tokenpak-race",
                    content="managed line\n",
                ),
            ),
            (
                "text-create",
                tmp_path / "late_race.txt",
                None,
                "external created file\n",
                EditOp(
                    target=tmp_path / "late_race.txt",
                    kind=EditOpKind.TEXT_FILE,
                    description="Create text file",
                    content="tokenpak text\n",
                ),
            ),
            (
                "text-overwrite",
                ow_txt,
                None,
                "external overwrite edit\n",
                EditOp(
                    target=ow_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="Overwrite text file",
                    content="v2\n",
                ),
            ),
        )
    ):
        if race_init is not None:
            race_path.write_text(race_init, encoding="utf-8")
        orig_fsync = os.fsync
        injected = {"done": False}
        had_prior_manifest = (
            tpk_home / "companion" / "harnesses" / "applied" / f"late-race-{kind_idx}.json"
        ).exists()
        fsync_seen = {"n": 0}

        def _inject_during_fsync(
            fd: int,
            _rp: Path = race_path,
            _re: str = race_ext,
            _inj: dict[str, bool] = injected,
            _kidx: int = kind_idx,
            _had_m: bool = had_prior_manifest,
            _seen: dict[str, int] = fsync_seen,
        ) -> None:
            orig_fsync(fd)
            _seen["n"] += 1
            if not _inj["done"]:
                mfile = tpk_home / "companion" / "harnesses" / "applied" / f"late-race-{_kidx}.json"
                # Trigger on client write fsync (after checkpoint manifest exists; for
                # overwrite with pre-existing manifest, wait for 2nd fsync = client temp file).
                if mfile.exists() and (not _had_m or _seen["n"] >= 2):
                    _inj["done"] = True
                    _rp.write_text(_re, encoding="utf-8")

        with patch("tokenpak.core.atomic_config_io.os.fsync", side_effect=_inject_during_fsync):
            with pytest.raises(HarnessError, match="modified concurrently"):
                apply_edit_plan(
                    EditPlan(
                        adapter_name=f"late-race-{kind_idx}",
                        summary=f"Late fsync race ({race_kind})",
                        operations=(race_op,),
                    )
                )
        assert injected["done"] is True
        assert race_path.read_text(encoding="utf-8") == race_ext
        if not had_prior_manifest:
            assert not (
                tpk_home / "companion" / "harnesses" / "applied" / f"late-race-{kind_idx}.json"
            ).exists()
    (tpk_home / "companion" / "harnesses" / "applied" / "late-race-3.json").unlink(missing_ok=True)

    # Late external save during REVERT exact-restore fsync never overwrites the external save.
    rev_race_cfg = tmp_path / "rev_fsync_race.json"
    rev_race_cfg.write_text('{"user": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="rev-fsync-race",
            summary="Apply then inject external save during revert fsync",
            operations=(
                EditOp(
                    target=rev_race_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value="v",
                ),
            ),
        )
    )
    orig_fsync_rev = os.fsync
    rev_injected = {"done": False}

    def _inject_during_revert_fsync(fd: int) -> None:
        orig_fsync_rev(fd)
        if not rev_injected["done"]:
            rev_injected["done"] = True
            rev_race_cfg.write_text('{"user": "saved-during-revert"}\n', encoding="utf-8")

    with patch("tokenpak.core.atomic_config_io.os.fsync", side_effect=_inject_during_revert_fsync):
        rev_race_res = revert_adapter_state("rev-fsync-race")
    assert rev_injected["done"] is True
    assert rev_race_res.outcomes[0].status == "failed"
    assert json.loads(rev_race_cfg.read_text(encoding="utf-8")) == {"user": "saved-during-revert"}
    assert (tpk_home / "companion" / "harnesses" / "applied" / "rev-fsync-race.json").is_file()
    (tpk_home / "companion" / "harnesses" / "applied" / "rev-fsync-race.json").unlink()

    # Late external save during APPLY ROLLBACK fsync never overwrites the external save.
    rb_race_cfg = tmp_path / "rb_fsync_race.json"
    rb_race_cfg.write_text('{"user": 1}\n', encoding="utf-8")
    rb_fsync_state = {"after_fail": False, "injected": False}

    def _fail_record_and_arm_rollback(self: OwnershipRecord) -> None:
        rb_fsync_state["after_fail"] = True
        raise OSError("trigger rollback after client write")

    def _inject_during_rb_fsync(fd: int) -> None:
        orig_fsync_rev(fd)
        if rb_fsync_state["after_fail"] and not rb_fsync_state["injected"]:
            rb_fsync_state["injected"] = True
            rb_race_cfg.write_text('{"user": "saved-during-rollback"}\n', encoding="utf-8")

    with (
        patch.object(OwnershipRecord, "save", _fail_record_and_arm_rollback),
        patch("tokenpak.core.atomic_config_io.os.fsync", side_effect=_inject_during_rb_fsync),
        pytest.raises(HarnessError, match="Concurrent client edit"),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="rb-fsync-race",
                summary="Trigger rollback fsync race",
                operations=(
                    EditOp(
                        target=rb_race_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value="v",
                    ),
                ),
            )
        )
    assert rb_fsync_state["injected"] is True
    assert json.loads(rb_race_cfg.read_text(encoding="utf-8")) == {"user": "saved-during-rollback"}
    (tpk_home / "companion" / "harnesses" / "applied" / "rb-fsync-race.json").unlink(
        missing_ok=True
    )

    # Permission scanner stays strictly linear O(n) across all adversarial shapes.
    for adv_name, adv_text in (
        ("dots", "a.\n" * 4000),
        ("same-line-dots", "approvalMode." * 4000),
        ("bracket-spaces", "[" + (" " * 16000) + "x"),
    ):
        t0 = _time.monotonic()
        validate_edit_plan(
            EditPlan(
                adapter_name=f"perf-perm-{adv_name}",
                summary=f"Linear time check ({adv_name})",
                operations=(
                    EditOp(
                        target=tmp_path / "notes.md",
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Fast check",
                        content=adv_text,
                    ),
                ),
            )
        )
        assert (_time.monotonic() - t0) < 0.5, f"slow permission scan for {adv_name}"

    # Malformed digest in ownership record on repeat apply refuses (never overwrites user v1!).
    for mal_kind in ("json", "text"):
        if mal_kind == "json":
            mal_app_cfg = tmp_path / "mal_repeat_apply.json"
            mal_app_cfg.write_text('{"theme": "dark"}\n', encoding="utf-8")
            p_v1 = EditPlan(
                adapter_name="mal-rep-json",
                summary="v1",
                operations=(
                    EditOp(
                        target=mal_app_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="v1",
                        json_path=("url",),
                        value="v1",
                    ),
                ),
            )
            p_v2 = EditPlan(
                adapter_name="mal-rep-json",
                summary="v2",
                operations=(
                    EditOp(
                        target=mal_app_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="v2",
                        json_path=("url",),
                        value="v2",
                    ),
                ),
            )
            p_v3 = EditPlan(
                adapter_name="mal-rep-json",
                summary="v3",
                operations=(
                    EditOp(
                        target=mal_app_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="v3",
                        json_path=("url",),
                        value="v3",
                    ),
                ),
            )
            apply_edit_plan(p_v1)
            apply_edit_plan(p_v2)
            mal_app_cfg.write_text('{"theme": "dark", "url": "v1"}\n', encoding="utf-8")
            rec_p = OwnershipRecord(
                mal_app_cfg, state_dir=external_state_dir_for(mal_app_cfg) / "mal-rep-json"
            ).path
            rec_doc = json.loads(rec_p.read_text(encoding="utf-8"))
            rec_doc["owned"]["url"][-1] = "corrupted-digest"
            rec_p.write_text(json.dumps(rec_doc), encoding="utf-8")
            with pytest.raises(HarnessError, match="corrupt or malformed"):
                apply_edit_plan(p_v3)
            assert json.loads(mal_app_cfg.read_text(encoding="utf-8"))["url"] == "v1"
            (tpk_home / "companion" / "harnesses" / "applied" / "mal-rep-json.json").unlink()
        else:
            mal_app_txt = tmp_path / "mal_repeat_apply.txt"
            apply_edit_plan(
                EditPlan(
                    adapter_name="mal-rep-txt",
                    summary="v1",
                    operations=(
                        EditOp(
                            target=mal_app_txt,
                            kind=EditOpKind.TEXT_FILE,
                            description="v1",
                            content="v1\n",
                        ),
                    ),
                )
            )
            apply_edit_plan(
                EditPlan(
                    adapter_name="mal-rep-txt",
                    summary="v2",
                    operations=(
                        EditOp(
                            target=mal_app_txt,
                            kind=EditOpKind.TEXT_FILE,
                            description="v2",
                            content="v2\n",
                        ),
                    ),
                )
            )
            mal_app_txt.write_text("v1\n", encoding="utf-8")
            rec_pt = OwnershipRecord(
                mal_app_txt, state_dir=external_state_dir_for(mal_app_txt) / "mal-rep-txt"
            ).path
            rec_dt = json.loads(rec_pt.read_text(encoding="utf-8"))
            rec_dt["owned"]["file"][-1] = "corrupted-digest"
            rec_pt.write_text(json.dumps(rec_dt), encoding="utf-8")
            with pytest.raises(HarnessError, match="corrupt or malformed"):
                apply_edit_plan(
                    EditPlan(
                        adapter_name="mal-rep-txt",
                        summary="v3",
                        operations=(
                            EditOp(
                                target=mal_app_txt,
                                kind=EditOpKind.TEXT_FILE,
                                description="v3",
                                content="v3\n",
                            ),
                        ),
                    )
                )
            assert mal_app_txt.read_text(encoding="utf-8") == "v1\n"
            (tpk_home / "companion" / "harnesses" / "applied" / "mal-rep-txt.json").unlink()

    # Malformed digest list, empty owned dict, and unrelated legacy created=['file'] all
    # fail closed BEFORE exact deletion/restoration.
    mal_json = tmp_path / "malformed_own_created.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="mal-own-json",
            summary="Create JSON file",
            operations=(
                EditOp(
                    target=mal_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value="v",
                ),
            ),
        )
    )
    mal_rec_path = OwnershipRecord(
        mal_json, state_dir=external_state_dir_for(mal_json) / "mal-own-json"
    ).path
    for bad_rec in (
        {"version": 1, "owned": {"k": ["not-a-64-hex-digest"]}, "created": ["file"]},
        {"version": 1, "owned": {}, "created": ["file"]},
    ):
        mal_rec_path.write_text(json.dumps(bad_rec), encoding="utf-8")
        rev_mal = revert_adapter_state("mal-own-json")
        assert rev_mal.outcomes[0].status == "failed"
        assert mal_json.exists()

    # Unrelated legacy record with created=['file'] cannot authorize deletion.
    mal_rec_path.unlink()
    unrel_legacy = OwnershipRecord(mal_json, state_dir=external_state_dir_for(mal_json)).path
    unrel_legacy.parent.mkdir(parents=True, exist_ok=True)
    unrel_legacy.write_text(
        json.dumps({"version": 1, "owned": {"other": ["a" * 64]}, "created": ["file"]}),
        encoding="utf-8",
    )
    rev_unrel = revert_adapter_state("mal-own-json")
    assert rev_unrel.outcomes[0].status == "failed"
    assert mal_json.exists()
    unrel_legacy.unlink()

    # Last-key deletion recovery: set then delete last owned JSON key, then revert restores exact bytes.
    del_last = tmp_path / "delete_last_key.json"
    del_last.write_text('{"user": 1,   "spacing": true}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="del-last-key",
            summary="Set single key",
            operations=(
                EditOp(
                    target=del_last,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set temp",
                    json_path=("temp",),
                    value=1,
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="del-last-key",
            summary="Delete last owned key",
            operations=(
                EditOp(
                    target=del_last,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete temp",
                    json_path=("temp",),
                ),
            ),
        )
    )
    rev_del_last = revert_adapter_state("del-last-key")
    assert rev_del_last.outcomes[0].status == "restored_exact"
    assert del_last.read_text(encoding="utf-8") == '{"user": 1,   "spacing": true}\n'

    # Edited TEXT_FILE with missing ownership record preserves file and clears manifest cleanly.
    ed_txt = tmp_path / "edited_missing_own.txt"
    apply_edit_plan(
        EditPlan(
            adapter_name="ed-txt-missing",
            summary="Create text file",
            operations=(
                EditOp(
                    target=ed_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="Write file",
                    content="v1\n",
                ),
            ),
        )
    )
    ed_txt.write_text("user edited content\n", encoding="utf-8")
    OwnershipRecord(
        ed_txt, state_dir=external_state_dir_for(ed_txt) / "ed-txt-missing"
    ).path.unlink()
    rev_ed_txt = revert_adapter_state("ed-txt-missing")
    assert rev_ed_txt.outcomes[0].status == "preserved"
    assert ed_txt.read_text(encoding="utf-8") == "user edited content\n"
    assert not (tpk_home / "companion" / "harnesses" / "applied" / "ed-txt-missing.json").exists()

    # Delete-only JSON target where user re-adds the deleted key preserves user edit cleanly.
    del_readd = tmp_path / "delete_then_readd.json"
    del_readd.write_text('{"user": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="del-readd",
            summary="Set temp",
            operations=(
                EditOp(
                    target=del_readd,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set temp",
                    json_path=("temp",),
                    value=1,
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="del-readd",
            summary="Delete temp",
            operations=(
                EditOp(
                    target=del_readd,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete temp",
                    json_path=("temp",),
                ),
            ),
        )
    )
    del_readd.write_text('{"user": 1, "temp": 99}\n', encoding="utf-8")
    rev_readd = revert_adapter_state("del-readd")
    assert rev_readd.outcomes[0].status == "preserved"
    assert json.loads(del_readd.read_text(encoding="utf-8")) == {"user": 1, "temp": 99}
    assert not (tpk_home / "companion" / "harnesses" / "applied" / "del-readd.json").exists()


def test_strict_ownership_managed_section_empty_ops_and_unrelated_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify strict digest-backed ownership across JSON, text, and managed sections,
    refusal of empty ops / missing exact_restore_allowed / permissive backups /
    unrelated & coexisting legacy records, and interrupted checkpoint recovery.
    """
    import hashlib
    import os as _os
    import stat as _stat

    from tokenpak.core.atomic_config_io import external_state_dir_for
    from tokenpak.core.config_ownership import OwnershipRecord
    from tokenpak.core.harness import (
        EditPlanViolationError,
        HarnessError,
        apply_edit_plan,
        revert_adapter_state,
    )

    tpk_home = _isolate_home(tmp_path, monkeypatch)
    manifest_dir = tpk_home / "companion" / "harnesses" / "applied"

    # 1. Created JSON with matching key name but wrong digest & no created refuses deletion.
    bad_json = tmp_path / "bad_digest_created.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="bad-json-own",
            summary="Create JSON",
            operations=(
                EditOp(
                    target=bad_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value="v",
                ),
            ),
        )
    )
    bad_json_rec = OwnershipRecord(
        bad_json, state_dir=external_state_dir_for(bad_json) / "bad-json-own"
    ).path
    bad_json_rec.write_text(
        json.dumps({"version": 1, "owned": {"k": ["f" * 64]}, "created": []}),
        encoding="utf-8",
    )
    rev_bj = revert_adapter_state("bad-json-own")
    assert rev_bj.outcomes[0].status == "failed"
    assert bad_json.exists()

    # 2. Created TEXT_FILE with matching key "file" but wrong digest & no created refuses deletion.
    bad_txt = tmp_path / "bad_digest_created.txt"
    apply_edit_plan(
        EditPlan(
            adapter_name="bad-txt-own",
            summary="Create text",
            operations=(
                EditOp(
                    target=bad_txt,
                    kind=EditOpKind.TEXT_FILE,
                    description="Write file",
                    content="hello\n",
                ),
            ),
        )
    )
    bad_txt_rec = OwnershipRecord(
        bad_txt, state_dir=external_state_dir_for(bad_txt) / "bad-txt-own"
    ).path
    bad_txt_rec.write_text(
        json.dumps({"version": 1, "owned": {"file": ["e" * 64]}, "created": []}),
        encoding="utf-8",
    )
    rev_bt = revert_adapter_state("bad-txt-own")
    assert rev_bt.outcomes[0].status == "failed"
    assert bad_txt.exists()

    # 3. Managed section records ownership and refuses deletion when record is missing or wrong.
    ms_file = tmp_path / "managed_created.md"
    apply_edit_plan(
        EditPlan(
            adapter_name="ms-own",
            summary="Create managed section file",
            operations=(
                EditOp(
                    target=ms_file,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Add section",
                    content="managed body",
                    marker_name="tpk-sec",
                ),
            ),
        )
    )
    ms_rec = OwnershipRecord(ms_file, state_dir=external_state_dir_for(ms_file) / "ms-own").path
    assert ms_rec.is_file()
    saved_ms_rec = ms_rec.read_bytes()
    ms_rec.unlink()
    rev_ms_miss = revert_adapter_state("ms-own")
    assert rev_ms_miss.outcomes[0].status == "failed"
    assert ms_file.exists()
    ms_rec.write_bytes(saved_ms_rec)
    rev_ms_ok = revert_adapter_state("ms-own")
    assert rev_ms_ok.outcomes[0].status == "deleted"
    assert not ms_file.exists()

    # 4. Empty ops list refuses deletion even when post_sha256 matches.
    empty_ops_file = tmp_path / "empty_ops.txt"
    empty_ops_file.write_bytes(b"keep me\n")
    m_empty = manifest_dir / "empty-ops.json"
    m_empty.parent.mkdir(parents=True, exist_ok=True)
    m_empty.write_text(
        json.dumps(
            {
                "version": 1,
                "adapter_name": "empty-ops",
                "applied_at": "2026-12-22T00:00:00Z",
                "targets": [
                    {
                        "target": str(empty_ops_file),
                        "symlink_policy": "refuse",
                        "existed_before": False,
                        "exact_restore_allowed": True,
                        "backup_path": None,
                        "pre_sha256": None,
                        "post_sha256": hashlib.sha256(b"keep me\n").hexdigest(),
                        "ops": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rev_empty = revert_adapter_state("empty-ops")
    assert rev_empty.outcomes[0].status == "failed"
    assert empty_ops_file.exists()

    # 5. Missing exact_restore_allowed fails closed (defaults False, not True).
    miss_exact_file = tmp_path / "missing_exact_flag.json"
    miss_exact_file.write_text('{"a": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="miss-exact",
            summary="Set b",
            operations=(
                EditOp(
                    target=miss_exact_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    m_miss = manifest_dir / "miss-exact.json"
    m_doc = json.loads(m_miss.read_text(encoding="utf-8"))
    del m_doc["targets"][0]["exact_restore_allowed"]
    m_miss.write_text(json.dumps(m_doc), encoding="utf-8")
    rev_me = revert_adapter_state("miss-exact")
    assert rev_me.outcomes[0].status == "preserved"
    assert json.loads(miss_exact_file.read_text(encoding="utf-8")) == {"a": 1, "b": 2}

    # 6. Permissive 0o644 backup is refused on POSIX.
    perm_bak_file = tmp_path / "perm_bak.json"
    perm_bak_file.write_text('{"a": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="perm-bak",
            summary="Set b",
            operations=(
                EditOp(
                    target=perm_bak_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    m_pb = json.loads((manifest_dir / "perm-bak.json").read_text(encoding="utf-8"))
    bpath = Path(m_pb["targets"][0]["backup_path"])
    real_lstat = _os.lstat

    class _FakeStat:
        def __init__(self, st_mode: int) -> None:
            self.st_mode = st_mode

    def _fake_lstat(p, *a, **kw):
        if Path(p) == bpath:
            return _FakeStat(_stat.S_IFREG | 0o644)
        return real_lstat(p, *a, **kw)

    with (
        patch("tokenpak.core.harness._is_windows", return_value=False),
        patch("tokenpak.core.harness.os.lstat", side_effect=_fake_lstat),
    ):
        rev_pb = revert_adapter_state("perm-bak")
    assert rev_pb.outcomes[0].status == "failed"
    assert json.loads(perm_bak_file.read_text(encoding="utf-8")) == {"a": 1, "b": 2}

    # 7. Unrelated per-adapter record refused on apply & NOT erased on revert of modified file.
    unrel_file = tmp_path / "unrel_rec.json"
    unrel_file.write_text('{"a": 1}\n', encoding="utf-8")
    unrel_rec = OwnershipRecord(
        unrel_file, state_dir=external_state_dir_for(unrel_file) / "unrel-adapter"
    ).path
    unrel_rec.parent.mkdir(parents=True, exist_ok=True)
    unrel_rec_bytes = (
        json.dumps({"version": 1, "owned": {"foreign_key": ["b" * 64]}, "created": []}) + "\n"
    ).encode("utf-8")
    unrel_rec.write_bytes(unrel_rec_bytes)
    with pytest.raises(HarnessError, match="unrelated ownership record"):
        apply_edit_plan(
            EditPlan(
                adapter_name="unrel-adapter",
                summary="Set b",
                operations=(
                    EditOp(
                        target=unrel_file,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set b",
                        json_path=("b",),
                        value=2,
                    ),
                ),
            )
        )
    assert unrel_rec.read_bytes() == unrel_rec_bytes
    # Now seed a real manifest for unrel-revert, replace record with unrelated keys, modify file.
    unrel_rev_file = tmp_path / "unrel_rev.json"
    unrel_rev_file.write_text('{"a": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="unrel-rev",
            summary="Set b",
            operations=(
                EditOp(
                    target=unrel_rev_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    unrel_rev_rec = OwnershipRecord(
        unrel_rev_file, state_dir=external_state_dir_for(unrel_rev_file) / "unrel-rev"
    ).path
    unrel_rev_rec.write_bytes(unrel_rec_bytes)
    unrel_rev_file.write_text('{"a": 1, "b": 2, "user": 3}\n', encoding="utf-8")
    rev_ur = revert_adapter_state("unrel-rev")
    assert rev_ur.outcomes[0].status == "failed"
    assert unrel_rev_rec.read_bytes() == unrel_rec_bytes

    # 8. Coexisting legacy flat record alongside valid per-adapter record is refused in apply & revert.
    coex_file = tmp_path / "coexist_legacy.json"
    coex_file.write_text('{"a": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="coex-adapter",
            summary="Set b",
            operations=(
                EditOp(
                    target=coex_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    legacy_flat = external_state_dir_for(coex_file) / f"{coex_file.name}.owned.json"
    legacy_flat.write_text('{"version": 1, "owned": {"legacy": ["c" * 64]}}', encoding="utf-8")
    with pytest.raises(HarnessError, match="legacy ownership record"):
        apply_edit_plan(
            EditPlan(
                adapter_name="coex-adapter",
                summary="Set c",
                operations=(
                    EditOp(
                        target=coex_file,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set c",
                        json_path=("c",),
                        value=3,
                    ),
                ),
            )
        )
    rev_coex = revert_adapter_state("coex-adapter")
    assert rev_coex.outcomes[0].status == "failed"
    legacy_flat.unlink()

    # 9. Real interrupted applies across ALL 4 post-write/pre-record-save variants AND
    #    pre-client-write checkpoint (explicitly verifying pending_post_sha256 + pending_ops).
    from tokenpak.core.atomic_config_io import write_json_object as real_write_json

    ckpt_file = tmp_path / "interrupted_ckpt.json"
    ckpt_file.write_text('{"a": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="ckpt-adapter",
            summary="Set b",
            operations=(
                EditOp(
                    target=ckpt_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )

    # 9a. Interrupt second apply ONLY at client write (checkpoint manifest IS persisted!).
    def _interrupt_only_client(path, data, **kwargs):
        if Path(path) == ckpt_file:
            raise KeyboardInterrupt("kill client write")
        return real_write_json(path, data, **kwargs)

    with (
        patch("tokenpak.core.harness.write_json_object", side_effect=_interrupt_only_client),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="ckpt-adapter",
                summary="Add c",
                operations=(
                    EditOp(
                        target=ckpt_file,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set c",
                        json_path=("c",),
                        value=3,
                    ),
                ),
            )
        )
    ckpt_m = json.loads((manifest_dir / "ckpt-adapter.json").read_text(encoding="utf-8"))
    assert ckpt_m["targets"][0].get("pending_post_sha256")
    assert ckpt_m["targets"][0].get("pending_ops")
    rev_ckpt_pre = revert_adapter_state("ckpt-adapter")
    assert rev_ckpt_pre.outcomes[0].status == "restored_exact"
    assert ckpt_file.read_text(encoding="utf-8") == '{"a": 1}\n'

    # 9b. Interrupt second apply AFTER client replacement, BEFORE OwnershipRecord.save().
    apply_edit_plan(
        EditPlan(
            adapter_name="ckpt-adapter",
            summary="Set b again",
            operations=(
                EditOp(
                    target=ckpt_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill post-write")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="ckpt-adapter",
                summary="Add c after write",
                operations=(
                    EditOp(
                        target=ckpt_file,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set c",
                        json_path=("c",),
                        value=3,
                    ),
                ),
            )
        )
    assert json.loads(ckpt_file.read_text(encoding="utf-8")) == {"a": 1, "b": 2, "c": 3}
    rev_ckpt_post = revert_adapter_state("ckpt-adapter")
    assert rev_ckpt_post.outcomes[0].status == "restored_exact"
    assert ckpt_file.read_text(encoding="utf-8") == '{"a": 1}\n'

    # 9c. Interrupt FIRST apply (pre-existing file) AFTER client write, BEFORE record.save().
    first_pre = tmp_path / "first_pre_interrupt.json"
    first_pre.write_text('{"orig": true}\n', encoding="utf-8")
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill 1st pre")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="ckpt-first-pre",
                summary="First pre apply",
                operations=(
                    EditOp(
                        target=first_pre,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value=1,
                    ),
                ),
            )
        )
    assert revert_adapter_state("ckpt-first-pre").outcomes[0].status == "restored_exact"
    assert first_pre.read_text(encoding="utf-8") == '{"orig": true}\n'

    # 9d. Interrupt FIRST apply & SECOND apply on TokenPak-CREATED files AFTER client write.
    first_cr = tmp_path / "first_cr_interrupt.json"
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill 1st cr")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="ckpt-first-cr",
                summary="First created apply",
                operations=(
                    EditOp(
                        target=first_cr,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value=1,
                    ),
                ),
            )
        )
    assert first_cr.is_file()
    assert revert_adapter_state("ckpt-first-cr").outcomes[0].status == "deleted"
    assert not first_cr.exists()

    sec_cr = tmp_path / "second_cr_interrupt.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="ckpt-sec-cr",
            summary="Create file",
            operations=(
                EditOp(
                    target=sec_cr,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k1",
                    json_path=("k1",),
                    value=1,
                ),
            ),
        )
    )
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill 2nd cr")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="ckpt-sec-cr",
                summary="Add k2",
                operations=(
                    EditOp(
                        target=sec_cr,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k2",
                        json_path=("k2",),
                        value=2,
                    ),
                ),
            )
        )
    assert revert_adapter_state("ckpt-sec-cr").outcomes[0].status == "deleted"
    assert not sec_cr.exists()

    # 9e. Malformed interrupted checkpoints (missing/wrong pending_ops.value_sha256 or
    #     missing prior shapes.file) MUST fail closed and NEVER delete created files!
    mal_inter = tmp_path / "mal_interrupted_cr.json"
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill 1st")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="mal-inter-1",
                summary="First created",
                operations=(
                    EditOp(
                        target=mal_inter,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value=1,
                    ),
                ),
            )
        )
    # Cross-family switch MUST be refused even after an interrupted first apply!
    with pytest.raises(EditPlanViolationError, match="Cannot switch target"):
        apply_edit_plan(
            EditPlan(
                adapter_name="mal-inter-1",
                summary="Attempt managed switch on interrupted JSON",
                operations=(
                    EditOp(
                        target=mal_inter,
                        kind=EditOpKind.MANAGED_SECTION,
                        description="Append section",
                        content="bad",
                        marker_name="m",
                    ),
                ),
            )
        )
    m_i1 = manifest_dir / "mal-inter-1.json"
    d_i1 = json.loads(m_i1.read_text(encoding="utf-8"))
    del d_i1["targets"][0]["pending_ops"][0]["value_sha256"]
    m_i1.write_text(json.dumps(d_i1), encoding="utf-8")
    assert revert_adapter_state("mal-inter-1").outcomes[0].status == "failed"
    assert mal_inter.is_file()

    # 2nd apply created-file interrupt with missing prior shapes.file MUST also fail closed.
    mal_inter2 = tmp_path / "mal_interrupted_cr2.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="mal-inter-2",
            summary="Create file",
            operations=(
                EditOp(
                    target=mal_inter2,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k1",
                    json_path=("k1",),
                    value=1,
                ),
            ),
        )
    )
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill 2nd")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="mal-inter-2",
                summary="Add k2",
                operations=(
                    EditOp(
                        target=mal_inter2,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k2",
                        json_path=("k2",),
                        value=2,
                    ),
                ),
            )
        )
    rec_i2 = OwnershipRecord(
        mal_inter2, state_dir=external_state_dir_for(mal_inter2) / "mal-inter-2"
    ).path
    rec_i2_doc = json.loads(rec_i2.read_text(encoding="utf-8"))
    rec_i2_doc["shapes"] = {}
    rec_i2.write_text(json.dumps(rec_i2_doc), encoding="utf-8")
    assert revert_adapter_state("mal-inter-2").outcomes[0].status == "failed"
    assert mal_inter2.is_file()

    # 9f. Pending JSON_DELETE_PATH contradicting live content (key still present), null/wrong
    #     pending digests, and two-section managed checkpoint with missing 1st digest ALL fail closed!
    del_contra = tmp_path / "pending_del_contradict.json"
    with (
        patch.object(OwnershipRecord, "save", side_effect=KeyboardInterrupt("kill del")),
        pytest.raises(KeyboardInterrupt),
    ):
        apply_edit_plan(
            EditPlan(
                adapter_name="mal-del-contra",
                summary="Create file with k",
                operations=(
                    EditOp(
                        target=del_contra,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k",
                        json_path=("k",),
                        value=1,
                    ),
                ),
            )
        )
    m_dc = manifest_dir / "mal-del-contra.json"
    d_dc = json.loads(m_dc.read_text(encoding="utf-8"))
    # Forge a JSON_DELETE_PATH for k even though k is still present in live file.
    d_dc["targets"][0]["pending_ops"] = [{"kind": "json_delete_path", "json_path": ["k"]}]
    m_dc.write_text(json.dumps(d_dc), encoding="utf-8")
    assert revert_adapter_state("mal-del-contra").outcomes[0].status == "failed"
    assert del_contra.is_file()

    # Two-section managed checkpoint with missing 1st value_sha256 fails closed even after record.save().
    ms_two = tmp_path / "ms_two_sec.md"
    apply_edit_plan(
        EditPlan(
            adapter_name="ms-two-sec",
            summary="Two managed sections",
            operations=(
                EditOp(
                    target=ms_two,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Sec 1",
                    content="body 1",
                    marker_name="sec-1",
                ),
                EditOp(
                    target=ms_two,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Sec 2",
                    content="body 2",
                    marker_name="sec-2",
                ),
            ),
        )
    )
    m_ms2 = manifest_dir / "ms-two-sec.json"
    d_ms2 = json.loads(m_ms2.read_text(encoding="utf-8"))
    del d_ms2["targets"][0]["ops"][0]["value_sha256"]
    m_ms2.write_text(json.dumps(d_ms2), encoding="utf-8")
    assert revert_adapter_state("ms-two-sec").outcomes[0].status == "failed"
    assert ms_two.is_file()

    # 10. Unrelated record with overlapping key name + wrong digest / extra foreign key
    #     cannot authorize overwrites in apply and is NEVER erased on revert after user edit.
    ov_file = tmp_path / "overlap_unrel.json"
    ov_file.write_text('{"a": 1, "k": "user-val"}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="ov-adapter",
            summary="Set a2",
            operations=(
                EditOp(
                    target=ov_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value="tpk",
                ),
            ),
        )
    )
    ov_rec = OwnershipRecord(ov_file, state_dir=external_state_dir_for(ov_file) / "ov-adapter").path
    ov_orig = json.loads(ov_rec.read_text(encoding="utf-8"))
    # Add an unrelated foreign key alongside our valid key.
    ov_orig["owned"]["k"] = [hashlib.sha256(b'"user-val"').hexdigest()]
    ov_forged = (json.dumps(ov_orig) + "\n").encode("utf-8")
    ov_rec.write_bytes(ov_forged)
    with pytest.raises(HarnessError, match="unrelated ownership record"):
        apply_edit_plan(
            EditPlan(
                adapter_name="ov-adapter",
                summary="Attempt overwrite using foreign key",
                operations=(
                    EditOp(
                        target=ov_file,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Overwrite k",
                        json_path=("k",),
                        value="overwritten",
                    ),
                ),
            )
        )
    assert json.loads(ov_file.read_text(encoding="utf-8"))["k"] == "user-val"
    ov_file.write_text('{"a": 1, "k": "user-val", "b": "edited"}\n', encoding="utf-8")
    rev_ov = revert_adapter_state("ov-adapter")
    assert rev_ov.outcomes[0].status == "failed"
    assert ov_rec.read_bytes() == ov_forged

    # 11. Nested JSON parent-then-child edit reverts cleanly (ancestor digest stays in sync).
    nest_file = tmp_path / "nested_parent_child.json"
    nest_file.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="nest-adapter",
            summary="Set parent object",
            operations=(
                EditOp(
                    target=nest_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set parent",
                    json_path=("section",),
                    value={"b": 1},
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="nest-adapter",
            summary="Set child inside parent",
            operations=(
                EditOp(
                    target=nest_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set child",
                    json_path=("section", "c"),
                    value=2,
                ),
            ),
        )
    )
    rev_nest = revert_adapter_state("nest-adapter")
    assert rev_nest.outcomes[0].status == "restored_exact"
    assert nest_file.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 11b. Nested JSON child edit MUST NOT reclaim a parent where user added a sibling!
    sib_parent = tmp_path / "nested_user_sibling.json"
    sib_parent.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="sib-parent",
            summary="Set parent",
            operations=(
                EditOp(
                    target=sib_parent,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set section",
                    json_path=("section",),
                    value={"b": 1},
                ),
            ),
        )
    )
    sp_data = json.loads(sib_parent.read_text(encoding="utf-8"))
    sp_data["section"]["user_sibling"] = "keep-me"
    sib_parent.write_text(json.dumps(sp_data, indent=2) + "\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="sib-parent",
            summary="Set child inside user-modified parent",
            operations=(
                EditOp(
                    target=sib_parent,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set child c",
                    json_path=("section", "c"),
                    value=2,
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="sib-parent",
            summary="Attempt delete parent",
            operations=(
                EditOp(
                    target=sib_parent,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete section",
                    json_path=("section",),
                ),
            ),
        )
    )
    assert (
        json.loads(sib_parent.read_text(encoding="utf-8"))["section"]["user_sibling"] == "keep-me"
    )

    # 11c. Replacing an owned parent after creating a/b/c ACTUALLY overwrites & prunes
    #      superseded created descendants cleanly; top-level key named "file" preserves
    #      the whole-file creation marker; superseded null_containers are pruned; 1 != True.
    prune_file = tmp_path / "prune_created.json"
    prune_file.write_text('{"init": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="prune-created",
            summary="Own parent a",
            operations=(
                EditOp(
                    target=prune_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value={},
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="prune-created",
            summary="Create a/b/c",
            operations=(
                EditOp(
                    target=prune_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a/b/c",
                    json_path=("a", "b", "c"),
                    value=1,
                ),
            ),
        )
    )
    res_ow = apply_edit_plan(
        EditPlan(
            adapter_name="prune-created",
            summary="Replace owned a",
            operations=(
                EditOp(
                    target=prune_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Overwrite a",
                    json_path=("a",),
                    value={"flat": True},
                ),
            ),
        )
    )
    assert res_ow.outcomes[0].status == "applied"
    assert revert_adapter_state("prune-created").outcomes[0].status == "restored_exact"
    assert prune_file.read_text(encoding="utf-8") == '{"init": 1}\n'

    # Top-level JSON key named "file" in a created file MUST keep whole-file creation marker.
    file_key_json = tmp_path / "top_level_file_key.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="file-key-cr",
            summary="Create JSON with top-level key named file",
            operations=(
                EditOp(
                    target=file_key_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file=1",
                    json_path=("file",),
                    value=1,
                ),
            ),
        )
    )
    # Updating 1 -> True MUST be applied (NOT treated as unchanged via Python 1 == True!).
    res_bool = apply_edit_plan(
        EditPlan(
            adapter_name="file-key-cr",
            summary="Update file=True",
            operations=(
                EditOp(
                    target=file_key_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file=True",
                    json_path=("file",),
                    value=True,
                ),
            ),
        )
    )
    assert res_bool.outcomes[0].status == "applied"
    assert json.loads(file_key_json.read_text(encoding="utf-8"))["file"] is True
    # Updating 1 -> 1.0 (int vs float) MUST also be applied, never skipped as unchanged!
    res_int_float_1 = apply_edit_plan(
        EditPlan(
            adapter_name="file-key-cr",
            summary="Set num=1",
            operations=(
                EditOp(
                    target=file_key_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set num=1",
                    json_path=("num",),
                    value=1,
                ),
            ),
        )
    )
    assert res_int_float_1.outcomes[0].status == "applied"
    res_int_float_2 = apply_edit_plan(
        EditPlan(
            adapter_name="file-key-cr",
            summary="Set num=1.0",
            operations=(
                EditOp(
                    target=file_key_json,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set num=1.0",
                    json_path=("num",),
                    value=1.0,
                ),
            ),
        )
    )
    assert res_int_float_2.outcomes[0].status == "applied"
    assert type(json.loads(file_key_json.read_text(encoding="utf-8"))["num"]) is float
    assert revert_adapter_state("file-key-cr").outcomes[0].status == "deleted"
    assert not file_key_json.exists()

    # Nested ("file", "child") in BOTH a TokenPak-created file AND a pre-existing file
    # NEVER collides with the whole-file creation marker "file"!
    nested_file_cr = tmp_path / "nested_file_created.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-cr",
            summary="Create file with file.child",
            operations=(
                EditOp(
                    target=nested_file_cr,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file.child",
                    json_path=("file", "child"),
                    value="v",
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-cr",
            summary="Delete file.child keeping whole-file creation marker",
            operations=(
                EditOp(
                    target=nested_file_cr,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete file.child",
                    json_path=("file", "child"),
                ),
            ),
        )
    )
    assert revert_adapter_state("nested-file-cr").outcomes[0].status == "deleted"
    assert not nested_file_cr.exists()

    nested_file_pre = tmp_path / "nested_file_preexisting.json"
    nested_file_pre.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-pre",
            summary="Own file parent",
            operations=(
                EditOp(
                    target=nested_file_pre,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file={}",
                    json_path=("file",),
                    value={},
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-pre",
            summary="Create file.sub.leaf",
            operations=(
                EditOp(
                    target=nested_file_pre,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file.sub.leaf",
                    json_path=("file", "sub", "leaf"),
                    value=1,
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-pre",
            summary="Replace file with flat dict",
            operations=(
                EditOp(
                    target=nested_file_pre,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Overwrite file",
                    json_path=("file",),
                    value={"flat": 1},
                ),
            ),
        )
    )
    assert revert_adapter_state("nested-file-pre").outcomes[0].status == "restored_exact"
    assert nested_file_pre.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # Direct ("file", "child") creation in a pre-existing file (without pre-creating "file").
    nested_file_pre_direct = tmp_path / "nested_file_preexisting_direct.json"
    nested_file_pre_direct.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-pre-direct",
            summary="Directly create file.child in pre-existing file",
            operations=(
                EditOp(
                    target=nested_file_pre_direct,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set file.child",
                    json_path=("file", "child"),
                    value="direct",
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="nested-file-pre-direct",
            summary="Delete file.child",
            operations=(
                EditOp(
                    target=nested_file_pre_direct,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete file.child",
                    json_path=("file", "child"),
                ),
            ),
        )
    )
    assert revert_adapter_state("nested-file-pre-direct").outcomes[0].status == "restored_exact"
    assert nested_file_pre_direct.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 11d. Missing/null value_sha256 in manifest is NEVER a wildcard; slash keys with
    #      EQUAL values do NOT collide (fails on R12 '/'.join, passes on RFC 6901).
    slash_file = tmp_path / "slash_keys.json"
    slash_file.write_text('{"a": {"b": "tpk-flat"}}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="slash-adapter",
            summary="Set literal a/b key with identical value to user a.b",
            operations=(
                EditOp(
                    target=slash_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set literal slash key",
                    json_path=("a/b",),
                    value="tpk-flat",
                ),
            ),
        )
    )
    res_slash = apply_edit_plan(
        EditPlan(
            adapter_name="slash-adapter",
            summary="Attempt overwrite nested a.b sharing same value",
            operations=(
                EditOp(
                    target=slash_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Try nested a.b",
                    json_path=("a", "b"),
                    value="clobbered",
                ),
            ),
        )
    )
    assert res_slash.outcomes[0].status == "preserved"
    assert json.loads(slash_file.read_text(encoding="utf-8"))["a"]["b"] == "tpk-flat"
    slash_m_path = manifest_dir / "slash-adapter.json"
    slash_m = json.loads(slash_m_path.read_text(encoding="utf-8"))
    del slash_m["targets"][0]["ops"][0]["value_sha256"]
    slash_m_path.write_text(json.dumps(slash_m), encoding="utf-8")
    assert revert_adapter_state("slash-adapter").outcomes[0].status == "failed"

    # 11e. null_containers restored across separate applies, AND pruned when superseded by explicit {}.
    null_file = tmp_path / "null_parent_sep.json"
    null_file.write_text('{"env": null}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="null-sep",
            summary="Set under null parent",
            operations=(
                EditOp(
                    target=null_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set env.k",
                    json_path=("env", "k"),
                    value=1,
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="null-sep",
            summary="Delete under null parent",
            operations=(
                EditOp(
                    target=null_file,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete env.k",
                    json_path=("env", "k"),
                ),
            ),
        )
    )
    assert json.loads(null_file.read_text(encoding="utf-8")) == {"env": None}
    # Now replace an owned ancestor ("parent",) containing a null child ("parent/env",)
    # with explicit {"env": {}}, then set+delete ("parent", "env", "k2") -> stays {} (NOT null).
    null_prune = tmp_path / "null_prune_sep.json"
    null_prune.write_text("{}\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="null-prune",
            summary="Own parent containing null env",
            operations=(
                EditOp(
                    target=null_prune,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set parent",
                    json_path=("parent",),
                    value={"env": None},
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="null-prune",
            summary="Set under null parent/env",
            operations=(
                EditOp(
                    target=null_prune,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set parent.env.k",
                    json_path=("parent", "env", "k"),
                    value=1,
                ),
            ),
        )
    )
    res_np_ow = apply_edit_plan(
        EditPlan(
            adapter_name="null-prune",
            summary="Explicitly overwrite parent with empty env dict",
            operations=(
                EditOp(
                    target=null_prune,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Replace parent",
                    json_path=("parent",),
                    value={"env": {}},
                ),
            ),
        )
    )
    assert res_np_ow.outcomes[0].status == "applied"
    apply_edit_plan(
        EditPlan(
            adapter_name="null-prune",
            summary="Set parent.env.k2 then delete",
            operations=(
                EditOp(
                    target=null_prune,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set parent.env.k2",
                    json_path=("parent", "env", "k2"),
                    value=2,
                ),
                EditOp(
                    target=null_prune,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete parent.env.k2",
                    json_path=("parent", "env", "k2"),
                ),
            ),
        )
    )
    assert json.loads(null_prune.read_text(encoding="utf-8")) == {"parent": {"env": {}}}

    # 12. Switching between TEXT_FILE and MANAGED_SECTION on the same target is refused cleanly,
    #     and MANAGED_SECTION never claims whole-file ("file") ownership over user notes.
    trans_file = tmp_path / "managed_no_switch.md"
    trans_file.write_text("# user header\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="trans-adapter",
            summary="Add managed section",
            operations=(
                EditOp(
                    target=trans_file,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Add section",
                    content="managed block v1",
                    marker_name="tpk-trans",
                ),
            ),
        )
    )
    trans_file.write_text(
        trans_file.read_text(encoding="utf-8") + "\n# user notes\n", encoding="utf-8"
    )
    with pytest.raises(EditPlanViolationError, match="Cannot switch target"):
        apply_edit_plan(
            EditPlan(
                adapter_name="trans-adapter",
                summary="Attempt switch to TEXT_FILE",
                operations=(
                    EditOp(
                        target=trans_file,
                        kind=EditOpKind.TEXT_FILE,
                        description="Overwrite file",
                        content="wiped\n",
                    ),
                ),
            )
        )
    assert "# user notes" in trans_file.read_text(encoding="utf-8")
    assert revert_adapter_state("trans-adapter").outcomes[0].status == "preserved"

    # 12b. User edits TokenPak-created file -> repeat --default on updates owned value ->
    #      subsequent apply succeeds and --default off returns preserved (not failed).
    ed_cr = tmp_path / "edited_created_reapply.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="ed-cr-reapply",
            summary="Create file with a=1",
            operations=(
                EditOp(
                    target=ed_cr,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a=1",
                    json_path=("a",),
                    value=1,
                ),
            ),
        )
    )
    ed_cr_d = json.loads(ed_cr.read_text(encoding="utf-8"))
    ed_cr_d["user_key"] = "stay"
    ed_cr.write_text(json.dumps(ed_cr_d, indent=2) + "\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="ed-cr-reapply",
            summary="Update a=2",
            operations=(
                EditOp(
                    target=ed_cr,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a=2",
                    json_path=("a",),
                    value=2,
                ),
            ),
        )
    )
    res_ed_cr3 = apply_edit_plan(
        EditPlan(
            adapter_name="ed-cr-reapply",
            summary="Idempotent a=2",
            operations=(
                EditOp(
                    target=ed_cr,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a=2",
                    json_path=("a",),
                    value=2,
                ),
            ),
        )
    )
    assert res_ed_cr3.outcomes[0].status == "unchanged"
    rev_ed_cr = revert_adapter_state("ed-cr-reapply")
    assert rev_ed_cr.outcomes[0].status == "preserved"
    assert json.loads(ed_cr.read_text(encoding="utf-8")) == {"a": 2, "user_key": "stay"}

    # 13. Deleting an absent JSON key on a non-existent file creates NO orphan ownership record,
    #     so a subsequent legitimate apply succeeds cleanly.
    abs_del_file = tmp_path / "absent_delete.json"
    apply_edit_plan(
        EditPlan(
            adapter_name="abs-del-adapter",
            summary="Delete absent key",
            operations=(
                EditOp(
                    target=abs_del_file,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete absent",
                    json_path=("missing",),
                ),
            ),
        )
    )
    abs_del_rec = OwnershipRecord(
        abs_del_file, state_dir=external_state_dir_for(abs_del_file) / "abs-del-adapter"
    ).path
    assert not abs_del_rec.exists()
    apply_edit_plan(
        EditPlan(
            adapter_name="abs-del-adapter",
            summary="Now create file",
            operations=(
                EditOp(
                    target=abs_del_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set real key",
                    json_path=("k",),
                    value=1,
                ),
            ),
        )
    )
    assert revert_adapter_state("abs-del-adapter").outcomes[0].status == "deleted"

    # 14. Created-container-only record after deleting owned key with user sibling is NOT rejected
    #     as unrelated.
    sib_file = tmp_path / "created_container_sibling.json"
    sib_file.write_text('{"root": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="sib-adapter",
            summary="Create nested container",
            operations=(
                EditOp(
                    target=sib_file,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set nested key",
                    json_path=("env", "tpk"),
                    value=1,
                ),
            ),
        )
    )
    sib_data = json.loads(sib_file.read_text(encoding="utf-8"))
    sib_data["env"]["user_sibling"] = 2
    sib_file.write_text(json.dumps(sib_data, indent=2) + "\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="sib-adapter",
            summary="Delete owned key leaving user sibling in created container",
            operations=(
                EditOp(
                    target=sib_file,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete nested key",
                    json_path=("env", "tpk"),
                ),
            ),
        )
    )
    rev_sib = revert_adapter_state("sib-adapter")
    assert rev_sib.outcomes[0].status == "preserved"


def test_uninstall_preserves_modified_or_failed_harness_files_and_hard_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Soft and --hard uninstall never let legacy cleanup strip ANTHROPIC_BASE_URL or touch
    configured companion paths from a preserved or failed harness target, report the preserved
    path clearly, and keep backups AND any ancestor dir of a preserved target intact under --hard.
    """
    from tokenpak.cli.commands import uninstall as uninstall_cmd
    from tokenpak.core.atomic_config_io import external_state_dir_for
    from tokenpak.core.config_ownership import OwnershipRecord
    from tokenpak.core.harness import apply_edit_plan, revert_adapter_state

    tpk_home = _isolate_home(tmp_path, monkeypatch)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    # Also place a preserved target INSIDE tpk_home/companion/codex to prove --hard never
    # recursively deletes an ancestor directory containing a preserved harness target.
    nested_codex_dir = tpk_home / "companion" / "codex"
    nested_codex_dir.mkdir(parents=True, exist_ok=True)
    nested_agents_md = nested_codex_dir / "AGENTS.md"
    nested_agents_md.write_text("# initial\n", encoding="utf-8")
    companion_called: list[str] = []

    class _FakeCompanion:
        name = "gemini"

        def uninstall(self) -> int:
            companion_called.append("gemini")
            return 0

    proxy_stop_calls: list[str] = []

    def _spy_stop_proxy() -> tuple[str, str]:
        proxy_stop_calls.append("stopped")
        return ("noop", "no proxy")

    # Seed proxy-owned home files (config.yaml & monitor.db) to verify --hard NEVER deletes
    # them while a live proxy is intentionally kept running for preserved targets!
    proxy_cfg = tpk_home / "config.yaml"
    proxy_cfg.write_text("proxy: true\n", encoding="utf-8")
    proxy_db = tpk_home / "monitor.db"
    proxy_db.write_bytes(b"sqlite-placeholder")

    # Simulate a LIVE running proxy on the first & retry runs: _check_no_proxy returns FAIL ->
    # uninstall records SKIP, sets proxy_runs=True, and skips ALL hard data purges.
    proxy_is_live = True
    proxy_check_calls: list[str] = []

    def _spy_check_no_proxy() -> tuple[str, str]:
        proxy_check_calls.append("checked")
        if proxy_is_live:
            return ("fail", "a TokenPak proxy still runs")
        return ("noop", "no proxy")

    monkeypatch.setattr("tokenpak.cli.commands.install._settings_path", lambda: settings_path)
    monkeypatch.setattr(uninstall_cmd, "_stop_proxy", _spy_stop_proxy)
    monkeypatch.setattr(uninstall_cmd, "_check_no_proxy", _spy_check_no_proxy)
    monkeypatch.setattr(uninstall_cmd, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall_cmd._installation, "removal_command", lambda: None)

    # 1. Apply harness --default on to Claude settings + nested companion/codex/AGENTS.md,
    #    then user modifies both files.
    apply_edit_plan(
        EditPlan(
            adapter_name="claude-custom",
            summary="Route Claude settings and nested file",
            operations=(
                EditOp(
                    target=settings_path,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set ANTHROPIC_BASE_URL",
                    json_path=("env", "ANTHROPIC_BASE_URL"),
                    value="http://127.0.0.1:8766",
                ),
                EditOp(
                    target=nested_agents_md,
                    kind=EditOpKind.MANAGED_SECTION,
                    description="Add section",
                    content="tpk block",
                    marker_name="tpk-nested",
                ),
            ),
        )
    )
    modified = json.loads(settings_path.read_text(encoding="utf-8"))
    modified["user_added"] = True
    settings_path.write_text(json.dumps(modified, indent=2) + "\n", encoding="utf-8")
    nested_agents_md.write_text("# user edited AGENTS.md\n", encoding="utf-8")
    backups_dir = tpk_home / "companion" / "harnesses" / "backups"
    assert backups_dir.exists() and any(backups_dir.rglob("*"))

    rc = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[_FakeCompanion()],
    )
    assert rc == 1
    # Preserved files stay untouched, legacy teardowns & _stop_proxy skipped, live proxy DB/config
    # survive intact, and backups & ancestor dir survive.
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8766"
    assert after["user_added"] is True
    assert nested_agents_md.read_text(encoding="utf-8") == "# user edited AGENTS.md\n"
    assert companion_called == [], "legacy companion teardown must be skipped on preserved harness"
    assert proxy_stop_calls == [], "proxy must not be stopped while routed files were preserved"
    assert len(proxy_check_calls) == 1
    assert proxy_cfg.is_file(), "config.yaml must NOT be deleted while proxy is running"
    assert proxy_db.is_file(), "monitor.db must NOT be deleted while proxy is running"
    assert backups_dir.exists() and any(backups_dir.rglob("*"))

    # 1a. Unrelated adapter B applying & reverting another key on settings_path MUST NOT clear
    #     adapter claude-custom's entry in preserved.json!
    apply_edit_plan(
        EditPlan(
            adapter_name="other-adapter",
            summary="Set unrelated key",
            operations=(
                EditOp(
                    target=settings_path,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set other_key",
                    json_path=("other_key",),
                    value="v",
                ),
            ),
        )
    )
    assert revert_adapter_state("other-adapter").outcomes[0].status == "restored_exact"
    from tokenpak.core.harness import HarnessError, list_preserved_harness_entries

    assert ("claude-custom", str(settings_path)) in list_preserved_harness_entries(), (
        "unrelated adapter revert must not clear claude-custom's preserved settings_path entry"
    )
    # Retrying --hard uninstall AFTER unrelated adapter B reverted STILL protects everything!
    rc_retry = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[_FakeCompanion()],
    )
    assert rc_retry == 1
    assert json.loads(settings_path.read_text(encoding="utf-8"))["env"]["ANTHROPIC_BASE_URL"] == (
        "http://127.0.0.1:8766"
    )
    assert nested_agents_md.read_text(encoding="utf-8") == "# user edited AGENTS.md\n"
    assert proxy_cfg.is_file() and proxy_db.is_file()
    assert companion_called == []
    assert proxy_stop_calls == []
    assert backups_dir.exists() and any(backups_dir.rglob("*"))

    # 1a-stopped: When the proxy IS stopped, non-protected home state (config.yaml AND monitor.db)
    #             purges while backups & preserved ancestor dir stay protected!
    proxy_is_live = False
    rc_stopped = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[_FakeCompanion()],
    )
    assert rc_stopped == 1
    assert not proxy_cfg.exists()
    assert not proxy_db.exists()
    assert nested_agents_md.read_text(encoding="utf-8") == "# user edited AGENTS.md\n"
    assert backups_dir.exists() and any(backups_dir.rglob("*"))

    # 1a-validation: Malformed preserved.json (corrupt JSON, relative path, OS-valid absolute
    #                path containing NUL, lone surrogate, invalid adapter name) fails closed
    #                in list_preserved_harness_entries, revert_adapter_state (before touching
    #                client files), AND end-to-end run_uninstall(--hard)!
    pres_path = tpk_home / "companion" / "harnesses" / "preserved.json"
    saved_pres_bytes = pres_path.read_bytes()
    nul_abs_target = json.dumps(str(tmp_path / "abs\x00bad")).encode("utf-8")
    surrogate_abs_target = json.dumps(str(tmp_path / "abs_surr")).encode("utf-8")[:-1] + b'\\ud800"'
    bad_pres_payloads = (
        b"{bad json",
        b'{"version": 1, "entries": [{"adapter": "a", "target": "relative/path.json"}]}',
        b'{"version": 1, "entries": [{"adapter": "a", "target": ' + nul_abs_target + b"}]}",
        b'{"version": 1, "entries": [{"adapter": "a", "target": ' + surrogate_abs_target + b"}]}",
        b'{"version": 1, "entries": [{"adapter": "../bad", "target": '
        + json.dumps(str(settings_path)).encode("utf-8")
        + b"}]}",
    )
    probe_client = tmp_path / "preserved_guard_probe.json"
    probe_client.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="malformed-guard",
            summary="Set probe key",
            operations=(
                EditOp(
                    target=probe_client,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value=1,
                ),
            ),
        )
    )
    probe_before_bytes = probe_client.read_bytes()
    proxy_cfg.write_text("proxy: true\n", encoding="utf-8")
    for bad_pres in bad_pres_payloads:
        pres_path.write_bytes(bad_pres)
        with pytest.raises(HarnessError):
            list_preserved_harness_entries()
        with pytest.raises(HarnessError):
            revert_adapter_state("malformed-guard")
        assert probe_client.read_bytes() == probe_before_bytes
        rc_bad_pres = uninstall_cmd.run_uninstall(
            soft=False,
            hard=True,
            yes=True,
            dry_run=False,
            keep_data=False,
            output_json=True,
            teardowns=[_FakeCompanion()],
        )
        assert rc_bad_pres == 1
        assert proxy_cfg.is_file(), "hard purge must fail closed on malformed preserved.json"
        assert probe_client.read_bytes() == probe_before_bytes
    pres_path.write_bytes(saved_pres_bytes)
    assert revert_adapter_state("malformed-guard").outcomes[0].status == "restored_exact"

    # 1a-prune: Manually deleting preserved files and calling revert_adapter_state prunes
    #           the stale entries cleanly so preserved.json is unlinked.
    settings_path.unlink()
    nested_agents_md.unlink()
    rev_pruned = revert_adapter_state("claude-custom")
    assert all(o.status == "already_absent" for o in rev_pruned.outcomes)
    assert not pres_path.exists()
    # Restore files for part 1b/2 below.
    settings_path.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    nested_agents_md.parent.mkdir(parents=True, exist_ok=True)
    nested_agents_md.write_text("# user edited AGENTS.md\n", encoding="utf-8")

    # 1b. Corrupt unrelated manifest causes list_applied_harness_adapters() to fail ->
    #     --hard MUST skip ALL hard deletes (keeping companion/codex/AGENTS.md intact!).
    corrupt_manifest = tpk_home / "companion" / "harnesses" / "applied" / "broken.json"
    corrupt_manifest.parent.mkdir(parents=True, exist_ok=True)
    corrupt_manifest.write_text("{corrupt", encoding="utf-8")
    rc_corrupt = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[_FakeCompanion()],
    )
    assert rc_corrupt == 1
    assert nested_agents_md.read_text(encoding="utf-8") == "# user edited AGENTS.md\n"
    corrupt_manifest.unlink()

    # 2. Failed harness revert also blocks legacy _unroute_settings & companion teardown.
    settings_path.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="claude-fail-revert",
            summary="Route Claude settings",
            operations=(
                EditOp(
                    target=settings_path,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set ANTHROPIC_BASE_URL",
                    json_path=("env", "ANTHROPIC_BASE_URL"),
                    value="http://127.0.0.1:8766",
                ),
            ),
        )
    )
    rec_path = OwnershipRecord(
        settings_path, state_dir=external_state_dir_for(settings_path) / "claude-fail-revert"
    ).path
    rec_path.unlink()  # Missing ownership record causes revert to fail closed.
    rc2 = uninstall_cmd.run_uninstall(
        soft=True,
        hard=False,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[_FakeCompanion()],
    )
    assert rc2 == 1
    after2 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after2["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8766"
    assert companion_called == []


def test_permission_guard_toml_yaml_cyclic_surrogates_and_path_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify Python 3.10 TOML/tomli + comment headers + \\U escapes, multi-doc & cyclic YAML,
    linear prefix stripping, lone-surrogate & non-object JSON validation, deep planned value
    JSON error handling, symlink-loop safety, Windows case identity, and junction refusal.
    """
    import builtins
    import os as _os
    import stat as _stat
    import time as _time

    from tokenpak.core.atomic_config_io import (
        SymlinkRefusedError,
        _serialize_json_object,
        parse_json_object_bytes,
    )
    from tokenpak.core.harness import (
        _assert_no_symlink_in_path,
        _op_touches_permission_tier,
        _strip_yaml_key_prefixes,
        apply_edit_plan,
        detect_shared_clients,
        revert_adapter_state,
    )

    tpk_home = _isolate_home(tmp_path, monkeypatch)

    # 1. Python 3.10 TOML/scanner cases (even with tomllib blocked!).
    real_import = builtins.__import__

    def _no_tomllib(name, *args, **kwargs):
        if name == "tomllib":
            raise ImportError("simulated Python 3.10")
        return real_import(name, *args, **kwargs)

    toml_cases = (
        '"sandbox\\U0000005Fmode" = "danger-full-access"\n',
        '["perm\\U00000069ssions"]\nallow = ["Bash"]\n',
        "[permissions] # comment\nallow = []\n",
        "[[permissions]] # comment\nallow = []\n",
        'a = { "approval\\U0000005Fpolicy" = "never" }\n',
    )
    for kind in (EditOpKind.TEXT_FILE, EditOpKind.MANAGED_SECTION):
        for payload in toml_cases:
            op = EditOp(
                target=tmp_path / "config.toml",
                kind=kind,
                description="TOML permission test",
                content=payload,
            )
            with patch("builtins.__import__", side_effect=_no_tomllib):
                assert _op_touches_permission_tier(op) is True, f"missed {payload!r} ({kind})"
            # Also verify fallback scanner catches them even without tomli.
            with patch("tokenpak.core.harness._parse_toml_docs", return_value=[]):
                assert _op_touches_permission_tier(op) is True, f"scanner missed {payload!r}"

    # 2. Multi-document YAML (51 documents to catch GC id reuse) & cyclic YAML aliases
    #    (in a reaped child subprocess) + alias fan-out terminate in linear time.
    filler_doc = "\n".join(f"k_{i}: v_{i}" for i in range(50))
    for final_doc in ('"perm\\x69ssions": x\n', "? permissions\n: x\n"):
        many_docs = "\n---\n".join([filler_doc] * 50 + [final_doc])
        for kind in (EditOpKind.TEXT_FILE, EditOpKind.MANAGED_SECTION):
            assert (
                _op_touches_permission_tier(
                    EditOp(
                        target=tmp_path / "many.yaml",
                        kind=kind,
                        description="51-doc YAML",
                        content=many_docs,
                    )
                )
                is True
            )

    # Run cyclic YAML probe in a real child subprocess so a hang is killed and reaped.
    import subprocess as _subprocess
    import sys as _sys

    proc = _subprocess.run(
        [
            _sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "from tokenpak.core.harness import EditOp, EditOpKind, _op_touches_permission_tier; "
                "op = EditOp(target=Path('cyclic.yaml'), kind=EditOpKind.TEXT_FILE, "
                "description='cyclic', content='x: &a [*a]\\n'); "
                "assert _op_touches_permission_tier(op) is False"
            ),
        ],
        timeout=10.0,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    fanout_yaml = (
        "a: &a [1, 1]\n"
        "b: &b [*a, *a]\n"
        "c: &c [*b, *b]\n"
        "d: &d [*c, *c]\n"
        "e: &e [*d, *d]\n"
        "f: &f [*e, *e]\n"
        "g: &g [*f, *f]\n"
        "h: &h [*g, *g]\n"
        "i: &i [*h, *h]\n"
        "j: &j [*i, *i]\n"
    )
    t1 = _time.monotonic()
    assert (
        _op_touches_permission_tier(
            EditOp(
                target=tmp_path / "fanout.yaml",
                kind=EditOpKind.TEXT_FILE,
                description="Fanout YAML",
                content=fanout_yaml,
            )
        )
        is False
    )
    assert _time.monotonic() - t1 < 1.0

    # 3. Linear O(n) YAML prefix stripper (80k prefixes completes quickly).
    t2 = _time.monotonic()
    assert _strip_yaml_key_prefixes("- " * 80000 + "ok") == "ok"
    assert _time.monotonic() - t2 < 0.5

    # 4. Escaped lone surrogates (when reject_unencodable=True), trust.json surrogates,
    #    & non-object roots rejected cleanly.
    with pytest.raises(ValueError, match="UTF-8"):
        parse_json_object_bytes(
            b'{"a": "\\ud800"}', tmp_path / "surr.json", reject_unencodable=True
        )
    with pytest.raises(ValueError, match="JSON object"):
        _serialize_json_object(tmp_path / "arr.json", [1, 2, 3])  # type: ignore[arg-type]
    surr_trust = tmp_path / "surr_trust.json"
    surr_trust.write_bytes(
        b'{"version": 1, "trusted": {"ext": {"distribution": "pkg", '
        b'"entry_point_value": "m:a", "approved_at": "\\ud800"}}}'
    )
    assert (
        HarnessTrustStore(surr_trust).is_trusted("ext", distribution="pkg", entry_point_value="m:a")
        is False
    )

    # 5. Deep 1200-level planned value & bad adapter return emit valid JSON + exit 2.
    deep_val: Any = "leaf"
    for _ in range(1200):
        deep_val = {"n": deep_val}
    deep_cfg = tmp_path / "deep_planned.json"
    deep_cfg.write_text("{}\n", encoding="utf-8")

    class _DeepAdapter(_DemoHarnessAdapter):
        def plan(self, req):
            return EditPlan(
                adapter_name=self.profile.name,
                summary="Deep value",
                operations=(
                    EditOp(
                        target=deep_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Deep",
                        json_path=("nested",),
                        value=deep_val,
                    ),
                ),
            )

    class _BadPlanAdapter(_DemoHarnessAdapter):
        def plan(self, req):
            return "not-an-edit-plan"  # type: ignore[return-value]

        def inspect(self):
            raise RuntimeError("boom inspect")

    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tpk_home / "trust.json"),
        entry_points_fn=lambda **_: (),
    )
    registry.register_builtin(_DeepAdapter(name="deep-plan", target_file=deep_cfg))
    registry.register_builtin(_BadPlanAdapter(name="bad-plan", target_file=deep_cfg))
    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=registry):
        rc_deep = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "deep-plan", "--default", "on", "--json"])
        )
        assert rc_deep == 2
        deep_out = json.loads(capsys.readouterr().out)
        assert deep_out["ok"] is False

        rc_bad_plan = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "bad-plan", "--default", "on", "--json"])
        )
        assert rc_bad_plan == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False

        rc_bad_insp = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "bad-plan", "--default", "status", "--json"])
        )
        assert rc_bad_insp == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False

        # Malformed inspect() return (None) & failing list_entries() also emit valid JSON + exit 2.
        class _NoneInspectAdapter(_DemoHarnessAdapter):
            def inspect(self):
                return None  # type: ignore[return-value]

        registry.register_builtin(_NoneInspectAdapter(name="none-insp", target_file=deep_cfg))
        rc_none_insp = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "none-insp", "--default", "status", "--json"])
        )
        assert rc_none_insp == 2
        assert json.loads(capsys.readouterr().out)["ok"] is False

        with patch.object(registry, "list_entries", side_effect=RuntimeError("discover boom")):
            rc_disc = integrate_cmd.run_integrate(
                parser.parse_args(["integrate", "none-insp", "--default", "status", "--json"])
            )
            assert rc_disc == 2
            assert json.loads(capsys.readouterr().out)["ok"] is False

        # Existing-manifest --default off --json rejects non-finite NaN / serialization errors -> exit 2 + JSON.
        nan_m = tpk_home / "companion" / "harnesses" / "applied" / "nan-off.json"
        nan_m.parent.mkdir(parents=True, exist_ok=True)
        nan_m.write_text("{}", encoding="utf-8")

        class _NanRes:
            adapter_name = "nan-off"
            outcomes = ()
            warnings = (float("nan"),)

        with patch("tokenpak.core.harness.revert_adapter_state", return_value=_NanRes()):
            rc_nan = integrate_cmd.run_integrate(
                parser.parse_args(["integrate", "nan-off", "--default", "off", "--json"])
            )
            assert rc_nan == 2
            assert json.loads(capsys.readouterr().out)["ok"] is False
        nan_m.unlink()

        # PermissionError in --default off --json manifest lookup emits valid JSON + exit 2.
        with patch(
            "tokenpak.core.harness._manifest_path_for",
            side_effect=PermissionError("denied"),
        ):
            rc_perm = integrate_cmd.run_integrate(
                parser.parse_args(["integrate", "perm-off", "--default", "off", "--json"])
            )
            assert rc_perm == 2
            assert json.loads(capsys.readouterr().out)["ok"] is False

    # 6. Symlink loop RuntimeError does not escape detect_shared_clients.
    with patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")):
        assert detect_shared_clients(tmp_path / "loop_target.json") == ()

    # 7. Windows junction reparse point refused by _assert_no_symlink_in_path.
    junc_dir = tmp_path / "junc_parent"
    junc_dir.mkdir()
    junc_target = junc_dir / "settings.json"

    class _FakeJunctionStat:
        st_file_attributes = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        st_reparse_tag = getattr(_stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)

    real_os_lstat = _os.lstat

    def _fake_junction_lstat(p, *a, **kw):
        if Path(p) == junc_dir:
            return _FakeJunctionStat()
        return real_os_lstat(p, *a, **kw)

    with (
        patch("tokenpak.core.harness._is_windows", return_value=True),
        patch("tokenpak.core.harness.os.lstat", side_effect=_fake_junction_lstat),
        pytest.raises(SymlinkRefusedError),
    ):
        _assert_no_symlink_in_path(junc_target)

    # 8. Case-variant target paths unify into a single manifest entry on case-folding platforms.
    from tokenpak.core.harness import _group_ops_by_target, _target_identity_key

    case_dir = tmp_path / "case_id"
    case_dir.mkdir()
    lower_cfg = case_dir / "settings.json"
    upper_cfg = case_dir / "Settings.json"
    lower_cfg.write_text('{"init": 1}\n', encoding="utf-8")
    with patch("tokenpak.core.harness.os.path.normcase", side_effect=lambda s: s.lower()):
        assert _target_identity_key(lower_cfg) == _target_identity_key(upper_cfg)
        grouped = _group_ops_by_target(
            (
                EditOp(
                    target=lower_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="k1",
                    json_path=("k1",),
                    value=1,
                ),
                EditOp(
                    target=upper_cfg,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="k2",
                    json_path=("k2",),
                    value=2,
                ),
            )
        )
        assert len(grouped) == 1
    if upper_cfg.exists():
        # Case-insensitive filesystem (Windows/macOS): verify full end-to-end single manifest entry.
        apply_edit_plan(
            EditPlan(
                adapter_name="case-adapter",
                summary="Set k1",
                operations=(
                    EditOp(
                        target=lower_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k1",
                        json_path=("k1",),
                        value=1,
                    ),
                ),
            )
        )
        apply_edit_plan(
            EditPlan(
                adapter_name="case-adapter",
                summary="Set k2",
                operations=(
                    EditOp(
                        target=upper_cfg,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set k2",
                        json_path=("k2",),
                        value=2,
                    ),
                ),
            )
        )
        case_manifest = json.loads(
            (tpk_home / "companion" / "harnesses" / "applied" / "case-adapter.json").read_text(
                encoding="utf-8"
            )
        )
        assert len(case_manifest["targets"]) == 1
        rev_case = revert_adapter_state("case-adapter")
        assert rev_case.outcomes[0].status == "restored_exact"
        assert lower_cfg.read_text(encoding="utf-8") == '{"init": 1}\n'


def test_preservation_crash_safety_delete_only_verification_pid_liveness_and_cli_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify crash-safe preservation persistence, delete-only manifest live-content checks,
    recorded PID proxy detection under --hard, SET->DELETE->SET descendant handling,
    package-retention priority, and unregistered-adapter CLI pruning.
    """
    import hashlib
    from types import SimpleNamespace

    from tokenpak.cli.commands import integrate as integrate_cmd
    from tokenpak.cli.commands import uninstall as uninstall_cmd
    from tokenpak.core import harness as harness_mod
    from tokenpak.core.atomic_config_io import external_state_dir_for
    from tokenpak.core.config_ownership import OwnershipRecord
    from tokenpak.core.harness import (
        apply_edit_plan,
        list_preserved_harness_entries,
        revert_adapter_state,
    )
    from tokenpak.core.runtime import lifecycle

    tpk_home = _isolate_home(tmp_path, monkeypatch)

    # 1. Crash-safe preservation persistence: injected failure in _update_preserved_targets
    #    retains BOTH the manifest and ownership record so a retry protects the client file.
    crash_target = tmp_path / "crash_preserved.json"
    crash_target.write_text('{"base": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="crash-adp",
            summary="Set key",
            operations=(
                EditOp(
                    target=crash_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set k",
                    json_path=("k",),
                    value="v",
                ),
            ),
        )
    )
    crash_target.write_text('{"base": 1, "k": "v", "user": true}\n', encoding="utf-8")
    crash_manifest = tpk_home / "companion" / "harnesses" / "applied" / "crash-adp.json"
    crash_rec = OwnershipRecord(
        crash_target, state_dir=external_state_dir_for(crash_target) / "crash-adp"
    ).path
    real_update_preserved = harness_mod._update_preserved_targets

    def _boom_preserved(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(harness_mod, "_update_preserved_targets", _boom_preserved)
    with pytest.raises(OSError, match="disk full"):
        revert_adapter_state("crash-adp")
    assert crash_manifest.is_file(), "manifest must remain intact if preserved.json write fails"
    assert crash_rec.is_file(), "ownership record must remain intact if preserved.json write fails"

    monkeypatch.setattr(harness_mod, "_update_preserved_targets", real_update_preserved)
    rev_ok = revert_adapter_state("crash-adp")
    assert rev_ok.outcomes[0].status == "preserved"
    assert ("crash-adp", str(crash_target)) in list_preserved_harness_entries()
    assert not crash_manifest.exists()
    assert not crash_rec.exists()

    # 2. Live recorded proxy.pid on a non-default port protects all four --hard data files
    #    even when _check_no_proxy() returns NOOP (because selected_port() has no listener),
    #    and package-removal SKIP message prioritizes preserved files over proxy_runs.
    for fname, content in (
        ("config.yaml", "proxy: true\n"),
        ("monitor.db", "sqlite-monitor"),
        ("telemetry.db", "sqlite-telemetry"),
        ("license.json", '{"tier":"free"}\n'),
    ):
        (tpk_home / fname).write_text(content, encoding="utf-8")
    (tpk_home / "proxy.pid").write_text("98765\n", encoding="utf-8")

    fake_pkg = SimpleNamespace(
        text="uv tool uninstall tokenpak",
        problem="",
        first="",
        argv=["uv", "tool", "uninstall", "tokenpak"],
    )
    monkeypatch.setattr(uninstall_cmd, "_stop_proxy", lambda: ("noop", "should be skipped"))
    monkeypatch.setattr(uninstall_cmd, "_check_no_proxy", lambda: ("noop", "nothing on 8766"))
    monkeypatch.setattr(uninstall_cmd, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall_cmd._installation, "removal_command", lambda: fake_pkg)
    monkeypatch.setattr(lifecycle, "pid_alive", lambda pid: pid == 98765)

    # Dry-run includes preserved path in plan detail.
    capsys.readouterr()
    rc_dry = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=True,
        keep_data=False,
        output_json=True,
        teardowns=[],
    )
    assert rc_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    pres_dry_ops = [o for o in dry_payload["operations"] if "preserved" in o["op"].lower()]
    assert pres_dry_ops and str(crash_target) in pres_dry_ops[0]["detail"]

    # Real --hard run skips all four data files and prioritizes preserved-files package message.
    capsys.readouterr()
    rc_pid = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[],
    )
    assert rc_pid == 1
    pid_payload = json.loads(capsys.readouterr().out)
    assert pid_payload["errors"] >= 1
    prior = next(op for op in pid_payload["operations"] if "preserved" in op["op"])
    assert prior["outcome"] == "fail"
    assert str(crash_target) in prior["detail"] and "Back up" in prior["detail"]
    for fname in ("config.yaml", "monitor.db", "telemetry.db", "license.json"):
        assert (tpk_home / fname).is_file(), f"{fname} must survive while recorded PID is alive"
    pkg_ops = [o for o in pid_payload["operations"] if o["op"] == fake_pkg.text]
    assert pkg_ops and pkg_ops[0]["outcome"] == "skip"
    assert "preserved modified client files" in pkg_ops[0]["detail"]

    # 3. CLI `--default off` prunes preserved.json even when the adapter is NOT registered
    #    and its manifest is already gone, after the user manually deletes the file.
    crash_target.unlink()
    capsys.readouterr()
    rc_cli_prune = integrate_cmd.run_integrate(
        build_parser().parse_args(["integrate", "crash-adp", "--default", "off", "--json"])
    )
    assert rc_cli_prune == 0
    prune_payload = json.loads(capsys.readouterr().out)
    assert prune_payload["ok"] is True
    assert prune_payload["outcomes"][0]["status"] == "already_absent"
    assert list_preserved_harness_entries() == ()

    # 3b. Pruning also works when the same adapter STILL has a separate retained failed manifest
    #     target alongside a manually deleted preserved target.
    fail_tgt = tmp_path / "retained_fail.json"
    fail_tgt.write_text('{"init": 1}\n', encoding="utf-8")
    absent_pres_tgt = tmp_path / "absent_pres.json"
    absent_pres_tgt.write_text('{"init": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="mixed-adp",
            summary="Edit two targets",
            operations=(
                EditOp(
                    target=fail_tgt,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
                EditOp(
                    target=absent_pres_tgt,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        )
    )
    # Preserve absent_pres_tgt and corrupt fail_tgt's ownership record so fail_tgt fails revert.
    absent_pres_tgt.write_text('{"init": 1, "b": 2, "user": 1}\n', encoding="utf-8")
    OwnershipRecord(
        fail_tgt, state_dir=external_state_dir_for(fail_tgt) / "mixed-adp"
    ).path.unlink()
    rev_mixed_1 = revert_adapter_state("mixed-adp")
    assert {o.status for o in rev_mixed_1.outcomes} == {"failed", "preserved"}
    assert ("mixed-adp", str(absent_pres_tgt)) in list_preserved_harness_entries()
    # Now user manually deletes absent_pres_tgt while fail_tgt still fails in manifest.
    absent_pres_tgt.unlink()
    rev_mixed_2 = revert_adapter_state("mixed-adp")
    assert {o.status for o in rev_mixed_2.outcomes} == {"failed", "already_absent"}
    assert ("mixed-adp", str(absent_pres_tgt)) not in list_preserved_harness_entries()

    # 4. Delete-only pre-existing JSON manifest verification (committed AND pending):
    #    valid delete reverts cleanly; contradictory live key or bogus value_sha256 fails closed.
    del_valid = tmp_path / "del_only_valid.json"
    del_valid.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="del-valid",
            summary="Set temp",
            operations=(
                EditOp(
                    target=del_valid,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set tmp",
                    json_path=("tmp",),
                    value="x",
                ),
            ),
        )
    )
    apply_edit_plan(
        EditPlan(
            adapter_name="del-valid",
            summary="Delete temp",
            operations=(
                EditOp(
                    target=del_valid,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete tmp",
                    json_path=("tmp",),
                ),
            ),
        )
    )
    assert not OwnershipRecord(
        del_valid, state_dir=external_state_dir_for(del_valid) / "del-valid"
    ).path.exists()
    assert revert_adapter_state("del-valid").outcomes[0].status == "restored_exact"
    assert del_valid.read_text(encoding="utf-8") == '{"keep": 1}\n'

    for mode_variant in (
        "committed_present",
        "committed_bogus_digest",
        "pending_present",
        "pending_bogus_digest",
    ):
        adp = f"del-{mode_variant.replace('_', '-')}"
        tgt = tmp_path / f"{mode_variant}.json"
        tgt.write_text('{"keep": 1}\n', encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="Set tmp",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set tmp",
                        json_path=("tmp",),
                        value="x",
                    ),
                ),
            )
        )
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="Delete tmp",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_DELETE_PATH,
                        description="Delete tmp",
                        json_path=("tmp",),
                    ),
                ),
            )
        )
        mpath = tpk_home / "companion" / "harnesses" / "applied" / f"{adp}.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        entry = mdata["targets"][0]
        if "present" in mode_variant:
            tgt.write_text('{"keep": 1, "tmp": "still-here"}\n', encoding="utf-8")
            live_sha = hashlib.sha256(tgt.read_bytes()).hexdigest()
            bad_op = {"kind": "json_delete_path", "json_path": ["tmp"]}
        else:
            live_sha = hashlib.sha256(tgt.read_bytes()).hexdigest()
            bad_op = {"kind": "json_delete_path", "json_path": ["tmp"], "value_sha256": "a" * 64}
        if mode_variant.startswith("committed"):
            entry["post_sha256"] = live_sha
            entry["ops"] = [bad_op]
        else:
            entry["post_sha256"] = None
            entry["ops"] = []
            entry["pending_post_sha256"] = live_sha
            entry["pending_ops"] = [bad_op]
        mpath.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")
        before_bytes = tgt.read_bytes()
        rev_bad = revert_adapter_state(adp)
        assert rev_bad.outcomes[0].status == "failed", f"{mode_variant} must fail closed"
        assert tgt.read_bytes() == before_bytes

    # 5. SET a -> DELETE a -> SET a.child reverts cleanly on BOTH created and pre-existing files.
    for is_created, fname in ((True, "seq_created.json"), (False, "seq_preexisting.json")):
        adp = "seq-created" if is_created else "seq-pre"
        tgt = tmp_path / fname
        if not is_created:
            tgt.write_text('{"keep": 1}\n', encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="SET a",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set a",
                        json_path=("a",),
                        value={"old": 1},
                    ),
                ),
            )
        )
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="DELETE a",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_DELETE_PATH,
                        description="Delete a",
                        json_path=("a",),
                    ),
                ),
            )
        )
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="SET a.child",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set a.child",
                        json_path=("a", "child"),
                        value="new",
                    ),
                ),
            )
        )
        rev_seq = revert_adapter_state(adp)
        if is_created:
            assert rev_seq.outcomes[0].status == "deleted"
            assert not tgt.exists()
        else:
            assert rev_seq.outcomes[0].status == "restored_exact"
            assert tgt.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 6. Post-record.save() KeyboardInterrupt recovery across all 4 apply shapes:
    #    (a) initial apply existing file, (b) initial apply created file,
    #    (c) second apply existing file, (d) delete last owned key on existing file.
    real_write_json = harness_mod.write_json_object

    def _run_interrupted_after_record_save(plan: EditPlan, manifest_path: Path) -> None:
        manifest_writes = 0

        def _interrupt_on_commit(path, *args, **kwargs):
            nonlocal manifest_writes
            if Path(path) == manifest_path:
                manifest_writes += 1
                if manifest_writes == 2:
                    raise KeyboardInterrupt("simulated kill after record.save()")
            return real_write_json(path, *args, **kwargs)

        monkeypatch.setattr(harness_mod, "write_json_object", _interrupt_on_commit)
        try:
            with pytest.raises(KeyboardInterrupt):
                apply_edit_plan(plan)
        finally:
            monkeypatch.setattr(harness_mod, "write_json_object", real_write_json)

    # 6a. Initial apply, existing file.
    p6a = tmp_path / "post_save_6a.json"
    p6a.write_text('{"keep": 1}\n', encoding="utf-8")
    m6a = tpk_home / "companion" / "harnesses" / "applied" / "post-save-6a.json"
    _run_interrupted_after_record_save(
        EditPlan(
            adapter_name="post-save-6a",
            summary="Set a",
            operations=(
                EditOp(
                    target=p6a,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
            ),
        ),
        m6a,
    )
    assert OwnershipRecord(
        p6a, state_dir=external_state_dir_for(p6a) / "post-save-6a"
    ).path.is_file()
    assert revert_adapter_state("post-save-6a").outcomes[0].status == "restored_exact"
    assert p6a.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 6b. Initial apply, created file.
    p6b = tmp_path / "post_save_6b.json"
    m6b = tpk_home / "companion" / "harnesses" / "applied" / "post-save-6b.json"
    _run_interrupted_after_record_save(
        EditPlan(
            adapter_name="post-save-6b",
            summary="Create file",
            operations=(
                EditOp(
                    target=p6b,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
            ),
        ),
        m6b,
    )
    assert OwnershipRecord(
        p6b, state_dir=external_state_dir_for(p6b) / "post-save-6b"
    ).path.is_file()
    assert revert_adapter_state("post-save-6b").outcomes[0].status == "deleted"
    assert not p6b.exists()

    # 6c. Second apply, existing file.
    p6c = tmp_path / "post_save_6c.json"
    p6c.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="post-save-6c",
            summary="Set a",
            operations=(
                EditOp(
                    target=p6c,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
            ),
        )
    )
    m6c = tpk_home / "companion" / "harnesses" / "applied" / "post-save-6c.json"
    _run_interrupted_after_record_save(
        EditPlan(
            adapter_name="post-save-6c",
            summary="Set b",
            operations=(
                EditOp(
                    target=p6c,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set b",
                    json_path=("b",),
                    value=2,
                ),
            ),
        ),
        m6c,
    )
    assert revert_adapter_state("post-save-6c").outcomes[0].status == "restored_exact"
    assert p6c.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 6d. Delete last owned key, existing file (record.save() unlinks .owned.json).
    p6d = tmp_path / "post_save_6d.json"
    p6d.write_text('{"keep": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="post-save-6d",
            summary="Set a",
            operations=(
                EditOp(
                    target=p6d,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set a",
                    json_path=("a",),
                    value=1,
                ),
            ),
        )
    )
    m6d = tpk_home / "companion" / "harnesses" / "applied" / "post-save-6d.json"
    _run_interrupted_after_record_save(
        EditPlan(
            adapter_name="post-save-6d",
            summary="Delete a",
            operations=(
                EditOp(
                    target=p6d,
                    kind=EditOpKind.JSON_DELETE_PATH,
                    description="Delete a",
                    json_path=("a",),
                ),
            ),
        ),
        m6d,
    )
    assert not OwnershipRecord(
        p6d, state_dir=external_state_dir_for(p6d) / "post-save-6d"
    ).path.exists()
    assert revert_adapter_state("post-save-6d").outcomes[0].status == "restored_exact"
    assert p6d.read_text(encoding="utf-8") == '{"keep": 1}\n'

    # 7. Mixed restored + preserved targets when preserved.json write fails:
    #    already-restored target is pruned from the retained manifest so retry ONLY
    #    preserves the genuinely modified target.
    mix_restored = tmp_path / "mix_restored.json"
    mix_modified = tmp_path / "mix_modified.json"
    mix_restored.write_text('{"orig": 1}\n', encoding="utf-8")
    mix_modified.write_text('{"orig": 2}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="mix-crash",
            summary="Edit two targets",
            operations=(
                EditOp(
                    target=mix_modified,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set m",
                    json_path=("m",),
                    value=1,
                ),
                EditOp(
                    target=mix_restored,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set r",
                    json_path=("r",),
                    value=1,
                ),
            ),
        )
    )
    mix_modified.write_text('{"orig": 2, "m": 1, "user": true}\n', encoding="utf-8")
    monkeypatch.setattr(harness_mod, "_update_preserved_targets", _boom_preserved)
    with pytest.raises(OSError, match="disk full"):
        revert_adapter_state("mix-crash")
    assert mix_restored.read_text(encoding="utf-8") == '{"orig": 1}\n'
    monkeypatch.setattr(harness_mod, "_update_preserved_targets", real_update_preserved)
    rev_mix_retry = revert_adapter_state("mix-crash")
    assert len(rev_mix_retry.outcomes) == 1
    assert rev_mix_retry.outcomes[0].target == mix_modified
    assert rev_mix_retry.outcomes[0].status == "preserved"
    assert list_preserved_harness_entries() == (("mix-crash", str(mix_modified)),)
    mix_modified.unlink()
    assert revert_adapter_state("mix-crash").outcomes[0].status == "already_absent"
    assert list_preserved_harness_entries() == ()

    # 8. Direct prior-delete-only pending branch (valid recovery AND tampered rejection).
    for variant in ("valid", "tampered_present", "tampered_digest"):
        adp = f"prior-del-{variant.replace('_', '-')}"
        tgt = tmp_path / f"prior_del_{variant}.json"
        tgt.write_text('{"keep": 1}\n', encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="Set tmp",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set tmp",
                        json_path=("tmp",),
                        value="x",
                    ),
                ),
            )
        )
        apply_edit_plan(
            EditPlan(
                adapter_name=adp,
                summary="Delete tmp",
                operations=(
                    EditOp(
                        target=tgt,
                        kind=EditOpKind.JSON_DELETE_PATH,
                        description="Delete tmp",
                        json_path=("tmp",),
                    ),
                ),
            )
        )
        # Keep committed ops=[DELETE tmp] and post_sha256 intact (no .owned.json on disk!),
        # and simulate a 2nd apply interrupted before record.save().
        mpath = tpk_home / "companion" / "harnesses" / "applied" / f"{adp}.json"
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        entry = mdata["targets"][0]
        assert entry["post_sha256"] and entry["ops"][0]["kind"] == "json_delete_path"
        if variant == "valid":
            tgt.write_text('{"keep": 1, "b": 2}\n', encoding="utf-8")
            entry["pending_post_sha256"] = hashlib.sha256(tgt.read_bytes()).hexdigest()
            entry["pending_ops"] = [
                {
                    "kind": "json_set_path",
                    "json_path": ["b"],
                    "value_sha256": harness_mod.value_digest(2),
                }
            ]
        elif variant == "tampered_present":
            tgt.write_text('{"keep": 1, "tmp": "back"}\n', encoding="utf-8")
            entry["pending_post_sha256"] = hashlib.sha256(tgt.read_bytes()).hexdigest()
            entry["pending_ops"] = [{"kind": "json_delete_path", "json_path": ["tmp"]}]
        else:
            # Mutate file so live bytes match pending_post_sha256 (not committed post_sha256).
            tgt.write_text('{"keep": 1, "b": 2}\n', encoding="utf-8")
            entry["pending_post_sha256"] = hashlib.sha256(tgt.read_bytes()).hexdigest()
            entry["pending_ops"] = [
                {"kind": "json_delete_path", "json_path": ["tmp"], "value_sha256": "b" * 64}
            ]
        mpath.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")
        before = tgt.read_bytes()
        rev_p = revert_adapter_state(adp)
        if variant == "valid":
            assert rev_p.outcomes[0].status == "restored_exact"
            assert tgt.read_text(encoding="utf-8") == '{"keep": 1}\n'
        else:
            assert rev_p.outcomes[0].status == "failed"
            assert tgt.read_bytes() == before

    # 9. _check_recorded_proxy_alive edge cases: non-UTF-8 (UTF-16), unreadable PID file
    #    (PermissionError on exists() and read_text()), non-integer text, 0 / negative / 2**31
    #    PIDs, and dangling symlink (where symlink creation is permitted).
    pid_file = tpk_home / "proxy.pid"
    # Non-UTF-8 bytes (UTF-16LE BOM) -> fail closed without raising, and --hard --json prints receipt!
    pid_file.write_bytes(b"\xff\xfe1\x002\x003\x004\x00")
    out_utf16, det_utf16 = uninstall_cmd._check_recorded_proxy_alive()
    assert out_utf16 == uninstall_cmd._OUTCOME_FAIL
    assert "could not read" in det_utf16

    # Clean up earlier intentionally-tampered manifests before testing Section 9's uninstall path.
    applied_dir = tpk_home / "companion" / "harnesses" / "applied"
    if applied_dir.exists():
        for stale_m in applied_dir.glob("*.json"):
            stale_m.unlink()

    # Re-create preserved entry & data files to test end-to-end --hard --json with UTF-16 proxy.pid.
    utf16_target = tmp_path / "utf16_pres.json"
    utf16_target.write_text('{"k": 1}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="utf16-adp",
            summary="Set x",
            operations=(
                EditOp(
                    target=utf16_target,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set x",
                    json_path=("x",),
                    value=1,
                ),
            ),
        )
    )
    utf16_target.write_text('{"k": 1, "x": 1, "u": 2}\n', encoding="utf-8")
    assert revert_adapter_state("utf16-adp").outcomes[0].status == "preserved"
    for fname in ("config.yaml", "monitor.db", "telemetry.db", "license.json"):
        (tpk_home / fname).write_text("data\n", encoding="utf-8")
    capsys.readouterr()
    rc_utf16 = uninstall_cmd.run_uninstall(
        soft=False,
        hard=True,
        yes=True,
        dry_run=False,
        keep_data=False,
        output_json=True,
        teardowns=[],
    )
    assert rc_utf16 == 1
    utf16_payload = json.loads(capsys.readouterr().out)
    for fname in ("config.yaml", "monitor.db", "telemetry.db", "license.json"):
        assert (tpk_home / fname).is_file()
    chk_ops = [o for o in utf16_payload["operations"] if o["phase"] == "check"]
    assert chk_ops and "could not read" in chk_ops[0]["detail"]
    hard_ops = [o for o in utf16_payload["operations"] if o["phase"] == "hard"]
    assert hard_ops and all(
        "recorded proxy PID file could not be verified" in o["detail"]
        for o in hard_ops
        if o["outcome"] == "skip"
    )

    # Non-integer, 0, negative, and >= 2**31 PIDs -> NOOP using the REAL lifecycle.pid_alive!
    monkeypatch.undo()
    tpk_home_real = _isolate_home(tmp_path, monkeypatch)
    real_pid_file = tpk_home_real / "proxy.pid"
    for text_val in ("not-a-pid", "0", "-5", str(2**31)):
        real_pid_file.write_text(text_val + "\n", encoding="utf-8")
        out_v, _ = uninstall_cmd._check_recorded_proxy_alive()
        assert out_v == uninstall_cmd._OUTCOME_NOOP

    # PermissionError on os.lstat (works identically on Python 3.10–3.13+) and on read_text().
    real_lstat = uninstall_cmd.os.lstat

    def _deny_lstat(path):
        if Path(path) == real_pid_file:
            raise PermissionError("denied lstat")
        return real_lstat(path)

    monkeypatch.setattr(uninstall_cmd.os, "lstat", _deny_lstat)
    out_lstat, det_lstat = uninstall_cmd._check_recorded_proxy_alive()
    assert out_lstat == uninstall_cmd._OUTCOME_FAIL
    assert "could not read" in det_lstat
    monkeypatch.setattr(uninstall_cmd.os, "lstat", real_lstat)

    class _UnreadableReadPath:
        def __fspath__(self) -> str:
            return str(real_pid_file)

        def read_text(self, encoding: str = "utf-8") -> str:
            raise PermissionError("denied read")

        def __str__(self) -> str:
            return str(real_pid_file)

    monkeypatch.setattr(uninstall_cmd, "_proxy_pid_paths", lambda: [_UnreadableReadPath()])
    out_read, det_read = uninstall_cmd._check_recorded_proxy_alive()
    assert out_read == uninstall_cmd._OUTCOME_FAIL
    assert "could not read" in det_read

    # Dangling symlink proxy.pid -> fail closed cleanly where symlinks are supported.
    dangling_pid = tmp_path / "dangling_proxy.pid"
    try:
        dangling_pid.symlink_to(tmp_path / "does_not_exist_pid_target")
    except OSError:
        pass
    else:
        monkeypatch.setattr(uninstall_cmd, "_proxy_pid_paths", lambda: [dangling_pid])
        out_dang, det_dang = uninstall_cmd._check_recorded_proxy_alive()
        assert out_dang == uninstall_cmd._OUTCOME_FAIL
        assert "could not read" in det_dang

    # 10. Reapplying a different plan onto an uncommitted pending checkpoint MUST refuse
    #     until recovery (`--default off`) completes (both pre-existing and created files).
    for is_created, adp_name in ((False, "reapply-pre"), (True, "reapply-cr")):
        tgt_r = tmp_path / f"{adp_name}.json"
        if not is_created:
            tgt_r.write_text('{"keep": 1}\n', encoding="utf-8")
        m_r = tpk_home_real / "companion" / "harnesses" / "applied" / f"{adp_name}.json"
        _run_interrupted_after_record_save(
            EditPlan(
                adapter_name=adp_name,
                summary="Set a",
                operations=(
                    EditOp(
                        target=tgt_r,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set a",
                        json_path=("a",),
                        value=1,
                    ),
                ),
            ),
            m_r,
        )
        before_reapply = tgt_r.read_bytes()
        with pytest.raises(harness_mod.HarnessError, match="pending recovery"):
            apply_edit_plan(
                EditPlan(
                    adapter_name=adp_name,
                    summary="Set b",
                    operations=(
                        EditOp(
                            target=tgt_r,
                            kind=EditOpKind.JSON_SET_PATH,
                            description="Set b",
                            json_path=("b",),
                            value=2,
                        ),
                    ),
                )
            )
        assert tgt_r.read_bytes() == before_reapply
        rev_r = revert_adapter_state(adp_name)
        assert rev_r.outcomes[0].status == ("deleted" if is_created else "restored_exact")
        # After clean recovery, reapplying succeeds!
        res_after = apply_edit_plan(
            EditPlan(
                adapter_name=adp_name,
                summary="Set b after recovery",
                operations=(
                    EditOp(
                        target=tgt_r,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set b",
                        json_path=("b",),
                        value=2,
                    ),
                ),
            )
        )
        assert res_after.outcomes[0].status == "applied"
        assert revert_adapter_state(adp_name).outcomes[0].status == (
            "deleted" if is_created else "restored_exact"
        )

    # 11. Forged ownership record on a post-record.save() crashed created file (wrong shapes["file"]
    #     or missing "file" in created) MUST fail closed without deleting the file.
    for forge_kind in ("bad_shape", "missing_created"):
        adp_f = f"forge-{forge_kind.replace('_', '-')}"
        tgt_f = tmp_path / f"{adp_f}.json"
        m_f = tpk_home_real / "companion" / "harnesses" / "applied" / f"{adp_f}.json"
        _run_interrupted_after_record_save(
            EditPlan(
                adapter_name=adp_f,
                summary="Create file",
                operations=(
                    EditOp(
                        target=tgt_f,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set a",
                        json_path=("a",),
                        value=1,
                    ),
                ),
            ),
            m_f,
        )
        rec_f_path = OwnershipRecord(tgt_f, state_dir=external_state_dir_for(tgt_f) / adp_f).path
        rec_f_data = json.loads(rec_f_path.read_text(encoding="utf-8"))
        if forge_kind == "bad_shape":
            rec_f_data["shapes"]["file"] = "0" * 64
        else:
            rec_f_data["created"] = []
        rec_f_path.write_text(json.dumps(rec_f_data, indent=2) + "\n", encoding="utf-8")
        rev_f = revert_adapter_state(adp_f)
        assert rev_f.outcomes[0].status == "failed"
        assert tgt_f.is_file()

    # 12. Idempotent retry across ALL multi-target revert crash points:
    #     (a) persistent disk-full failing BOTH preserved.json AND manifest_path writes,
    #     (b) OwnershipRecord.save() raising PermissionError after restoring target 1,
    #     (c) KeyboardInterrupt between targets during revert.
    #     In every case, retry recognizes already-restored targets via exact pre_sha256 match
    #     and NEVER falsely marks a restored target as preserved!
    pres_clean = tpk_home_real / "companion" / "harnesses" / "preserved.json"
    if pres_clean.exists():
        pres_clean.unlink()

    # 12a. Persistent disk-full (BOTH preserved.json AND manifest_path fail on write).
    df_restored = tmp_path / "df_restored.json"
    df_modified = tmp_path / "df_modified.json"
    df_restored.write_text('{"orig": 1}\n', encoding="utf-8")
    df_modified.write_text('{"orig": 2}\n', encoding="utf-8")
    apply_edit_plan(
        EditPlan(
            adapter_name="diskfull-adp",
            summary="Edit two targets",
            operations=(
                EditOp(
                    target=df_modified,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set m",
                    json_path=("m",),
                    value=1,
                ),
                EditOp(
                    target=df_restored,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Set r",
                    json_path=("r",),
                    value=1,
                ),
            ),
        )
    )
    df_modified.write_text('{"orig": 2, "m": 1, "user": true}\n', encoding="utf-8")

    def _disk_full_write(*args, **kwargs):
        raise OSError("ENOSPC: no space left on device")

    monkeypatch.setattr(harness_mod, "_update_preserved_targets", _disk_full_write)
    monkeypatch.setattr(harness_mod, "write_json_object", _disk_full_write)
    with pytest.raises(OSError, match="ENOSPC"):
        revert_adapter_state("diskfull-adp")
    assert df_restored.read_text(encoding="utf-8") == '{"orig": 1}\n'
    monkeypatch.setattr(harness_mod, "_update_preserved_targets", real_update_preserved)
    monkeypatch.setattr(harness_mod, "write_json_object", real_write_json)

    rev_df_retry = revert_adapter_state("diskfull-adp")
    by_target = {o.target: o.status for o in rev_df_retry.outcomes}
    assert by_target == {df_restored: "restored_exact", df_modified: "preserved"}
    assert list_preserved_harness_entries() == (("diskfull-adp", str(df_modified)),)
    df_modified.unlink()
    assert revert_adapter_state("diskfull-adp").outcomes[0].status == "already_absent"
    assert list_preserved_harness_entries() == ()

    # 12b & 12c. OwnershipRecord.save() raising PermissionError and KeyboardInterrupt mid-revert.
    for crash_name, exc_to_raise in (
        ("perm-err", PermissionError("locked record")),
        ("ctrl-c", KeyboardInterrupt("interrupted between targets")),
    ):
        adp_c = f"crash-{crash_name}"
        t1 = tmp_path / f"{adp_c}_1.json"
        t2 = tmp_path / f"{adp_c}_2.json"
        t1.write_text('{"n": 1}\n', encoding="utf-8")
        t2.write_text('{"n": 2}\n', encoding="utf-8")
        apply_edit_plan(
            EditPlan(
                adapter_name=adp_c,
                summary="Edit two targets",
                operations=(
                    EditOp(
                        target=t1,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set a",
                        json_path=("a",),
                        value=1,
                    ),
                    EditOp(
                        target=t2,
                        kind=EditOpKind.JSON_SET_PATH,
                        description="Set b",
                        json_path=("b",),
                        value=2,
                    ),
                ),
            )
        )
        real_rec_save = OwnershipRecord.save
        calls = 0

        def _fail_first_save(self, _exc=exc_to_raise):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _exc
            return real_rec_save(self)

        monkeypatch.setattr(OwnershipRecord, "save", _fail_first_save)
        with pytest.raises(type(exc_to_raise)):
            revert_adapter_state(adp_c)
        monkeypatch.setattr(OwnershipRecord, "save", real_rec_save)

        rev_c_retry = revert_adapter_state(adp_c)
        assert all(o.status == "restored_exact" for o in rev_c_retry.outcomes)
        assert t1.read_text(encoding="utf-8") == '{"n": 1}\n'
        assert t2.read_text(encoding="utf-8") == '{"n": 2}\n'
        assert list_preserved_harness_entries() == ()
