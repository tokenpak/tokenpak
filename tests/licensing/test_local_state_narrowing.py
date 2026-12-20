# SPDX-License-Identifier: Apache-2.0
"""What a license file gives: only what the issuer signed, and only while it is valid."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from tests.license_signing import sign, trust
from tokenpak import licensing
from tokenpak.cli.commands import features, license_cmd
from tokenpak.licensing import _signed_license, daemon_probe

PRO = "R4_smart_routing"
OTHER = "X1_ab_testing"
FUTURE, PAST = "2999-01-01T00:00:00Z", "2020-01-01T00:00:00Z"
LICENSE = {"plan": "pro", "tier": "pro", "expires_at": FUTURE, "email": "ü@example.test"}
KEY = "-".join(("SYNTHETIC", "KEY", "0123456789"))


@pytest.fixture(autouse=True)
def installed(tmp_path, monkeypatch):
    trust(monkeypatch)
    path = tmp_path / "home" / "license.json"
    path.parent.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(path.parent))
    monkeypatch.delenv("TOKENPAK_LICENSE_FILE", raising=False)
    monkeypatch.delenv("TOKENPAK_LICENSE_DEV_SHIM", raising=False)
    monkeypatch.setattr(daemon_probe, "detect_daemon_state", lambda **_: "unavailable")
    return path


def put(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path.read_bytes()


def show(capsys, *, as_json=False):
    assert license_cmd.run_license(argparse.Namespace(as_json=as_json)) == 0
    out = capsys.readouterr().out
    return json.loads(out) if as_json else out


def without(data, *names):
    return {name: value for name, value in data.items() if name not in names}


# ── The signature ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("terms", "tier"),
    [
        (LICENSE, "pro"),
        (without(LICENSE, "tier"), "pro"),
        (without(LICENSE, "plan"), "pro"),
        ({"plan": "internal"}, "pro"),
        ({"plan": "PRO", "tier": "oss"}, "pro"),
        ({"plan": "enterprise"}, "pro"),
        ({"plan": "free", "tier": "pro"}, "free"),
        ({"plan": "unknown", "tier": "pro"}, "pro"),
        ({"plan": "unknown"}, "free"),
        ({"plan": ["pro"]}, "free"),
        ({"tier": "oss"}, "free"),
    ],
)
def test_the_plan_of_a_signed_license(installed, terms, tier):
    put(installed, sign(terms))
    lic = licensing.load_license()
    assert (lic.tier, lic.status, lic.signature) == (tier, "active", "verified")
    assert licensing.is_feature_enabled(PRO) is (tier != "free")


def test_an_unsigned_plan_gives_nothing_but_can_take_away(installed):
    put(installed, {"plan": "pro"})
    assert not licensing.is_feature_enabled(PRO)
    # This is what ``activate`` writes after the Pro service has checked a license.
    put(installed, {"tier": "pro", "status": "active"})
    assert licensing.is_feature_enabled(PRO)
    put(installed, {"tier": "pro", "status": "active", "plan": "free"})
    assert not licensing.is_feature_enabled(PRO)


def changed(**more):
    return {**sign(LICENSE), **more}


BROKEN = {
    "a changed date": changed(expires_at="3000-01-01T00:00:00Z"),
    "a new field": changed(features_override=[PRO]),
    "a lost field": without(sign(LICENSE), "expires_at"),
    "no envelope": {**LICENSE, "signature": None},
    "a text as envelope": {**LICENSE, "signature": "signed"},
    "another algorithm": changed(signature={**sign(LICENSE)["signature"], "algorithm": "none"}),
    "no algorithm": changed(signature=without(sign(LICENSE)["signature"], "algorithm")),
    "no value": changed(signature=without(sign(LICENSE)["signature"], "value")),
    "a wrong value": changed(signature={"algorithm": "ed25519", "value": "é"}),
    "a short value": changed(signature={"algorithm": "ed25519", "value": "AAAA"}),
    "a number": changed(signature={"algorithm": "ed25519", "value": 5}),
}


@pytest.mark.parametrize("case", BROKEN)
def test_a_wrong_signature_gives_nothing(installed, case, capsys):
    put(installed, BROKEN[case])
    lic = licensing.load_license()
    assert (lic.tier, lic.status) == ("free", "unverified") and lic.features_override == []
    assert not licensing.is_feature_enabled(PRO)
    assert "signature of the license file is not right" in show(capsys)
    assert features.cmd_features_explain(argparse.Namespace(feature=PRO, as_json=True)) == 0
    assert "signature" in json.loads(capsys.readouterr().out)["reason"]


def test_a_license_with_a_newer_key_is_named(installed):
    envelope = {**sign(LICENSE)["signature"], "key_id": "tokenpak-license-v9", "value": "AAAA"}
    put(installed, {**LICENSE, "signature": envelope})
    assert licensing.load_license().signature == "unknown_key"
    before = installed.read_bytes()
    assert licensing.activate(KEY).error == "license_already_installed"
    assert installed.read_bytes() == before


# ── The notes of TokenPak Pro ────────────────────────────────────────────────

NARROW = [
    ({"local_state": {"revoked": True}}, "revoked"),
    ({"local_state": {"last_revalidation_status": "downgraded-no_active_grant"}}, "revoked"),
    ({"local_state": {"last_revalidation_status": "Rejected-403"}}, "revoked"),
    ({"revoked": True, "revoked_at": "2026-01-01"}, "revoked"),
    ({"last_revalidation_status": "rejected-410"}, "revoked"),
]


@pytest.mark.parametrize(("notes", "status"), NARROW)
def test_notes_take_a_signed_license_away(installed, notes, status, capsys):
    put(installed, sign({**LICENSE, "features_override": [PRO]}) | notes)
    lic = licensing.load_license()
    assert (lic.status, lic.signature) == (status, "verified")
    assert not licensing.is_feature_enabled(PRO) and not licensing.is_feature_enabled(OTHER)
    assert show(capsys, as_json=True)["enabled_gated_count"] == 0
    assert f"This license is {status}, so Pro is not active" in show(capsys)


@pytest.mark.parametrize("field", ["status", "activation_state"])
@pytest.mark.parametrize("status", ["revoked", " Suspended ", "offline-expired", "degraded"])
def test_a_signed_status_takes_it_away(installed, field, status):
    put(installed, sign({**LICENSE, field: status}))
    assert licensing.load_license().status == status.strip().lower()
    assert not licensing.is_feature_enabled(PRO)


@pytest.mark.parametrize(
    "notes",
    [
        {"tier": "pro", "plan": "pro", "status": "active", "features_override": [PRO, OTHER]},
        {"expires_at": FUTURE, "grace_days": 9_999},
        {"revoked": False, "last_revalidation_status": "ok"},
    ],
)
def test_notes_never_give_anything(installed, notes):
    for terms in ({"plan": "free"}, {**LICENSE, "expires_at": PAST}, {**LICENSE, "revoked": True}):
        put(installed, sign(terms) | {"local_state": notes})
        assert not licensing.is_feature_enabled(PRO), terms
    put(installed, {"local_state": notes})
    assert not licensing.is_feature_enabled(PRO)


@pytest.mark.parametrize("notes", [None, "revoked", ["revoked"], {"revoked": "no"}, {"x": 1}])
def test_odd_notes_change_nothing(installed, notes):
    put(installed, sign(LICENSE) | {"local_state": notes})
    assert licensing.is_feature_enabled(PRO)


# ── Single features ──────────────────────────────────────────────────────────


def test_single_features_need_a_valid_license(installed, capsys):
    terms = {"plan": "free", "features_override": [PRO]}
    put(installed, sign(terms))
    assert licensing.is_feature_enabled(PRO) and not licensing.is_feature_enabled(OTHER)
    assert features.cmd_features_explain(argparse.Namespace(feature=PRO, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "The license gives this feature."
    put(installed, sign({**terms, "expires_at": PAST}))
    assert not licensing.is_feature_enabled(PRO)
    put(installed, {"status": "pending_validation", "features_override": [PRO]})
    assert not licensing.is_feature_enabled(PRO)


@pytest.mark.parametrize(
    "odd",
    [
        {"seats": "many"},
        {"seats": [1]},
        {"features_override": 5},
        {"features_override": "R4_smart_routing"},
        {"features_override": [1, None, {}]},
        {"email": 5},
    ],
)
def test_an_odd_file_does_not_stop_the_command(installed, odd, capsys):
    put(installed, {"tier": "free", **odd})
    assert not licensing.is_feature_enabled(PRO)
    assert show(capsys, as_json=True)["seats"] == 1
    show(capsys)


@pytest.mark.parametrize("expires_at", [0, False, [], {}, "soon"])
def test_an_unreadable_end_is_an_end(installed, expires_at):
    put(installed, sign({**LICENSE, "expires_at": expires_at}))
    assert licensing.summary_for_cli()["status"] == "expired"
    assert not licensing.is_feature_enabled(PRO)


# ── tokenpak activate <file> ─────────────────────────────────────────────────


@pytest.fixture
def given(tmp_path):
    return tmp_path / "my license.json"


def activate(value, capsys):
    """The exit code and the text of ``tokenpak activate``."""
    try:
        code = license_cmd.run_activate(argparse.Namespace(key=str(value), email=""))
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_a_signed_file_is_installed_as_the_issuer_signed_it(installed, given, capsys):
    terms = sign(LICENSE)
    notes = {"local_state": {"last_revalidated_at": "2999-01-01"}, "account_id": "a"}
    given.write_bytes(b"\xef\xbb\xbf" + json.dumps({**terms, **notes}, ensure_ascii=False).encode())
    code, text = activate(given, capsys)
    assert code == 0 and f"License installed: TokenPak Pro, valid until {FUTURE}" in text
    assert str(installed) in text
    assert json.loads(installed.read_text(encoding="ascii")) == terms
    assert licensing.is_feature_enabled(PRO)
    assert not list(installed.parent.glob("*.tmp"))
    if os.name != "nt":
        assert installed.stat().st_mode & 0o77 == 0
    # Again, and with the installed file itself.
    before = installed.read_bytes()
    for path in (given, installed):
        code, text = activate(path, capsys)
        assert code == 0 and "already active" in text
    assert installed.read_bytes() == before


def test_a_file_in_the_current_folder_or_the_home(installed, given, monkeypatch, capsys):
    put(given, sign(LICENSE))
    monkeypatch.chdir(given.parent)
    assert activate(given.name, capsys)[0] == 0
    assert licensing.deactivate()
    monkeypatch.setenv("HOME", str(given.parent))
    monkeypatch.setenv("USERPROFILE", str(given.parent))
    assert activate(f"~/{given.name}", capsys)[0] == 0


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b"", "not_a_signed_license"),
        (b"\xff\xfe{\x00}\x00", "not_a_signed_license"),
        (b"[" * 100_000, "not_a_signed_license"),
        (b"[1]", "not_a_signed_license"),
        (json.dumps(LICENSE).encode(), "not_a_signed_license"),
        (json.dumps(changed(tier="internal")).encode(), "signature_signature_mismatch"),
        (json.dumps(sign({**LICENSE, "expires_at": PAST})).encode(), "license_expired"),
        (json.dumps(sign(LICENSE) | {"revoked": True}).encode(), "license_revoked"),
        (json.dumps(sign(LICENSE)).encode() + b" " * 1_000_000, "license_file_too_large"),
    ],
)
def test_a_wrong_file_changes_nothing(installed, given, content, error, capsys):
    given.write_bytes(content)
    for before in (None, put(installed, sign({**LICENSE, "email": "a@example.test"}))):
        if before is None:
            installed.unlink(missing_ok=True)
        else:
            installed.write_bytes(before)
        code, text = activate(given, capsys)
        assert code == 1 and f"detail: {error}" in text
        assert (installed.read_bytes() if installed.exists() else None) == before


def test_a_path_is_never_stored_as_a_key(installed, given, monkeypatch, capsys):
    """Before, ``activate tokenpak-license.json`` stored this name as the key."""
    folder = given.parent / "0123456789012345678"
    folder.mkdir()
    monkeypatch.chdir(given.parent)
    paths = ["tokenpak-license.json", "./tokenpak-license.json.bak", "tokenpak-license.TXT"]
    paths += ["../tokenpak-license-of-me", "~/tokenpak-license-of-me", f"{folder.name}/"]
    paths += [given, folder, f"{folder.name}/license", folder / "license", "x" * 5_000 + ".json"]
    for value in paths:
        code, text = activate(value, capsys)
        assert code == 1 and "no_license_file" in text, value
    assert not installed.exists()
    for key in (KEY, "/abcdefghijklmnopq", "abc/defghijk.lmnop+q==", "abcdefghijklmnopq/"):
        assert activate(key, capsys)[0] == 0
        assert json.loads(installed.read_text())["key"] == key


@pytest.mark.parametrize("name", ["pro", "internal", "team", "enterprise"])
@pytest.mark.parametrize("field", ["plan", "tier"])
def test_a_key_never_replaces_a_signed_pro_license(installed, given, name, field, capsys):
    """Also not one that this version of TokenPak cannot check."""
    newer = {"algorithm": "ed25519", "key_id": "tokenpak-license-v9", "value": "AAAA"}
    terms = {field: name, "expires_at": FUTURE}
    for data in ({**terms, "signature": newer}, sign(terms), {**sign(terms), "x": 1}):
        before = put(installed, data)
        put(given, sign({"plan": "free"}))
        for value in (KEY, given):
            code, text = activate(value, capsys)
            assert code == 1 and "license_already_installed" in text
        assert installed.read_bytes() == before


@pytest.mark.parametrize(
    "notes",
    [
        {"local_state": {"revoked": True}},
        {"revoked": True, "account_id": "a"},
        {"last_revalidation_status": "rejected-410", "local_state": None},
        {
            "last_revalidation_status": "rejected-410",
            "local_state": {"last_revalidation_status": "ok"},
        },
        {"revoked": True, "local_state": {"revoked": False}},
        {"revoked": False, "local_state": {"revoked": True}},
    ],
)
def test_the_notes_stay_when_a_changed_file_is_repaired(installed, given, notes, capsys):
    for terms in (sign({**LICENSE, "revoked": False}), sign(LICENSE)):
        put(given, terms)
        envelope = terms["signature"]
        changes = [{}, {"email": "x"}, {"signature": {**envelope, "more": 1}}]
        changes += [{"signature": {**envelope, "value": envelope["value"] + "=\n"}}]
        for change in changes:
            before = put(installed, terms | notes | change)
            code, text = activate(given, capsys)
            assert code == 1 and "it is revoked" in text and installed.read_bytes() == before
    # Other notes do not stop it, and they stay too.
    harmless = {"last_revalidated_at": "2026-01-01", "local_state": {"machine": 1}}
    put(installed, terms | harmless | {"email": "x"})
    assert activate(given, capsys)[0] == 0
    stored = json.loads(installed.read_text())
    local = {"last_revalidated_at": "2026-01-01", "machine": 1}
    assert stored == {**terms, "local_state": local}
    assert licensing.is_feature_enabled(PRO)


def test_the_commands_say_why_a_license_gives_nothing(installed, capsys):
    single = {"plan": "free", "features_override": [PRO]}
    for terms, notes, state in (
        (LICENSE, {"revoked": True}, "revoked"),
        (LICENSE, {"degraded": True}, "degraded"),
        ({**LICENSE, "expires_at": PAST}, {}, "expired"),
        (single, {"revoked": True}, "revoked"),
        ({**single, "expires_at": PAST}, {}, "expired"),
    ):
        # ``degraded`` is a part of the license, and the others are notes about it.
        signed = sign(terms | notes) if "degraded" in notes else sign(terms) | notes
        put(installed, signed)
        text = show(capsys)
        assert f"Status    {state}" in text and "Entitlement" not in text
        assert f"This license is {state}" in text or "License expired" in text
        row = features._row(PRO, "Pro", "free", licensing.load_license())
        assert row["state"] == "locked" and state in row["reason"].lower()
        if terms is LICENSE:
            code, text = activate(KEY, capsys)
            assert code == 1 and f"(status: {state})" in text


def test_the_text_after_an_activation(installed, given, monkeypatch, capsys):
    ended = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    put(given, sign({**LICENSE, "expires_at": ended, "grace_days": 7}))
    monkeypatch.setattr(licensing.importlib.util, "find_spec", lambda name: None)
    code, text = activate(given, capsys)
    assert code == 0 and f"It ended on {ended} and works for 7 more days" in text
    assert "need the TokenPak Pro package, which is not installed" in text
    installed.unlink()
    put(given, sign(LICENSE))
    monkeypatch.setattr(licensing.importlib.util, "find_spec", lambda name: object())
    code, text = activate(given, capsys)
    assert code == 0 and f"valid until {LICENSE['expires_at']}" in text and "package" not in text


def test_a_license_with_odd_text_is_not_right():
    for odd in ("\ud800", float("nan")):
        assert _signed_license.check({**sign(LICENSE), "email": odd})[0] is None


def test_the_same_key_says_the_real_state(installed, capsys):
    terms = {**LICENSE, "key": KEY}
    put(installed, sign(terms))
    code, text = activate(KEY, capsys)
    assert code == 0 and "already active" in text
    for data, state in (
        (sign(terms) | {"revoked": True}, "revoked"),
        ({**sign(terms), "email": "x"}, "unverified"),
    ):
        put(installed, data)
        code, text = activate(KEY, capsys)
        assert code == 1 and f"it is {state}" in text


def test_a_renewed_license_replaces_the_installed_one(installed, given, capsys):
    old = put(installed, sign(LICENSE) | {"local_state": {"revoked": True}})
    # The same license again does not remove the note of the license server.
    put(given, sign(LICENSE))
    code, text = activate(given, capsys)
    assert code == 1 and "installed already, and it is revoked" in text
    assert installed.read_bytes() == old
    # A key does not replace a signed license either.
    assert activate(KEY, capsys)[0] == 1 and installed.read_bytes() == old
    put(given, sign({**LICENSE, "expires_at": "2998-01-01T00:00:00Z"}))
    assert activate(given, capsys)[0] == 0
    assert licensing.is_feature_enabled(PRO)
    # A license without Pro does not replace one with Pro.
    put(given, sign({"plan": "free"}))
    code, text = activate(given, capsys)
    assert code == 1 and "license_already_installed" in text
    assert licensing.is_feature_enabled(PRO)


def test_a_license_file_replaces_a_stored_key(installed, given, capsys):
    code, text = activate(KEY, capsys)
    assert code == 0 and "A key alone does not unlock Pro" in text and "✅" not in text
    assert "a key alone does not unlock Pro" in show(capsys)
    put(given, sign(LICENSE))
    assert activate(given, capsys)[0] == 0
    assert "signed file" in show(capsys)


def test_a_full_disk_keeps_the_installed_license(installed, given, monkeypatch, capsys):
    before = put(installed, sign(LICENSE))
    put(given, sign({**LICENSE, "email": "b@example.test"}))

    def full(*_args):
        raise OSError("no space left")

    monkeypatch.setattr(licensing.os, "replace", full)
    code, text = activate(given, capsys)
    assert code == 1 and "Could not write license file" in text
    assert installed.read_bytes() == before


def test_the_key_of_the_issuer_is_the_default():
    """The tests above use another key. A real license needs this one."""
    import hashlib
    import importlib

    module = importlib.reload(_signed_license)
    digest = "4099bd663a496f39aa907afb8083fa42197265624db26d0141dbc47b791ae6e3"
    assert hashlib.sha256(module.PUBLIC_KEY.encode()).hexdigest() == digest
    assert module.check(sign(LICENSE)) == (None, "signature_mismatch")
