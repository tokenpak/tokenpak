# SPDX-License-Identifier: Apache-2.0

import io
import json
import os
from contextlib import redirect_stdout
from decimal import localcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.cli.test_home_migrate import (
    _boundary_row,
    _doctor_row,
    _old_receipt,
    _split_fixture,
    run,
)
from tests.cli.test_home_migrate import homes as homes
from tokenpak import _paths
from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.core import config_loader


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="deep-array"),
        pytest.param(b'{"a":' * 100_000 + b"0" + b"}" * 100_000, id="deep-object"),
        pytest.param(b'{"epoch":' + b"1" * 5000 + b"}", id="large-integer"),
        pytest.param(b"\xff", id="invalid-utf8"),
        pytest.param(b"", id="empty-document"),
        pytest.param(b"\xef\xbb\xbf", id="bom-only"),
        pytest.param(b"[]", id="list-root"),
        pytest.param(b"{}", id="empty-object-root"),
        pytest.param(b"null", id="null-root"),
        pytest.param(b'""', id="string-root"),
        pytest.param(b"0", id="number-root"),
        pytest.param(b"false", id="boolean-root"),
    ],
)
def test_doctor_leaves_migration_unverified_for_unusable_receipt(homes, capsys, document):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _paths.migration_receipt_path().write_bytes(document)

    assert not _paths.migration_receipt_complete(_paths.read_migration_receipt())
    assert _paths.legacy_written_since_migration() is None
    assert _boundary_row(capsys)["status"] == "warn"


