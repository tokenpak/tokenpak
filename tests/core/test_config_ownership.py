# SPDX-License-Identifier: Apache-2.0
"""Tests for the shared hardened ownership core in ``tokenpak.core``.

Covers:
  - Hardened last-committed-digest-only ownership (historical generations
    classify as ``HISTORICAL_AMBIGUOUS``, return ``owns() == False``, and emit
    an operator warning).
  - Zero raw secret values persisted in ownership records (64-hex digests only,
    owner-only ``0o600`` permissions on POSIX).
  - Non-polluting external state directory resolution (zero sidecars in project
    trees; collision-free across directories).
  - Explicit ``SymlinkPolicy.REFUSE`` vs ``SymlinkPolicy.PRESERVE_WRITE_TARGET``.
  - Concurrent interprocess/thread locking (``ConfigBusyError``), corrupt and
    non-finite JSON fail-closed behavior, and owner-only timestamped backups.
  - CommonMark-aware SHA-256 managed Markdown sections.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

import pytest

from tokenpak.core import atomic_config_io
from tokenpak.core.atomic_config_io import (
    ConfigBusyError,
    SymlinkPolicy,
    SymlinkRefusedError,
    atomic_write_text,
    create_owner_backup,
    external_state_dir_for,
    latest_owner_backup,
    locked,
    read_json_object,
    resolve_write_target,
    write_json_object,
)
from tokenpak.core.config_ownership import (
    OwnershipRecord,
    OwnershipStatus,
    value_digest,
)
from tokenpak.core.managed_sections import (
    cut_parts,
    managed_section_state,
    merge_managed_section,
    remove_managed_sections,
)


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tpk_home = tmp_path / "tpk-home"
    monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))
    return tpk_home


# ---------------------------------------------------------------------------
# Hardened OwnershipRecord: last committed digest only + zero secrets
# ---------------------------------------------------------------------------


def test_last_committed_digest_only_and_historical_ambiguity(
    tmp_path: Path, isolated_home: Path
) -> None:
    target = tmp_path / "project" / "settings.json"
    target.parent.mkdir()
    gen1 = {"baseUrl": "http://127.0.0.1:8766/p/openai/v1", "apiKey": "tokenpak"}
    gen2 = {"baseUrl": "http://127.0.0.1:8766/p/openai/v2", "apiKey": "tokenpak"}
    user_edit = {"baseUrl": "https://user-gateway.example/v1", "apiKey": "user-key"}

    rec = OwnershipRecord(target)
    d1 = rec.remember("providers/openai", gen1)
    assert rec.check("providers/openai", gen1) is OwnershipStatus.OWNED
    assert rec.owns("providers/openai", gen1) is True
    assert rec.warning_for("providers/openai", gen1) is None

    # Second committed generation supersedes gen1.
    d2 = rec.remember("providers/openai", gen2)
    rec.save()

    reloaded = OwnershipRecord(target)
    assert reloaded.current_digest("providers/openai") == d2
    assert reloaded.historical_digests("providers/openai") == (d1,)
    assert reloaded.check("providers/openai", gen2) is OwnershipStatus.OWNED
    assert reloaded.owns("providers/openai", gen2) is True

    # Restoring gen1 is ambiguous — preserved as user-owned with warning.
    assert reloaded.check("providers/openai", gen1) is OwnershipStatus.HISTORICAL_AMBIGUOUS
    assert reloaded.owns("providers/openai", gen1) is False
    warning = reloaded.warning_for("providers/openai", gen1)
    assert warning is not None
    assert "earlier TokenPak write" in warning

    # Arbitrary user edit is USER_MODIFIED (no historical ambiguity warning).
    assert reloaded.check("providers/openai", user_edit) is OwnershipStatus.USER_MODIFIED
    assert reloaded.owns("providers/openai", user_edit) is False
    assert reloaded.warning_for("providers/openai", user_edit) is None

    # Untracked key is UNOWNED.
    assert reloaded.check("providers/anthropic", gen1) is OwnershipStatus.UNOWNED
    assert reloaded.owns("providers/anthropic", gen1) is False


def test_ownership_record_never_stores_raw_secrets(tmp_path: Path, isolated_home: Path) -> None:
    target = tmp_path / "client" / "config.json"
    target.parent.mkdir()
    secret_a = "example-provider-credential-alpha-001"
    secret_b = "example-provider-credential-beta-002"
    secret_c = "Bearer example-session-token-gamma-003"

    rec = OwnershipRecord(target)
    rec.remember(
        "providers/anthropic", {"apiKey": secret_a, "headers": {"Authorization": secret_c}}
    )
    rec.remember("providers/google", {"apiKey": secret_b})
    rec.created.add("providers")
    rec.wrote({"providers": {"anthropic": {"apiKey": secret_a}}})
    # Even if a caller corrupts in-memory state with a raw secret string, save() strips it.
    rec.owned["providers/anthropic"].insert(0, secret_a)
    rec.save()

    raw = rec.path.read_text(encoding="utf-8")
    assert secret_a not in raw
    assert secret_b not in raw
    assert secret_c not in raw

    parsed = json.loads(raw)
    for digests in parsed["owned"].values():
        assert all(len(d) == 64 and all(c in "0123456789abcdef" for c in d) for d in digests)
    for shape_digest in parsed.get("shapes", {}).values():
        assert len(shape_digest) == 64

    if os.name != "nt":
        assert stat.S_IMODE(rec.path.stat().st_mode) == 0o600


def test_ownership_record_corrupt_or_tampered_fails_closed(
    tmp_path: Path, isolated_home: Path
) -> None:
    target = tmp_path / "settings.json"
    rec = OwnershipRecord(target)
    rec.remember("k", {"v": 1})
    rec.save()

    # Overwrite with malformed / non-digest content.
    rec.path.write_text('{"version": 1, "owned": {"k": ["not-a-sha256-secret"]}}', encoding="utf-8")
    reloaded = OwnershipRecord(target)
    assert reloaded.owns("k", {"v": 1}) is False
    assert reloaded.owned == {}

    # Boolean version must fail closed.
    rec.path.write_text(
        json.dumps({"version": True, "owned": {"k": [value_digest({"v": 1})]}}),
        encoding="utf-8",
    )
    assert OwnershipRecord(target).owns("k", {"v": 1}) is False


def test_ownership_container_trust_created_and_cleanup(tmp_path: Path, isolated_home: Path) -> None:
    target = tmp_path / "settings.json"
    rec = OwnershipRecord(target)
    rec.created.update({"mcpServers", "file"})
    written = {"mcpServers": {"tokenpak-companion": {"command": "tokenpak"}}}
    rec.remember("mcpServers/tokenpak-companion", written["mcpServers"]["tokenpak-companion"])
    rec.wrote(written)
    rec.save()

    # Exact content keeps created flags.
    r1 = OwnershipRecord(target)
    r1.trust_created(True, written)
    assert r1.created == {"mcpServers", "file"}

    # User adds another server -> created flags discarded so uninstall keeps container & file.
    modified = {
        "mcpServers": {
            "tokenpak-companion": {"command": "tokenpak"},
            "user-server": {"command": "node"},
        }
    }
    r2 = OwnershipRecord(target)
    r2.trust_created(True, modified)
    assert r2.created == set()

    # Forgetting everything deletes the record file.
    r2.forget("mcpServers/tokenpak-companion")
    r2.save()
    assert not r2.path.exists()


# ---------------------------------------------------------------------------
# Non-polluting external state dir & collision isolation
# ---------------------------------------------------------------------------


def test_default_state_dir_does_not_pollute_project_tree(
    tmp_path: Path, isolated_home: Path
) -> None:
    proj_a = tmp_path / "repo-a"
    proj_b = tmp_path / "repo-b"
    proj_a.mkdir()
    proj_b.mkdir()
    file_a = proj_a / "settings.json"
    file_b = proj_b / "settings.json"

    with locked(file_a):
        write_json_object(file_a, {"a": 1})
        rec_a = OwnershipRecord(file_a)
        rec_a.remember("a", 1)
        rec_a.save()

    with locked(file_b):
        write_json_object(file_b, {"b": 2})
        rec_b = OwnershipRecord(file_b)
        rec_b.remember("b", 2)
        rec_b.save()

    assert [p.name for p in proj_a.iterdir()] == ["settings.json"]
    assert [p.name for p in proj_b.iterdir()] == ["settings.json"]
    assert external_state_dir_for(file_a) != external_state_dir_for(file_b)
    assert rec_a.path.is_relative_to(isolated_home)
    assert rec_b.path.is_relative_to(isolated_home)
    assert OwnershipRecord(file_a).owns("a", 1) is True
    assert OwnershipRecord(file_a).owns("b", 2) is False
    assert OwnershipRecord(file_b).owns("b", 2) is True


# ---------------------------------------------------------------------------
# Symlink policy: REFUSE vs PRESERVE_WRITE_TARGET
# ---------------------------------------------------------------------------


def test_symlink_refuse_and_preserve_policies(tmp_path: Path, isolated_home: Path) -> None:
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text('{"theme": "dark"}\n', encoding="utf-8")
    link = tmp_path / "client" / "settings.json"
    link.parent.mkdir()
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    with pytest.raises(SymlinkRefusedError):
        resolve_write_target(link, symlink_policy=SymlinkPolicy.REFUSE)
    with pytest.raises(SymlinkRefusedError):
        atomic_write_text(link, "nope", symlink_policy=SymlinkPolicy.REFUSE)
    with pytest.raises(SymlinkRefusedError):
        write_json_object(link, {"x": 1}, symlink_policy=SymlinkPolicy.REFUSE)
    with pytest.raises(SymlinkRefusedError):
        create_owner_backup(link, symlink_policy=SymlinkPolicy.REFUSE)
    with pytest.raises(SymlinkRefusedError):
        with locked(link, symlink_policy=SymlinkPolicy.REFUSE):
            pass
    assert real.read_text(encoding="utf-8") == '{"theme": "dark"}\n'

    # PRESERVE_WRITE_TARGET updates the target while keeping the symlink intact.
    write_json_object(link, {"theme": "light"}, symlink_policy=SymlinkPolicy.PRESERVE_WRITE_TARGET)
    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {"theme": "light"}


# ---------------------------------------------------------------------------
# Concurrent locking, JSON fail-closed & owner-only backups
# ---------------------------------------------------------------------------


def test_concurrent_lock_raises_config_busy(tmp_path: Path, isolated_home: Path) -> None:
    target = tmp_path / "settings.json"
    target.write_text("{}", encoding="utf-8")
    holding, release_ev = threading.Event(), threading.Event()

    def hold() -> None:
        with locked(target, timeout=5.0):
            holding.set()
            release_ev.wait(timeout=10.0)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert holding.wait(timeout=10.0)
        with pytest.raises(ConfigBusyError):
            with locked(target, timeout=0.15):
                pass
    finally:
        release_ev.set()
        thread.join(timeout=10.0)


@pytest.mark.parametrize("raw", [b"{bad", b'{"x": NaN}', b'{"x": 1e400}', b"[]", b"\xff"])
def test_read_json_object_fails_closed(tmp_path: Path, raw: bytes) -> None:
    p = tmp_path / "bad.json"
    p.write_bytes(raw)
    with pytest.raises(ValueError):
        read_json_object(p)
    assert p.read_bytes() == raw


def test_write_json_object_rejects_non_finite_and_surrogates(tmp_path: Path) -> None:
    p = tmp_path / "out.json"
    with pytest.raises(ValueError, match="not finite"):
        write_json_object(p, {"v": float("nan")})
    with pytest.raises(ValueError, match="UTF-8"):
        write_json_object(p, {"nested": ["ok", "bad\ud800"]})
    assert not p.exists()


def test_create_owner_backup_monotonic_and_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "config.json"
    assert create_owner_backup(target) is None

    target.write_bytes(b'{"v": 1}\n')
    legacy = tmp_path / "config.json.bak"
    legacy.write_bytes(b'{"v": 0}\n')
    assert latest_owner_backup(target) == legacy

    monkeypatch.setattr(atomic_config_io.time, "time_ns", lambda: 5000)
    b1 = create_owner_backup(target)
    assert b1 == tmp_path / "config.json.bak.5000"
    assert b1.read_bytes() == b'{"v": 1}\n'

    target.write_bytes(b'{"v": 2}\n')
    b2 = create_owner_backup(target)
    assert b2 == tmp_path / "config.json.bak.5001"
    assert b1.read_bytes() == b'{"v": 1}\n'
    assert b2.read_bytes() == b'{"v": 2}\n'
    assert latest_owner_backup(target) == b2
    assert legacy.read_bytes() == b'{"v": 0}\n'

    if os.name != "nt":
        assert stat.S_IMODE(b1.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# Managed Markdown sections
# ---------------------------------------------------------------------------


def test_managed_sections_lifecycle_preserves_bom_crlf_and_user_edits() -> None:
    initial = "\ufeff# My Project Rules\r\n\r\nKeep this untouched.\r\n"
    merged = merge_managed_section(initial, "# TokenPak\n\nRule A\n", marker_name="tokenpak-rules")
    assert merged.startswith("\ufeff")
    assert "\r\n" in merged
    assert managed_section_state(merged, marker_name="tokenpak-rules")[0] == "owned"

    # Update owned block in place.
    updated = merge_managed_section(merged, "# TokenPak\n\nRule B\n", marker_name="tokenpak-rules")
    assert "Rule B" in updated
    assert "Rule A" not in updated

    # User edits inside the block -> classified user-edited and left untouched.
    edited = updated.replace("Rule B", "Rule B (user tweak)")
    assert managed_section_state(edited, marker_name="tokenpak-rules")[0] == "user-edited"
    assert (
        merge_managed_section(edited, "# TokenPak\n\nRule C\n", marker_name="tokenpak-rules")
        == edited
    )
    assert remove_managed_sections(edited, marker_name="tokenpak-rules") == (edited, 0)

    # Clean removal restores original content byte-for-byte.
    cleaned, count = remove_managed_sections(updated, marker_name="tokenpak-rules")
    assert count == 1
    assert cleaned == initial


def test_managed_sections_ignore_fenced_examples_and_reject_bad_marker_names() -> None:
    fenced = "```md\n<!-- tokenpak-companion:begin sha256=deadbeef -->\n<!-- tokenpak-companion:end -->\n```\n"
    assert managed_section_state(fenced)[0] == "absent"
    merged = merge_managed_section(fenced, "# Managed\n")
    assert managed_section_state(merged)[0] == "owned"
    cleaned, count = remove_managed_sections(merged)
    assert count == 1
    assert cleaned == fenced

    with pytest.raises(ValueError, match="Invalid managed section marker name"):
        managed_section_state("hello", marker_name="bad --> name")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a\n[]\nb\n", "a\n\nb\n"),
        ("a[]b\n", "a\nb\n"),
        ("a[]b\r\n", "a\r\nb\r\n"),
        ("a[][]b[]", "a\nb"),
        ("[]a[]", "a"),
        ("[]", ""),
    ],
)
def test_a_cut_never_joins_two_lines(text: str, expected: str) -> None:
    places = [index for index, sign in enumerate(text) if sign == "["]
    assert cut_parts(text, [(place, place + 2) for place in places]) == expected


@pytest.mark.parametrize("client", ["codex", "gemini"])
@pytest.mark.parametrize("sign", ["\x0c", "\u2028"])
def test_a_section_after_a_sign_that_ends_a_line_only_for_python(client: str, sign: str) -> None:
    from tokenpak.companion.gemini.gemini_md import remove_gemini_md_blocks

    remove = remove_managed_sections if client == "codex" else remove_gemini_md_blocks
    section = merge_managed_section("", "ours")
    assert remove(f"mine{sign}{section}more\n") == (f"mine{sign}\nmore\n", 1)
    assert remove(f"mine\n\n{section}{section}") == ("mine\n", 2)
