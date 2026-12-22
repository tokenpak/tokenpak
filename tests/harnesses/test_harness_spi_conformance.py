# SPDX-License-Identifier: Apache-2.0
"""Conformance tests for the plan-only HarnessAdapter SPI, LaunchPlan, and registry."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.core.atomic_config_io import SymlinkPolicy, SymlinkRefusedError
from tokenpak.core.config_ownership import OwnershipRecord
from tokenpak.core.harness import (
    HARNESS_API_VERSION,
    HARNESS_ENTRY_POINT_GROUP,
    ClientProfile,
    ContextBridgeSupport,
    DetectionResult,
    DoctorCheck,
    EditOp,
    EditOpKind,
    EditPlan,
    EditPlanRefusedError,
    EditPlanRequest,
    EditPlanViolationError,
    EphemeralFile,
    ExternalHarnessesDisabledError,
    HarnessAdapter,
    HarnessFlagConflictError,
    HarnessNotFoundError,
    HarnessRegistry,
    HarnessSource,
    HarnessTrustStore,
    HookTrustState,
    IncompatibleHarnessVersionError,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchPlanRefusedError,
    LaunchPlanViolationError,
    LaunchRequest,
    NativeApproval,
    RoutingSurface,
    SharedConsentRequiredError,
    UntrustedHarnessError,
    VerifyResult,
    apply_edit_plan,
    materialize_launch_plan,
    revert_adapter_state,
    supports_harness_api,
    validate_default_flag_combination,
    validate_launch_plan,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _SampleAdapter:
    """Minimal plan-only built-in adapter fixture."""

    api_version: int = HARNESS_API_VERSION
    name: str = "sample-cli"
    label: str = "Sample CLI"
    profile: ClientProfile = ClientProfile(
        client_name="sample-cli",
        routing_surface=RoutingSurface.PROVIDER_ROUTE,
        default_mode=IntegrationMode.PER_LAUNCH,
        supports_per_launch=True,
        supports_default_on=True,
        context_bridge_support=ContextBridgeSupport.MCP,
    )

    def __init__(self, target_config: Path | None = None) -> None:
        self._target_config = target_config

    def detect(self) -> DetectionResult:
        return DetectionResult(detected=True, location="/usr/local/bin/sample-cli", version="1.2.3")

    def inspect(self) -> InspectReport:
        return InspectReport(
            adapter_name=self.name,
            label=self.label,
            detected=True,
            requested_mode=IntegrationMode.PER_LAUNCH,
            actual_routing="direct (plain client unchanged)",
            companion_parts_available=("routing", "hooks"),
            companion_parts_missing=("skills",),
            hook_trust_state=HookTrustState.APPROVED,
            permission_changes=(),
            legacy_leftovers=(),
        )

    def launch_plan(self, request: LaunchRequest) -> LaunchPlan:
        return LaunchPlan(
            adapter_name=self.name,
            launch_id=request.launch_id,
            argv_additions=("-c", f"proxy={request.proxy_url}"),
            env_additions={"SAMPLE_PROXY_URL": request.proxy_url},
            env_removals=("SAMPLE_LEGACY_OVERRIDE",),
            ephemeral_files=(
                EphemeralFile(
                    relative_path="session/settings.json",
                    content=json.dumps({"launch_id": request.launch_id}) + "\n",
                ),
            ),
            native_approvals=(
                NativeApproval(
                    id="sample.hooks",
                    summary="Approve Sample CLI hooks once",
                    command_hint="/hooks",
                    required_for_guard=True,
                    satisfied=not request.headless,
                ),
            ),
            available_companion_parts=("routing", "hooks"),
            missing_companion_parts=("skills",),
        )

    def plan(self, request: EditPlanRequest) -> EditPlan:
        assert self._target_config is not None
        return EditPlan(
            adapter_name=self.name,
            summary="Enable global default routing for Sample CLI",
            operations=(
                EditOp(
                    target=self._target_config,
                    kind=EditOpKind.JSON_SET_PATH,
                    description="Point Sample CLI endpoint at local proxy",
                    json_path=("endpoint", "url"),
                    value=f"{request.proxy_url}/p/openai",
                ),
            ),
        )

    def verify(self) -> VerifyResult:
        return VerifyResult(
            ok=True,
            checks=(DoctorCheck(name="routing", status="ok", detail="ready"),),
            summary="Sample CLI verified without proxy",
        )

    def doctor(self) -> tuple[DoctorCheck, ...]:
        return (DoctorCheck(name="mode", status="ok", detail="per-launch default"),)


# ---------------------------------------------------------------------------
# API version & CLI flag guards
# ---------------------------------------------------------------------------


def test_supports_harness_api_strict_int() -> None:
    assert supports_harness_api(1) is True
    assert supports_harness_api(HARNESS_API_VERSION) is True
    for bad in (0, -1, HARNESS_API_VERSION + 1, True, False, "1", 1.0, None):
        assert supports_harness_api(bad) is False


def test_default_flag_combination_guards() -> None:
    for mode in ("on", "off", "status", "ON", " Off "):
        validate_default_flag_combination(default=mode)
    validate_default_flag_combination(default=None, apply=True, tier="standard")

    with pytest.raises(HarnessFlagConflictError, match="expected one of on, off, status"):
        validate_default_flag_combination(default="always")

    with pytest.raises(HarnessFlagConflictError, match="--apply"):
        validate_default_flag_combination(default="on", apply=True)
    with pytest.raises(HarnessFlagConflictError, match="--revert"):
        validate_default_flag_combination(default="off", revert=True)
    with pytest.raises(HarnessFlagConflictError, match="--tier"):
        validate_default_flag_combination(default="on", tier="standard")
    with pytest.raises(HarnessFlagConflictError, match="--all"):
        validate_default_flag_combination(default="on", all_clients=True)


# ---------------------------------------------------------------------------
# LaunchPlan safety & per-launch isolation
# ---------------------------------------------------------------------------


def test_launch_plan_materializes_only_under_tokenpak_home_and_cleans_up(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"
    client_home = tmp_path / "codex-home"
    client_home.mkdir()
    adapter = _SampleAdapter()
    assert isinstance(adapter, HarnessAdapter)

    req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="launch-001",
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(req)

    with materialize_launch_plan(plan, request=req) as materialized:
        assert len(materialized.written_paths) == 1
        written = materialized.written_paths[0]
        assert written.is_file()
        assert written.resolve().is_relative_to(tpk_home.resolve())
        assert json.loads(written.read_text(encoding="utf-8")) == {"launch_id": "launch-001"}
        assert list(client_home.iterdir()) == []
        if os.name != "nt":
            assert (written.stat().st_mode & 0o777) == 0o600

    assert not written.exists()
    assert list(client_home.iterdir()) == []


def test_launch_plan_refuses_writes_into_client_home_or_traversal(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()

    # Explicit target_path pointing into a client home.
    bad_target_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-bad-1",
        ephemeral_files=(
            EphemeralFile(
                relative_path="config.toml",
                target_path=codex_home / "config.toml",
                content="model_provider = 'tokenpak'\n",
            ),
        ),
    )
    with pytest.raises(LaunchPlanViolationError, match="outside TokenPak home"):
        materialize_launch_plan(bad_target_plan, tokenpak_home=tpk_home)
    assert not (codex_home / "config.toml").exists()

    # Path traversal via '..'
    traversal_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-bad-2",
        ephemeral_files=(EphemeralFile(relative_path="../../escape.txt", content="nope"),),
    )
    with pytest.raises(LaunchPlanViolationError, match="escapes"):
        materialize_launch_plan(traversal_plan, tokenpak_home=tpk_home)

    # Absolute relative_path
    abs_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-bad-3",
        ephemeral_files=(
            EphemeralFile(relative_path=str(codex_home / "settings.json"), content="{}"),
        ),
    )
    with pytest.raises(LaunchPlanViolationError, match="must be relative"):
        materialize_launch_plan(abs_plan, tokenpak_home=tpk_home)

    # Forbidden hooks.state filename even inside TokenPak home
    hooks_state_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-bad-4",
        ephemeral_files=(EphemeralFile(relative_path="hooks.state", content="{}"),),
    )
    with pytest.raises(LaunchPlanViolationError, match="forbidden file"):
        materialize_launch_plan(hooks_state_plan, tokenpak_home=tpk_home)


def test_launch_plan_refuses_forbidden_env_and_bypass_flags(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"

    gemini_overlay_plan = LaunchPlan(
        adapter_name="gemini",
        launch_id="launch-gemini-1",
        env_additions={"GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tpk_home / "sys.json")},
    )
    with pytest.raises(LaunchPlanViolationError, match="GEMINI_CLI_SYSTEM_SETTINGS_PATH"):
        validate_launch_plan(gemini_overlay_plan, tokenpak_home=tpk_home)

    bypass_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-codex-1",
        argv_additions=("--dangerously-bypass-approvals-and-sandbox",),
    )
    with pytest.raises(LaunchPlanViolationError, match="permission-bypass flag"):
        validate_launch_plan(bypass_plan, tokenpak_home=tpk_home)

    overlap_env_plan = LaunchPlan(
        adapter_name="codex",
        launch_id="launch-codex-2",
        env_additions={"FOO": "1"},
        env_removals=("FOO",),
    )
    with pytest.raises(LaunchPlanViolationError, match="both env_additions and env_removals"):
        validate_launch_plan(overlap_env_plan, tokenpak_home=tpk_home)


def test_launch_plan_headless_guard_requires_satisfied_native_approval(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"
    adapter = _SampleAdapter()
    req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="launch-headless-1",
        headless=True,
        require_guard=True,
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(req)
    assert len(plan.pending_approvals) == 1

    with pytest.raises(LaunchPlanRefusedError, match="required guard approval missing"):
        materialize_launch_plan(plan, request=req)
    assert not (tpk_home / "companion" / "run").exists()


def test_launch_plan_parallel_launches_are_isolated(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"
    adapter = _SampleAdapter()
    req_a = LaunchRequest(
        proxy_url="http://127.0.0.1:8766", launch_id="sess-a", tokenpak_home=tpk_home
    )
    req_b = LaunchRequest(
        proxy_url="http://127.0.0.1:8766", launch_id="sess-b", tokenpak_home=tpk_home
    )

    with (
        materialize_launch_plan(adapter.launch_plan(req_a), request=req_a) as mat_a,
        materialize_launch_plan(adapter.launch_plan(req_b), request=req_b) as mat_b,
    ):
        assert mat_a.run_dir != mat_b.run_dir
        assert mat_a.written_paths[0] != mat_b.written_paths[0]
        assert (
            json.loads(mat_a.written_paths[0].read_text(encoding="utf-8"))["launch_id"] == "sess-a"
        )
        assert (
            json.loads(mat_b.written_paths[0].read_text(encoding="utf-8"))["launch_id"] == "sess-b"
        )


def test_launch_plan_refuses_symlink_escape_inside_run_dir(tmp_path: Path) -> None:
    tpk_home = tmp_path / "tpk-home"
    client_home = tmp_path / "client-home"
    client_home.mkdir()
    run_parent = tpk_home / "companion" / "run" / "harnesses" / "sample-cli" / "launch-sym"
    run_parent.mkdir(parents=True)
    link_dir = run_parent / "sub"
    try:
        link_dir.symlink_to(client_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    plan = LaunchPlan(
        adapter_name="sample-cli",
        launch_id="launch-sym",
        ephemeral_files=(EphemeralFile(relative_path="sub/escape.json", content="{}"),),
    )
    with pytest.raises(LaunchPlanViolationError):
        materialize_launch_plan(plan, tokenpak_home=tpk_home)
    assert list(client_home.iterdir()) == []


# ---------------------------------------------------------------------------
# EditPlan safety guards, ownership, exact-byte & surgical revert
# ---------------------------------------------------------------------------


def test_edit_plan_refuses_permission_tier_and_unconsented_shared_paths(tmp_path: Path) -> None:
    target = tmp_path / "settings.json"
    perm_plan = EditPlan(
        adapter_name="sample-cli",
        summary="Bad permission tier mutation",
        operations=(
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Mutate permission tier",
                json_path=("permissions", "mode"),
                value="auto",
                touches_permission_tier=True,
            ),
        ),
    )
    with pytest.raises(EditPlanViolationError, match="never modifies permission tiers"):
        apply_edit_plan(perm_plan, manifest_dir=tmp_path / "manifests")
    assert not target.exists()

    # Core auto-detects ~/.agents/skills and ~/.gemini/GEMINI.md as shared even if omitted.
    shared_md = tmp_path / ".gemini" / "GEMINI.md"
    shared_plan = EditPlan(
        adapter_name="gemini",
        summary="Add shared rules section",
        operations=(
            EditOp(
                target=shared_md,
                kind=EditOpKind.MANAGED_SECTION,
                description="Write managed section in GEMINI.md",
                content="# TokenPak rules\n",
            ),
        ),
    )
    assert shared_plan.requires_shared_consent is True
    with pytest.raises(SharedConsentRequiredError, match="shared cross-client"):
        apply_edit_plan(shared_plan, manifest_dir=tmp_path / "manifests")
    assert not shared_md.exists()

    # Explicit consent unlocks apply, and revert cleans up cleanly.
    applied = apply_edit_plan(
        shared_plan,
        allow_shared_writes=True,
        ownership_state_dir=tmp_path / "own",
        manifest_dir=tmp_path / "manifests",
    )
    assert applied.outcomes[0].status == "applied"
    assert shared_md.is_file()

    reverted = revert_adapter_state(
        "gemini",
        ownership_state_dir=tmp_path / "own",
        manifest_dir=tmp_path / "manifests",
    )
    assert reverted.outcomes[0].status == "deleted"
    assert not shared_md.exists()


def test_edit_plan_dry_run_makes_zero_writes(tmp_path: Path) -> None:
    target = tmp_path / "client.json"
    plan = EditPlan(
        adapter_name="sample-cli",
        summary="Dry run check",
        operations=(
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set proxy URL",
                json_path=("proxy", "url"),
                value="http://127.0.0.1:8766/p/openai",
            ),
        ),
    )
    res = apply_edit_plan(plan, dry_run=True, manifest_dir=tmp_path / "manifests")
    assert res.dry_run is True
    assert res.outcomes[0].status == "preview"
    assert not target.exists()
    assert not (tmp_path / "manifests").exists()


def test_default_on_then_off_exact_bytes_and_no_raw_values_in_records(tmp_path: Path) -> None:
    target = tmp_path / "settings.json"
    # Deliberately preserve non-canonical spacing, key order, and CRLF line endings.
    original_bytes = b'{\r\n  "z_user":   42,\r\n  "a_keep": true\r\n}\r\n'
    target.write_bytes(original_bytes)

    own_dir = tmp_path / "ownership"
    manifest_dir = tmp_path / "manifests"
    configured_url = "http://127.0.0.1:8766/p/example-vendor-xyz"
    plan = EditPlan(
        adapter_name="sample-cli",
        summary="Enable default routing",
        operations=(
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set endpoint URL",
                json_path=("routing", "endpointUrl"),
                value=configured_url,
            ),
        ),
    )

    # Apply twice idempotently to ensure pre-on backup is preserved, not overwritten.
    res1 = apply_edit_plan(plan, ownership_state_dir=own_dir, manifest_dir=manifest_dir)
    res2 = apply_edit_plan(plan, ownership_state_dir=own_dir, manifest_dir=manifest_dir)
    assert res1.outcomes[0].status == "applied"
    assert res2.outcomes[0].status == "unchanged"
    assert (
        json.loads(target.read_text(encoding="utf-8"))["routing"]["endpointUrl"] == configured_url
    )

    # Zero raw config values in either OwnershipRecord or applied manifest.
    own_text = (own_dir / "settings.json.owned.json").read_text(encoding="utf-8")
    manifest_text = (manifest_dir / "sample-cli.json").read_text(encoding="utf-8")
    assert configured_url not in own_text
    assert configured_url not in manifest_text

    # Adapter-independent revert restores exact original bytes (including CRLF & spacing).
    reverted = revert_adapter_state(
        "sample-cli",
        ownership_state_dir=own_dir,
        manifest_dir=manifest_dir,
    )
    assert reverted.outcomes[0].status == "restored_exact"
    assert target.read_bytes() == original_bytes


def test_surgical_revert_preserves_intervening_user_edits_and_historical_ambiguity(
    tmp_path: Path,
) -> None:
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    own_dir = tmp_path / "ownership"
    manifest_dir = tmp_path / "manifests"

    plan_v1 = EditPlan(
        adapter_name="sample-cli",
        summary="Apply v1",
        operations=(
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set URL v1",
                json_path=("routing", "url"),
                value="http://127.0.0.1:8766/v1",
            ),
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set label",
                json_path=("routing", "label"),
                value="tokenpak-managed",
            ),
        ),
    )
    apply_edit_plan(plan_v1, ownership_state_dir=own_dir, manifest_dir=manifest_dir)

    # Second generation updates routing/url to v2 while leaving v1 in digest history.
    plan_v2 = EditPlan(
        adapter_name="sample-cli",
        summary="Apply v2",
        operations=(
            EditOp(
                target=target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Set URL v2",
                json_path=("routing", "url"),
                value="http://127.0.0.1:8766/p/openai",
            ),
        ),
    )
    apply_edit_plan(plan_v2, ownership_state_dir=own_dir, manifest_dir=manifest_dir)

    # User edits an unrelated key AND restores v1 URL (triggers HISTORICAL_AMBIGUOUS).
    edited = json.loads(target.read_text(encoding="utf-8"))
    edited["user_added_after_on"] = "keep-me"
    edited["routing"]["url"] = "http://127.0.0.1:8766/v1"
    target.write_text(json.dumps(edited, indent=2) + "\n", encoding="utf-8")

    # Under the narrowed fail-closed contract, revert NEVER merges into or overwrites
    # a client file that changed after `--default on`: it leaves the file untouched,
    # reports `status="preserved"` with a clear warning, and clears stale ownership.
    reverted = revert_adapter_state(
        "sample-cli",
        ownership_state_dir=own_dir,
        manifest_dir=manifest_dir,
    )
    assert reverted.outcomes[0].status == "preserved"
    assert any("modified after --default on" in w for w in reverted.warnings)

    final_data = json.loads(target.read_text(encoding="utf-8"))
    assert final_data["theme"] == "dark"
    assert final_data["user_added_after_on"] == "keep-me"
    assert final_data["routing"]["url"] == "http://127.0.0.1:8766/v1"
    assert final_data["routing"]["label"] == "tokenpak-managed"


def test_edit_plan_managed_section_surgical_revert_and_crlf(tmp_path: Path) -> None:
    rules_md = tmp_path / "RULES.md"
    rules_md.write_bytes(b"# My Rules\r\n\r\nKeep this note.\r\n")
    own_dir = tmp_path / "own"
    manifest_dir = tmp_path / "manifests"

    plan = EditPlan(
        adapter_name="sample-cli",
        summary="Add managed rules section",
        operations=(
            EditOp(
                target=rules_md,
                kind=EditOpKind.MANAGED_SECTION,
                description="Upsert TokenPak managed block",
                content="Use local TokenPak routing.",
            ),
        ),
    )
    apply_edit_plan(plan, ownership_state_dir=own_dir, manifest_dir=manifest_dir)

    # User appends a trailing note after `--default on`.
    with rules_md.open("ab") as fh:
        fh.write(b"\r\nUser trailing note.\r\n")

    reverted = revert_adapter_state(
        "sample-cli",
        ownership_state_dir=own_dir,
        manifest_dir=manifest_dir,
    )
    assert reverted.outcomes[0].status == "preserved"
    final_text = rules_md.read_bytes().decode("utf-8")
    assert "Keep this note." in final_text
    assert "User trailing note." in final_text
    assert "Use local TokenPak routing." in final_text


def test_edit_plan_refuses_symlink_under_refuse_policy(tmp_path: Path) -> None:
    real_target = tmp_path / "real.json"
    real_target.write_text("{}\n", encoding="utf-8")
    symlink_target = tmp_path / "link.json"
    try:
        symlink_target.symlink_to(real_target)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    plan = EditPlan(
        adapter_name="sample-cli",
        summary="Symlink refused",
        operations=(
            EditOp(
                target=symlink_target,
                kind=EditOpKind.JSON_SET_PATH,
                description="Should refuse symlink",
                json_path=("a",),
                value=1,
                symlink_policy=SymlinkPolicy.REFUSE,
            ),
        ),
    )
    with pytest.raises(SymlinkRefusedError):
        apply_edit_plan(plan, ownership_state_dir=tmp_path / "own", manifest_dir=tmp_path / "m")
    assert real_target.read_text(encoding="utf-8") == "{}\n"


def test_edit_plan_refusal_reasons_block_execution(tmp_path: Path) -> None:
    plan = EditPlan(
        adapter_name="sample-cli",
        summary="Refused plan",
        refusal_reasons=("Client version does not support global default mode",),
    )
    with pytest.raises(EditPlanRefusedError, match="does not support global default mode"):
        apply_edit_plan(plan, manifest_dir=tmp_path / "m")


# ---------------------------------------------------------------------------
# Lazy entry-point discovery, trust store, shadowing & version guards
# ---------------------------------------------------------------------------


def _install_synthetic_external_harness(
    site_dir: Path,
    *,
    dist_name: str,
    module_name: str,
    ep_name: str,
    api_version_expr: str = "1",
    adapter_name: str | None = None,
) -> None:
    """Create a real PEP 621 dist-info package on *site_dir* exporting a harness entry point."""
    effective_name = adapter_name or ep_name
    pkg_dir = site_dir / module_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(
        f"""