@pytest.mark.parametrize(
    "unresolved",
    [
        pytest.param(None, id="null"),
        pytest.param({}, id="empty-object"),
        pytest.param({"path": "config.yaml"}, id="object"),
        pytest.param("", id="empty-string"),
        pytest.param("config.yaml", id="string"),
        pytest.param("\ud800", id="lone-surrogate"),
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
        pytest.param(0.5, id="fractional"),
        pytest.param(10**400, id="integer-beyond-float-range"),
        pytest.param(False, id="false"),
        pytest.param(True, id="true"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(float("-inf"), id="negative-infinity"),
    ],
)
def test_doctor_keeps_legacy_home_when_receipt_unresolved_is_not_a_list(homes, capsys, unresolved):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    assert run(apply=True) == 0
    capsys.readouterr()
    path = _paths.migration_receipt_path()
    receipt = _paths.read_migration_receipt()
    assert _paths.migration_receipt_complete(receipt)
    receipt["unresolved"] = unresolved
    path.write_text(json.dumps(receipt), encoding="utf-8")

    (legacy / "config.yaml").write_text("a: 1\nb: 2\n", encoding="utf-8")
    os.utime(legacy / "config.yaml", (1_700_000_000, 1_700_000_000))
    row = _boundary_row(capsys)
    assert "migration incomplete: items unresolved" in row["message"]
    assert "Keep it." in row["detail"]
    assert _doctor_row(capsys, "home_config") is not None
    assert not _paths.migration_receipt_complete(_paths.read_migration_receipt())


def test_doctor_reports_known_conflicts_even_when_unresolved_is_malformed(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _paths.migration_receipt_path().write_text(
        '{"summary": {"CONFLICT": 2}, "unresolved": false}', encoding="utf-8"
    )
    assert "2 unresolved" in _boundary_row(capsys)["message"]
    assert not _paths.migration_receipt_complete(_paths.read_migration_receipt())


@pytest.mark.parametrize(
    ("count", "config_newer"),
    [(4, True), (5, True), (6, True), (999, True), (1000, True), (1001, True), (1001, False)],
)
def test_doctor_checks_config_independently_of_legacy_scan_limit(
    homes, capsys, monkeypatch, count, config_newer
):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    config.write_text("a: 9\nb: 2\n", encoding="utf-8")
    receipt_ns = 1_700_000_000_000_000_000
    later_ns = receipt_ns + 2_000_000_000
    config_ns = later_ns if config_newer else receipt_ns - 2_000_000_000
    os.utime(config, ns=(config_ns, config_ns))
    artifacts = legacy / "artifacts"
    artifacts.mkdir()
    for number in range(count):
        sibling = artifacts / f"{number:04}.json"
        sibling.touch()
        os.utime(sibling, ns=(later_ns, later_ns))
    _paths.migration_receipt_path().write_text(
        '{"summary": {}, "epoch": 1700000000}', encoding="utf-8"
    )

    expected = [f"artifacts/{number:04}.json" for number in range(count)]
    if config_newer:
        expected.append("config.yaml")
    assert _paths.legacy_written_since_migration() == expected[:5]
    assert _paths.legacy_written_since_migration(limit=1000) == expected[:1000]
    assert config_loader.load_config() == {"a": 1}
    iterdir = Path.iterdir
    scans = 0

    def count_artifact_scans(path):
        nonlocal scans
        if path == artifacts:
            scans += 1
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", count_artifact_scans)
    row = _doctor_row(capsys, "home_config")
    if config_newer:
        assert row and row["status"] == "warn"
        assert "Legacy-only settings: b." in row["detail"]
    else:
        assert row is None
    assert scans == 1


@pytest.mark.parametrize(
    ("legacy_yaml", "receipt", "warn"),
    [
        (None, '{"summary": {}, "epoch": 0}', False),
        ("a: 9\n", '{"summary": {}, "epoch": 0}', False),
        ("a: 9\nb: 2\n", '{"summary": {}, "epoch": 4102444800}', False),
        ("a: 9\nb: 2\n", None, True),
        ("a: 9\nb: 2\n", "", True),
        ("a: 9\nb: 2\n", "\ufeff", True),
        ("a: 9\nb: 2\n", "[]", True),
        ("a: 9\nb: 2\n", '{"summary": {}, "status": []}', True),
    ],
)
def test_doctor_preserves_legacy_settings_warning_conditions(
    homes, capsys, legacy_yaml, receipt, warn
):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    if legacy_yaml is None:
        config.unlink()
        (legacy / "budget.db").touch()
    else:
        config.write_text(legacy_yaml, encoding="utf-8")
    if receipt is not None:
        _paths.migration_receipt_path().write_text(receipt, encoding="utf-8")

    assert config_loader.load_config() == {"a": 1}
    assert (_doctor_row(capsys, "home_config") is not None) == warn


@pytest.mark.parametrize("precision", [28, 6])
@pytest.mark.parametrize(
    ("stored_ns", "epoch", "newer"),
    [
        (-1, "1700000000", False),
        (0, "1700000000", False),
        (1, "1700000000", True),
        (100, '"1700000000.000000100"', False),
        (100, '"1700000000.000000101"', False),
        (100, "1700000000.000000099", True),
        (0, "1700000000.000000001", False),
        (0, "1699999999.999999999", True),
        (-2_000_000_000, "1700000000", False),
        (2_000_000_000, "1700000000", True),
        (500_000_000, "1700000000", True),
        (750_000_000, "1700000000.25", True),
        (750_000_000, '"1700000000.25"', True),
    ],
)
def test_doctor_compares_observed_mtime_without_float_rounding(
    homes, capsys, monkeypatch, stored_ns, epoch, newer, precision
):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    config.write_text("a: 1\nb: 2\n", encoding="utf-8")
    _paths.migration_receipt_path().write_text(
        '{"summary": {}, "epoch": ' + epoch + "}", encoding="utf-8"
    )
    stat = Path.stat
    mtime_ns = 1_700_000_000_000_000_000 + stored_ns

    def config_stat(path, **kwargs):
        actual = stat(path, **kwargs)
        if path == config:
            return SimpleNamespace(
                st_mode=actual.st_mode,
                st_nlink=actual.st_nlink,
                st_mtime_ns=mtime_ns,
                st_mtime=mtime_ns / 1_000_000_000,
            )
        return actual

    monkeypatch.setattr(Path, "stat", config_stat)
    with localcontext() as context:
        context.prec = precision
        boundary = _boundary_row(capsys)
        assert ("legacy home written after migration" in boundary["message"]) == newer
        assert (_doctor_row(capsys, "home_config") is not None) == newer


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        pytest.param("invalid", 1, id="malformed"),
        pytest.param(float("inf"), 1, id="positive-infinity"),
        pytest.param(float("-inf"), 1, id="negative-infinity"),
        pytest.param(float("nan"), 1, id="nan"),
        pytest.param(0, 1, id="listed-work-outranks-zero"),
        pytest.param(2, 2, id="finite"),
    ],
)
def test_doctor_reports_unresolved_migration_receipt_counts(homes, capsys, count, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {"CONFLICT": count}, "unresolved": [{"path": "config.yaml"}]}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert f"migration incomplete: {expected} unresolved" in row["message"]
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]
    assert "`tokenpak home migrate`" in row["detail"]
    assert "`tokenpak home migrate --apply`" in row["detail"]


@pytest.mark.parametrize(
    "count",
    [
        pytest.param(float("inf"), id="positive-infinity"),
        pytest.param(float("-inf"), id="negative-infinity"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(-1, id="negative-number"),
        pytest.param("-3", id="negative-text"),
        pytest.param(0.5, id="fractional-number"),
        pytest.param(False, id="boolean"),
        pytest.param("0.5", id="fractional-text"),
        pytest.param(None, id="null-count"),
    ],
)
def test_doctor_keeps_legacy_home_with_unverified_receipt_count(homes, capsys, count):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert "migration incomplete: items unresolved" in row["message"]
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]
    assert "`tokenpak home migrate`" in row["detail"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="missing-summary-and-list"),
        pytest.param({"summary": None}, id="null-summary"),
        pytest.param({"summary": []}, id="wrong-type-summary"),
        pytest.param({"unresolved": None}, id="null-list"),
        pytest.param({"unresolved": {}}, id="wrong-type-list"),
    ],
)
def test_doctor_keeps_legacy_home_without_count_evidence(homes, capsys, body):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]


@pytest.mark.parametrize("count", [0, 0.0, "0"])
def test_doctor_accepts_a_finite_zero_in_summary_only_receipt(homes, capsys, count):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "pass"
    assert "migrated on" in row["message"]


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (2, 2),
        (2.0, 2),
        ("2", 2),
        pytest.param(" \t+002\n", 2, id="signed-padded-integer-text"),
        pytest.param("1_000", 1000, id="underscores-in-integer-text"),
        pytest.param("\u0662", 2, id="unicode-decimal-digit"),
        pytest.param(10**400, 10**400, id="integer-beyond-float-range"),
        pytest.param(str(10**400), 10**400, id="integer-text-beyond-float-range"),
    ],
)
def test_doctor_counts_summary_only_conflicts(homes, capsys, count, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert f"migration incomplete: {expected} unresolved" in row["message"]


@pytest.mark.parametrize(
    ("summary_fields", "status"),
    [
        pytest.param({}, "pass", id="empty-list-without-summary"),
        pytest.param({"summary": None}, "pass", id="empty-list-fallback-for-null-summary"),
        pytest.param(
            {"summary": {"CONFLICT": None}}, "pass", id="empty-list-fallback-for-null-count"
        ),
        pytest.param({"summary": {}}, "pass", id="missing-conflict-key-means-zero"),
        pytest.param({"summary": {"CONFLICT": 2}}, "warn", id="empty-list-keeps-summary-conflicts"),
    ],
)
def test_doctor_interprets_explicit_empty_list(homes, capsys, summary_fields, status):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"status": "complete", "unresolved": [], "epoch": 4102444800, **summary_fields}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == status
    if status == "warn":
        assert "2 unresolved" in row["message"]