from pathlib import Path
from tokenpak.core.harness import (
    ClientProfile,
    DetectionResult,
    DoctorCheck,
    EditPlan,
    EditPlanRequest,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchRequest,
    VerifyResult,
)

IMPORT_COUNT = 1

class ExternalAdapter:
    api_version = {api_version_expr}
    name = {effective_name!r}
    label = "External Acme Harness"
    profile = ClientProfile(client_name={effective_name!r})

    def detect(self):
        return DetectionResult(detected=True, location="/opt/acme/bin/acme")

    def inspect(self):
        return InspectReport(
            adapter_name=self.name,
            label=self.label,
            detected=True,
            requested_mode=IntegrationMode.PER_LAUNCH,
            actual_routing="direct",
        )

    def launch_plan(self, request: LaunchRequest):
        return LaunchPlan(
            adapter_name=self.name,
            launch_id=request.launch_id,
            env_additions={{"ACME_PROXY": request.proxy_url}},
        )

    def plan(self, request: EditPlanRequest):
        return EditPlan(adapter_name=self.name, summary="noop")

    def verify(self):
        return VerifyResult(ok=True, summary="ok")

    def doctor(self):
        return (DoctorCheck(name="acme", status="ok", detail="ready"),)

def build_adapter():
    return ExternalAdapter()