@pytest.mark.parametrize(
    ("epoch_json", "expected"),
    [
        pytest.param(None, "unknown", id="missing"),
        pytest.param('"invalid"', "unknown", id="malformed"),
        pytest.param('"_1"', "unknown", id="misplaced-underscore"),
        pytest.param("null", "unknown", id="null"),
        pytest.param("[]", "unknown", id="list"),
        pytest.param("true", "unknown", id="boolean"),
        pytest.param(r'"\ud800"', "unknown", id="lone-surrogate"),
        pytest.param("-1", "unknown", id="negative"),
        pytest.param("NaN", "unknown", id="nan"),
        pytest.param("Infinity", "unknown", id="infinity"),
        pytest.param("-Infinity", "unknown", id="negative-infinity"),
        pytest.param('"NaN"', "unknown", id="nan-text"),
        pytest.param('"Infinity"', "unknown", id="infinity-text"),
        pytest.param('"-Infinity"', "unknown", id="negative-infinity-text"),
        pytest.param(str(10**400), "unknown", id="overflow"),
        pytest.param('"1e400"', "unknown", id="text-overflow"),
        pytest.param("1e20", "unknown", id="future-float"),
        pytest.param('"1e20"', "unknown", id="future-text"),
        pytest.param(str(10**100), "unknown", id="huge-integer"),
        pytest.param("1e308", "unknown", id="huge-finite-float"),
        pytest.param("253402300800", "unknown", id="year-10000"),
        pytest.param('"253402300800"', "unknown", id="year-10000-text"),
        pytest.param("253402300800.000001", "unknown", id="just-above-bound"),
        pytest.param('"-1e-9999"', "unknown", id="negative-text-underflow"),
        pytest.param("-1e-9999", "unknown", id="negative-number-underflow"),
        pytest.param("253402300799.999999", "quiet", id="just-below-bound"),
        pytest.param('"253402300799.999999"', "quiet", id="just-below-bound-text"),
        pytest.param("1700000000", "quiet", id="equal-mtime"),
        pytest.param('"  +1_700_000_000.5  "', "quiet", id="later-numeric-text"),
        pytest.param("1699999999.5", "newer", id="earlier-fractional-epoch"),
        pytest.param("1699999999.999999999", "newer", id="epoch-rounds-to-mtime"),
        pytest.param("0", "newer", id="zero"),
    ],
)
def test_doctor_checks_receipt_epoch_for_legacy_writes(homes, capsys, epoch_json, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    legacy_config = legacy / "config.yaml"
    legacy_config.write_text("a: 1\nb: 2\n", encoding="utf-8")
    os.utime(legacy_config, (1700000000, 1700000000))
    # Keep the original JSON number so the test fixture does not round it.
    epoch_field = "" if epoch_json is None else f', "epoch": {epoch_json}'
    _paths.migration_receipt_path().write_text(
        '{"summary": {}' + epoch_field + "}", encoding="utf-8"
    )

    boundary = _boundary_row(capsys)
    config = _doctor_row(capsys, "home_config")
    if expected == "quiet":
        assert boundary["status"] == "pass"
        assert "can be removed" in boundary["detail"]
        assert config is None
    else:
        assert boundary["status"] == "warn", boundary
        assert "can be removed" not in boundary["detail"]
        assert config and config["status"] == "warn"
        if expected == "unknown":
            assert "could not check for later legacy writes" in boundary["message"]
            assert "Keep it." in boundary["detail"]
        else:
            assert "legacy home written after migration" in boundary["message"]
            assert "config.yaml" in boundary["detail"]


MODES = ["default", "verbose", "json"]


def _doctor_strict_utf8(mode, *, fix=False, claude_code=False):
    """Run Doctor into a strict UTF-8 stream; return (exit code, text, parsed JSON or None)."""
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", write_through=True)
    with redirect_stdout(out):
        code = run_doctor(
            fix=fix, verbose=mode == "verbose", output_json=mode == "json", claude_code=claude_code
        )
    out.flush()
    text = raw.getvalue().decode("utf-8")
    out.detach()
    if mode != "json":
        return code, text, None
    parsed = json.loads(text)

    def encodable(value):
        if isinstance(value, str):
            value.encode("utf-8")
        elif isinstance(value, dict):
            for key, item in value.items():
                encodable(key)
                encodable(item)
        elif isinstance(value, list):
            for item in value:
                encodable(item)

    encodable(parsed)  # a strict consumer can re-encode every decoded string
    return code, text, parsed


def _check_row(parsed, name):
    return next((c for c in parsed["checks"] if c["check"] == name), None)


def _expect_in_mode(mode, parsed, text, row_name, *, message=None, detail=None):
    """Assert exact rendered text for each mode; detail lines show only with --verbose or --json."""
    if mode == "json":
        row = _check_row(parsed, row_name)
        assert row is not None
        if message is not None:
            assert message in row["message"]
        if detail is not None:
            assert detail in row["detail"]
    else:
        if message is not None:
            assert message in text
        if detail is not None:
            assert (detail in text) == (mode == "verbose")


@pytest.fixture
def surrogate_home(tmp_path, monkeypatch):
    """A home whose name has valid Unicode and a lone surrogate (POSIX undecodable byte)."""
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    home = tmp_path / "caf\u00e9-\udcff"
    if os.name != "posix":
        pytest.skip("this filesystem cannot create a name from an undecodable byte")
    os.mkdir(home)
    monkeypatch.setattr(Path, "home", lambda: home)
    from tokenpak.cli.commands import home_migrate

    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    return home


@pytest.mark.parametrize("mode", MODES)
def test_doctor_displays_legacy_filenames_in_strict_utf8(homes, monkeypatch, mode):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _paths.migration_receipt_path().write_text('{"summary": {}, "epoch": 0}', encoding="utf-8")
    valid_name = "artifacts/caf\u00e9.db"
    undecodable_name = "artifacts/odd\udcff.db"
    if os.name == "posix":
        (legacy / "artifacts").mkdir()
        (legacy / valid_name).touch()
        with open(os.fsencode(legacy) + b"/artifacts/odd\xff.db", "wb"):
            pass
        newer = _paths.legacy_written_since_migration()
        assert newer is not None
        assert {valid_name, undecodable_name} <= set(newer[:3])
    else:
        # Windows cannot create a filename from an undecodable POSIX byte.
        monkeypatch.setattr(
            _paths, "legacy_written_since_migration", lambda: [valid_name, undecodable_name]
        )

    code, text, parsed = _doctor_strict_utf8(mode)

    assert code in (1, 2)  # a warning (or a failure elsewhere): never a crash
    _expect_in_mode(
        mode,
        parsed,
        text,
        "home_boundary",
        message="legacy home written after migration",
    )
    if mode != "default":
        detail = text if parsed is None else _check_row(parsed, "home_boundary")["detail"]
        assert valid_name in detail
        assert r"artifacts/odd\xff.db" in detail
    if mode == "json":
        assert _check_row(parsed, "home_boundary")["status"] == "warn"
        assert parsed["exit_code"] == code


@pytest.mark.parametrize("mode", MODES)
def test_doctor_displays_legacy_yaml_keys_in_strict_utf8(homes, mode):
    legacy, canonical = homes
    (legacy / "config.yaml").write_text(
        '"caf\\u00e9": 1\n"odd\\ud800": 2\na: 1\n', encoding="utf-8"
    )
    canonical.mkdir()
    (canonical / "config.yaml").write_text("a: 1\n", encoding="utf-8")

    code, text, parsed = _doctor_strict_utf8(mode)

    assert code in (1, 2)
    _expect_in_mode(
        mode,
        parsed,
        text,
        "home_config",
        message="Ignored settings    2 only in ",
        detail="Legacy-only settings: caf\u00e9, odd\\ud800.",
    )
    if mode == "json":
        assert _check_row(parsed, "home_config")["status"] == "warn"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fixture", ["posix-undecodable", "portable-patch"])
def test_doctor_displays_default_monitor_db_path_in_strict_utf8(
    request, tmp_path, monkeypatch, mode, fixture
):
    if fixture == "posix-undecodable":
        home = request.getfixturevalue("surrogate_home") / ".tpk"
        home.mkdir()
        expected_path = str(home / "monitor.db").replace("\udcff", "\\xff")
    else:
        # A filesystem that rejects the name still gets the same check from a patched home.
        monkeypatch.delenv("TOKENPAK_DB", raising=False)
        monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
        home = tmp_path / "caf\u00e9-\ud800"
        monkeypatch.setattr(_paths, "home", lambda: home)
        monkeypatch.setattr(_paths, "monitor_db", lambda *a, **k: None)
        expected_path = str(home / "monitor.db").replace("\ud800", "\\ud800")

    code, text, parsed = _doctor_strict_utf8(mode)

    assert code in (1, 2)
    expected = f"Monitor DB          not found \u2014 {expected_path}"
    assert "caf\u00e9-" in expected
    _expect_in_mode(mode, parsed, text, "db_rowcount", message=expected)
    if mode == "json":
        assert _check_row(parsed, "db_rowcount")["status"] == "expected"  # before setup


@pytest.mark.parametrize("mode", MODES)
def test_doctor_displays_legacy_home_warning_path_in_strict_utf8(surrogate_home, mode):
    legacy = surrogate_home / ".tokenpak"
    legacy.mkdir()
    (legacy / "config.yaml").write_text("a: 1\n", encoding="utf-8")

    code, text, parsed = _doctor_strict_utf8(mode)

    assert code in (1, 2)
    expected_legacy = str(legacy).replace("\udcff", "\\xff")
    _expect_in_mode(
        mode,
        parsed,
        text,
        "home_boundary",
        message=f"~/.tpk/ boundary    legacy: {expected_legacy}",
    )
    if mode == "json":
        assert _check_row(parsed, "home_boundary")["status"] == "warn"


@pytest.mark.parametrize("mode", ["default", "verbose"])
@pytest.mark.parametrize("scenario", ["create", "reset"])
def test_doctor_displays_fix_output_paths_in_strict_utf8(surrogate_home, mode, scenario):
    # Direct prints of paths: "Created <dir>", "Backed up invalid config", "Created <config>".
    canonical = surrogate_home / ".tpk"
    canonical.mkdir()
    config = _paths.config_write_path()
    if scenario == "reset":
        config.write_text("a: [\n", encoding="utf-8")

    code, text, _ = _doctor_strict_utf8(mode, fix=True)

    def shown(path):
        return str(path).replace("\udcff", "\\xff")

    assert code == (2 if scenario == "reset" else 1)
    assert f"  \u2713 Created {shown(canonical / 'cache')}" in text
    assert f"  \u2713 Created {shown(config)}" in text
    assert "caf\u00e9-\\xff" in text
    if scenario == "reset":
        (copy,) = [file for file in canonical.glob("config.yaml*") if file != config]
        assert f"  \u2713 Backed up invalid config \u2192 {shown(copy)}" in text.splitlines()
        assert copy.read_text(encoding="utf-8") == "a: [\n"
    assert (canonical / "cache").is_dir()


def test_doctor_verbose_shows_valid_unicode_env_conflict_verbatim(homes, monkeypatch):
    # Valid non-ASCII digits stay verbatim in the verbose "\u2192" line.
    monkeypatch.setenv("TOKENPAK_PORT", "\uff18\uff10\uff18\uff10")
    canonical = homes[1]
    canonical.mkdir(parents=True, exist_ok=True)
    (canonical / "config.yaml").write_text("port: 9000\n", encoding="utf-8")

    code, text, _ = _doctor_strict_utf8("verbose")

    assert code in (1, 2)
    assert (
        "         \u2192 TOKENPAK_PORT=\uff18\uff10\uff18\uff10 is used, not the saved port 9000"
        in text
    )


@pytest.mark.parametrize("state", ["complete", "legacy-written", "incomplete"])
@pytest.mark.parametrize(
    ("date_fields", "expected"),
    [
        pytest.param({}, "an earlier run", id="missing"),
        pytest.param({"migrated_at_utc": None}, "an earlier run", id="null"),
        pytest.param(
            {"migrated_at_utc": "2026-10-01T00:00:00Z"}, "2026-10-01T00:00:00Z", id="valid"
        ),
        pytest.param(
            {"migrated_at_utc": "2024-02-29T12:34:56Z"}, "2024-02-29T12:34:56Z", id="leap-day"
        ),
        *[
            pytest.param({"migrated_at_utc": value}, "an earlier run", id=case)
            for case, value in [
                ("empty-text", ""),
                ("whitespace", " \t"),
                ("numeric-text", "0"),
                ("other-text", "legacy display date"),
                ("lone-surrogate", "\ud800"),
                ("zero", 0),
                ("negative", -1),
                ("fractional", 0.5),
                ("false", False),
                ("true", True),
                ("empty-list", []),
                ("nonempty-list", ["2026-10-01T00:00:00Z"]),
                ("empty-object", {}),
                ("object", {"date": "2026-10-01T00:00:00Z"}),
                ("nan", float("nan")),
                ("infinity", float("inf")),
                ("negative-infinity", float("-inf")),
                ("large-integer", 10**400),
                ("invalid-day", "2026-02-29T12:34:56Z"),
                ("invalid-time", "2026-10-01T24:00:00Z"),
                ("date-only", "2026-10-01"),
                ("offset", "2026-10-01T00:00:00+00:00"),
                ("fractional-seconds", "2026-10-01T00:00:00.123Z"),
                ("unpadded", "2026-1-01T00:00:00Z"),
                ("space-separator", "2026-10-01 00:00:00Z"),
                ("lowercase", "2026-10-01t00:00:00z"),
                ("lowercase-t", "2026-10-01t00:00:00Z"),
                ("lowercase-z", "2026-10-01T00:00:00z"),
                ("non-ascii-year", "202\u0666-10-01T00:00:00Z"),
                ("non-ascii-day", "2026-10-1\u0661T00:00:00Z"),
                ("non-ascii-hour", "2026-10-01T0\u0660:00:00Z"),
                ("non-ascii-minute", "2026-10-01T00:0\u0660:00Z"),
                ("non-ascii-second", "2026-10-01T00:00:0\u0660Z"),
                ("trailing-newline", "2026-10-01T00:00:00Z\n"),
            ]
        ],
    ],
)
def test_doctor_displays_migration_receipt_date(homes, capsys, state, date_fields, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {}, "epoch": 4102444800, **date_fields}
    if state == "legacy-written":
        body["epoch"] = 0
    elif state == "incomplete":
        body["summary"] = {"CONFLICT": 1}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    if state == "complete":
        assert row["status"] == "pass"
        assert row["message"] == f"~/.tpk/ boundary    migrated on {expected}"
    elif state == "legacy-written":
        assert row["status"] == "warn"
        assert "legacy home written after migration" in row["message"]
        assert f"after the migration on {expected} (for example" in row["detail"]
    else:
        assert row["status"] == "warn"
        assert "migration incomplete: 1 unresolved" in row["message"]
        assert row["detail"].startswith(f"The migration on {expected} left items unresolved")


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="legacy-summary"),
        *[
            pytest.param({"unresolved": value}, id=f"container-{case}")
            for case, value in [
                ("null", None),
                ("empty-list", []),
                ("text", "config.yaml"),
                ("object", {"path": "config.yaml"}),
                ("number", 1),
                ("bool", True),
            ]
        ],
        *[
            pytest.param({"unresolved": [value]}, id=f"entry-{case}")
            for case, value in [
                ("null", None),
                ("empty-object", {}),
                ("text", "config.yaml"),
                ("list", [{"path": "config.yaml"}]),
                ("number", 1),
                ("bool", True),
            ]
        ],
        *[
            pytest.param({"unresolved": [{"path": value}]}, id=f"path-{case}")
            for case, value in [
                ("null", None),
                ("empty", ""),
                ("zero", 0),
                ("negative", -1),
                ("fractional", 0.5),
                ("large-integer", 10**400),
                ("nan", float("nan")),
                ("infinity", float("inf")),
                ("negative-infinity", float("-inf")),
                ("false", False),
                ("true", True),
                ("empty-list", []),
                ("list", ["config.yaml"]),
                ("empty-object", {}),
                ("object", {"name": "config.yaml"}),
                ("nul", "config\0.yaml"),
                ("surrogate", "config\ud800.yaml"),
            ]
        ],
    ],
)
def test_doctor_omits_invalid_unresolved_path_examples(homes, capsys, fields):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {"CONFLICT": 1}, **fields}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "migration incomplete: 1 unresolved" in row["message"]
    assert "left items unresolved, so" in row["detail"]