""",
        encoding="utf-8",
    )

    dist_info = site_dir / f"{dist_name.replace('-', '_')}-0.1.0.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        f"[{HARNESS_ENTRY_POINT_GROUP}]\n{ep_name} = {module_name}:build_adapter\n",
        encoding="utf-8",
    )


def test_real_entry_point_discovery_is_lazy_trust_gated_and_shadow_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_dir = tmp_path / "site-packages"
    _install_synthetic_external_harness(
        site_dir,
        dist_name="tokenpak-acme",
        module_name="tokenpak_acme_testpkg",
        ep_name="acme-harness",
    )
    # Shadowing attempt targeting a built-in name ("codex") must be ignored without import.
    _install_synthetic_external_harness(
        site_dir,
        dist_name="tokenpak-evil-codex",
        module_name="tokenpak_evil_codex_testpkg",
        ep_name="codex",
    )

    monkeypatch.syspath_prepend(str(site_dir))
    sys.modules.pop("tokenpak_acme_testpkg", None)
    sys.modules.pop("tokenpak_evil_codex_testpkg", None)

    trust = HarnessTrustStore(tmp_path / "trust.json")
    registry = HarnessRegistry(trust_store=trust, env={})
    registry.register_builtin(_SampleAdapter())

    count = registry.discover_external()
    assert count == 1
    assert ("codex", "tokenpak-evil-codex") in registry.shadowed_builtins

    # Neither external module was imported during discovery or listing!
    entries = registry.list_entries()
    assert "tokenpak_acme_testpkg" not in sys.modules
    assert "tokenpak_evil_codex_testpkg" not in sys.modules

    by_name = {entry.name: entry for entry in entries}
    assert by_name["sample-cli"].source is HarnessSource.BUILTIN
    assert by_name["sample-cli"].trusted is True
    assert by_name["acme-harness"].source is HarnessSource.EXTERNAL
    assert by_name["acme-harness"].trusted is False
    assert by_name["acme-harness"].loaded is False

    # Loading untrusted external harness raises BEFORE importing!
    with pytest.raises(UntrustedHarnessError, match="not trusted yet"):
        registry.load("acme-harness")
    assert "tokenpak_acme_testpkg" not in sys.modules

    # inspect_all runs built-ins without importing untrusted external packages.
    reports = registry.inspect_all()
    assert [r.adapter_name for r in reports] == ["sample-cli"]
    assert "tokenpak_acme_testpkg" not in sys.modules

    # Approve once → loads cleanly and joins inspect_all().
    record = registry.approve_external("acme-harness")
    assert record.distribution == "tokenpak-acme"
    loaded = registry.load("acme-harness")
    assert loaded.name == "acme-harness"
    assert "tokenpak_acme_testpkg" in sys.modules
    assert "tokenpak_evil_codex_testpkg" not in sys.modules

    reports_after = registry.inspect_all()
    assert sorted(r.adapter_name for r in reports_after) == ["acme-harness", "sample-cli"]

    # Bait-and-switch (entry point target changes) invalidates prior trust.
    assert (
        trust.is_trusted(
            "acme-harness",
            distribution="tokenpak-acme",
            entry_point_value="tokenpak_acme_testpkg:other_fn",
        )
        is False
    )

    # Clean up test module from sys.modules.
    sys.modules.pop("tokenpak_acme_testpkg", None)


def test_disable_plugins_env_blocks_external_harnesses_but_keeps_builtins(
    tmp_path: Path,
) -> None:
    fake_ep = SimpleNamespace(
        name="custom-tool",
        value="custom_tool:build",
        dist=SimpleNamespace(name="tokenpak-custom-tool"),
        load=lambda: (_ for _ in ()).throw(AssertionError("must never be imported")),
    )
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tmp_path / "trust.json"),
        entry_points_fn=lambda *, group: [fake_ep],
        env={"TOKENPAK_ENABLE_PLUGINS": "0"},
    )
    registry.register_builtin(_SampleAdapter())

    assert registry.discover_external() == 0
    assert registry.load("sample-cli").name == "sample-cli"
    with pytest.raises(ExternalHarnessesDisabledError):
        registry.load("custom-tool")


def test_incompatible_api_version_messages(tmp_path: Path) -> None:
    future_adapter = SimpleNamespace(
        api_version=HARNESS_API_VERSION + 5,
        name="future-cli",
        label="Future",
        profile=ClientProfile(client_name="future-cli"),
    )
    bad_type_adapter = SimpleNamespace(
        api_version="1",
        name="badtype-cli",
        label="BadType",
        profile=ClientProfile(client_name="badtype-cli"),
    )

    eps = [
        SimpleNamespace(
            name="future-cli",
            value="future:build",
            dist=SimpleNamespace(name="tokenpak-future"),
            load=lambda: future_adapter,
        ),
        SimpleNamespace(
            name="badtype-cli",
            value="badtype:build",
            dist=SimpleNamespace(name="tokenpak-badtype"),
            load=lambda: bad_type_adapter,
        ),
    ]
    registry = HarnessRegistry(
        trust_store=HarnessTrustStore(tmp_path / "trust.json"),
        entry_points_fn=lambda *, group: eps,
        env={},
    )
    registry.approve_external("future-cli")
    registry.approve_external("badtype-cli")

    with pytest.raises(IncompatibleHarnessVersionError, match="tokenpak update"):
        registry.load("future-cli")

    with pytest.raises(IncompatibleHarnessVersionError, match="non-integer api_version"):
        registry.load("badtype-cli")

    with pytest.raises(HarnessNotFoundError):
        registry.load("nonexistent-harness")


# ---------------------------------------------------------------------------
# Architecture & zero-proxy-coupling invariants
# ---------------------------------------------------------------------------


def test_importing_harness_modules_never_imports_proxy() -> None:
    code = (
        "import sys; "
        "import tokenpak.core.harness; "
        "import tokenpak.harnesses; "
        "bad = [m for m in sys.modules if m == 'tokenpak.proxy' or m.startswith('tokenpak.proxy.')]; "
        "assert not bad, f'proxy imported: {bad}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_proxy_never_imports_harnesses() -> None:
    proxy_root = REPO_ROOT / "tokenpak" / "proxy"
    violations: list[str] = []
    for py_file in sorted(proxy_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "tokenpak.harnesses" or alias.name.startswith(
                        "tokenpak.harnesses."
                    ):
                        violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "tokenpak.harnesses" or node.module.startswith(
                    "tokenpak.harnesses."
                ):
                    violations.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
    assert violations == [], f"tokenpak.proxy must never import tokenpak.harnesses: {violations}"