def test_doctor_displays_first_three_valid_unresolved_paths(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {
        "status": "incomplete",
        "unresolved": [
            {"path": "data/caf\u00e9.db"},
            {"path": False},
            {"path": "0"},
            {},
            {"path": " state.json "},
            {"path": "fourth.db"},
        ],
    }
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "migration incomplete: 6 unresolved" in row["message"]
    assert (
        "left items unresolved (for example data/caf\u00e9.db, 0,  state.json ), so"
        in row["detail"]
    )


def _capture_output(call):
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", errors="strict", write_through=True)
    try:
        with redirect_stdout(out):
            code = call()
        return code, raw.getvalue().decode("utf-8")
    finally:
        out.detach()


DISPLAY_VALUES = [
    pytest.param("caf\u00e9", "caf\u00e9", id="unicode"),
    pytest.param("caf\u00e9-\udcff-\ud800", "caf\u00e9-\\xff-\\ud800", id="surrogates"),
]


@pytest.mark.parametrize(("value", "shown"), DISPLAY_VALUES)
@pytest.mark.parametrize("field", ["check", "code", "trace_id", "reason"])
@pytest.mark.parametrize("passed", [True, False])
def test_stream_json_display_preserves_fields(monkeypatch, value, shown, field, passed):
    from tokenpak.cli.commands.doctor import run_stream_check
    from tokenpak.companion import stream

    result = {
        "check": "stream_guard",
        "flagged": passed,
        "code": "TPK_STREAM_TRUNCATED" if passed else None,
        "trace_id": "trace-1",
        "event_written": passed,
        "reason": None,
        "passed": passed,
    }
    result[field] = value
    expected = {**result, field: shown}
    monkeypatch.setattr(stream, "self_check", lambda: result)

    code, text = _capture_output(lambda: run_stream_check(output_json=True))

    parsed = json.loads(text)
    json.dumps(parsed, ensure_ascii=False).encode("utf-8", "strict")
    assert parsed == expected
    assert result[field] == value  # formatting must not mutate diagnostic data
    assert code == (0 if passed else 2)


@pytest.mark.parametrize("mode", MODES)
def test_doctor_port_display_uses_shared_escape(homes, monkeypatch, mode):
    from tokenpak.cli.commands import doctor

    # Current main falls back to port 8766 for an invalid integer while still
    # displaying the original setting. A POSIX environment can hold byte 0xff.
    if os.name != "posix":
        pytest.skip("requires POSIX surrogateescape environment values")
    monkeypatch.setenv("TOKENPAK_PORT", "caf\u00e9-\udcff")
    assert doctor._proxy_port() == 8766
    code, text, parsed = _doctor_strict_utf8(mode)
    _expect_in_mode(
        mode,
        parsed,
        text,
        "env_conflicts",
        detail="TOKENPAK_PORT=caf\u00e9-\\xff is not a port from 1 to 65535",
    )
    assert code in (1, 2)


@pytest.mark.parametrize(("value", "shown"), DISPLAY_VALUES)
@pytest.mark.parametrize("passed", [True, False])
def test_stream_text_display_preserves_result(monkeypatch, value, shown, passed):
    from tokenpak.cli.commands.doctor import run_stream_check
    from tokenpak.companion import stream

    monkeypatch.setattr(
        stream, "self_check", lambda: {"passed": passed, "code": value, "flagged": passed}
    )
    code, text = _capture_output(run_stream_check)
    assert shown in text
    assert ("0 errors, 0 warnings." if passed else "1 error, 0 warnings.") in text
    assert code == (0 if passed else 2)


def test_stream_json_display_preserves_nested_values(monkeypatch):
    from tokenpak.cli.commands.doctor import run_stream_check
    from tokenpak.companion import stream

    result = {
        "passed": False,
        "reason": {"\ud800": ["caf\u00e9-\udcff", None, False, 0, -1, 0.5, [], {}]},
    }
    monkeypatch.setattr(stream, "self_check", lambda: result)
    code, text = _capture_output(lambda: run_stream_check(output_json=True))
    parsed = json.loads(text)
    json.dumps(parsed, ensure_ascii=False).encode("utf-8", "strict")
    assert parsed == {
        "passed": False,
        "reason": {"\\ud800": ["caf\u00e9-\\xff", None, False, 0, -1, 0.5, [], {}]},
    }
    assert code == 2


@pytest.mark.parametrize(("value", "shown"), DISPLAY_VALUES)
@pytest.mark.parametrize("field", ["name", "host", "output"])
@pytest.mark.parametrize("deploy", [False, True])
def test_fleet_display_preserves_result(monkeypatch, value, shown, field, deploy):
    from tokenpak.cli.commands import doctor

    agent = {"name": "agent", "host": "host", "user": "user"}
    result = {
        "name": "agent",
        "host": "host",
        "success": False,
        "output": "failure",
        "errors": 2,
        "warnings": 1,
    }
    result[field] = value
    calls = []

    def remote(actual, fix=False):
        calls.append((actual, fix))
        return result

    monkeypatch.setattr(doctor, "load_fleet_config", lambda: {"agents": [agent]})
    monkeypatch.setattr(doctor, "_run_remote_doctor", remote)
    monkeypatch.setattr(doctor, "_deploy_doctor", lambda actual: result)
    code, text = _capture_output(lambda: doctor.run_fleet_doctor(fix=True, deploy=deploy))

    assert shown in text
    assert "2 errors, 1w" in text
    assert "Fleet: 2 total error(s), 1 total warning(s) across 1 agents" in text
    assert ("Deploy failed" in text) == deploy
    assert calls == [(agent, True)]
    assert result[field] == value
    assert code == 2


@pytest.mark.parametrize(("value", "shown"), DISPLAY_VALUES)
def test_lifecycle_display_preserves_update_version(homes, monkeypatch, value, shown):
    from tokenpak.cli.commands import doctor

    monkeypatch.setattr(doctor, "_update_state", lambda: ("available", value))
    monkeypatch.setattr(doctor, "_route_state", lambda: ("unknown", None))
    monkeypatch.setattr(doctor, "_proxy_state", lambda: "stopped")
    monkeypatch.setattr(doctor, "_proxy_owned", lambda: None)
    code, text = _capture_output(lambda: doctor.run_doctor(lifecycle=True))
    assert f"{shown} available" in text
    assert code == 0


@pytest.mark.parametrize("mode", ["verbose", "json"])
@pytest.mark.parametrize("status", ["pass", "fail"])
def test_claude_display_preserves_fields(homes, monkeypatch, mode, status):
    from tokenpak.cli.commands import doctor_claude_code

    value = "caf\u00e9-\udcff-\ud800"
    shown = "caf\u00e9-\\xff-\\ud800"
    result = {
        "check": value,
        "message": value,
        "detail": value,
        "remediation": value,
        "status": status,
    }
    monkeypatch.setattr(
        doctor_claude_code,
        "run_claude_code_checks",
        lambda **kwargs: (int(status == "fail"), [result]),
    )
    code, text, parsed = _doctor_strict_utf8(mode, claude_code=True)
    if parsed is not None:
        row = _check_row(parsed, shown)
        assert row == {"check": shown, "status": status, "message": shown, "detail": shown}
        assert parsed["exit_code"] == code
    else:
        assert text.count(shown) >= (2 if status == "pass" else 3)
    if status == "fail":
        assert code == 2
    assert result["message"] == value


@pytest.mark.parametrize("caller", ["click", "argparse", "operation"])
def test_doctor_production_callers_display_paths(surrogate_home, monkeypatch, caller):
    from tokenpak import _cli_core
    from tokenpak.cli.commands import doctor
    from tokenpak.cli.commands.exec import _op_health_check

    monkeypatch.setattr(doctor, "_proxy_get", lambda *args, **kwargs: None)
    monkeypatch.setattr(doctor, "_proxy_state", lambda: "stopped")
    monkeypatch.setattr(doctor, "_route_state", lambda: ("unknown", None))
    monkeypatch.setattr(doctor, "_proxy_owned", lambda: None)
    monkeypatch.setattr(doctor, "_update_state", lambda: ("unknown", None))

    def call():
        try:
            if caller == "click":
                return doctor.doctor_cmd.callback(
                    fix=False,
                    fleet=False,
                    deploy=False,
                    verbose=False,
                    output_json=False,
                    claude_code=False,
                    stream=False,
                    lifecycle=False,
                )
            if caller == "argparse":
                _cli_core.cmd_doctor(SimpleNamespace())
                return 0
            return _op_health_check({}, dry_run=False)
        except SystemExit as exc:
            return exc.code

    code, text = _capture_output(call)
    assert "caf\u00e9-\\xff/.tpk/monitor.db" in text
    assert code == (0 if caller == "argparse" else 1)


@pytest.mark.parametrize(("errors", "warnings", "expected"), [(0, 0, 0), (0, 1, 1), (1, 0, 2)])
@pytest.mark.parametrize("caller", ["click", "argparse"])
def test_fleet_production_callers_preserve_exit_codes(
    monkeypatch, errors, warnings, expected, caller
):
    from tokenpak import _cli_core
    from tokenpak.cli.commands import doctor

    agent = {"name": "caf\u00e9-\udcff-\ud800", "host": "host", "user": "user"}
    result = {
        **agent,
        "success": not errors,
        "output": "detail",
        "errors": errors,
        "warnings": warnings,
    }
    monkeypatch.setattr(doctor, "load_fleet_config", lambda: {"agents": [agent]})
    monkeypatch.setattr(doctor, "_run_remote_doctor", lambda *args: result)
    monkeypatch.setattr(doctor, "_deploy_doctor", lambda *args: result)

    def call():
        with pytest.raises(SystemExit) as exc:
            if caller == "click":
                doctor.doctor_cmd.callback(
                    fix=False,
                    fleet=True,
                    deploy=True,
                    verbose=False,
                    output_json=False,
                    claude_code=False,
                    stream=False,
                    lifecycle=False,
                )
            else:
                _cli_core.cmd_doctor(SimpleNamespace(fleet=True, deploy=True))
        return exc.value.code

    code, text = _capture_output(call)
    assert "caf\u00e9-\\xff-\\ud800" in text
    assert code == expected


@pytest.mark.parametrize("output_json", [False, True])
@pytest.mark.parametrize("passed", [False, True])
def test_stream_production_caller_preserves_exit_code(monkeypatch, output_json, passed):
    from tokenpak.cli.commands import doctor
    from tokenpak.companion import stream

    monkeypatch.setattr(
        stream, "self_check", lambda: {"passed": passed, "code": "caf\u00e9-\ud800"}
    )

    def call():
        with pytest.raises(SystemExit) as exc:
            doctor.doctor_cmd.callback(
                fix=False,
                fleet=False,
                deploy=False,
                verbose=False,
                output_json=output_json,
                claude_code=False,
                stream=True,
                lifecycle=False,
            )
        return exc.value.code

    code, text = _capture_output(call)
    if output_json:
        result = json.loads(text)
        json.dumps(result, ensure_ascii=False).encode("utf-8", "strict")
        assert result == {"passed": passed, "code": "caf\u00e9-\\ud800"}
    else:
        assert "caf\u00e9-\\ud800" in text
    assert code == (0 if passed else 2)
