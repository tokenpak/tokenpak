# SPDX-License-Identifier: Apache-2.0
"""``pak create`` and ``pak export`` write no key unless the user allows it."""

from __future__ import annotations

import base64
import json

import pytest

from tokenpak._cli_core import build_parser

AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
PASSWORD = "Tr0ub4dor" + "9xQz"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)


@pytest.fixture
def cli(capsys):
    def run(*argv):
        args = build_parser().parse_args([str(word) for word in argv])
        code = args.func(args)
        done = capsys.readouterr()
        return code, done.out, done.err

    return run


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "source"
    (folder / "sub").mkdir(parents=True)
    (folder / "clean.md").write_text("Call 555-123-4567 or mail a@example.com\n", encoding="utf-8")
    return folder


def refused(result, *lines, command="create"):
    code, out, err = result
    assert code == 1 and out == "" and AWS not in err and PASSWORD not in err
    assert f"tokenpak pak {command} — keys found. Nothing was written." in err
    assert [line.strip() for line in err.splitlines()[1:-1]] == list(lines)
    assert "--allow-secrets" in err


@pytest.mark.parametrize("mode", [None, "warn", "redact", "off"])
def test_create_names_the_file_and_the_rule(cli, source, tmp_path, monkeypatch, mode):
    """The setting for provider traffic does not open this way."""
    if mode == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    elif mode:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    (source / "sub" / "a.env").write_text(f"K={AWS}\nL={AWS}\npassword={PASSWORD}\n")
    out = tmp_path / "new" / "x.pak.json"
    refused(
        cli("pak", "create", source, "-o", out),
        "sub/a.env: aws-access-key",
    )
    assert not out.parent.exists()


@pytest.mark.parametrize(
    "data",
    [
        f"k {AWS}".encode("utf-16"),
        f"k {AWS}".encode("utf-16-le"),
        b"\xff\x00" + AWS.encode(),
        json.dumps({"k": AWS}).replace("A", "\\u0041").encode(),
    ],
    ids=["utf-16", "utf-16-without-mark", "binary", "json-escape"],
)
def test_create_reads_other_encodings(cli, source, tmp_path, data):
    (source / "x.bin").write_bytes(data)
    refused(cli("pak", "create", source, "-o", tmp_path / "x.json"), "x.bin: aws-access-key")
    assert not (tmp_path / "x.json").exists()


@pytest.mark.parametrize(
    "option, place",
    [
        ("--title", "title"),
        ("--objective", "objective"),
        ("--summary", "summary"),
        ("--ttl", "ttl_hint"),
        ("--continuation-notes", "continuation_notes"),
    ],
)
def test_create_reads_the_options_too(cli, source, tmp_path, option, place):
    result = cli("pak", "create", source, "-o", tmp_path / "x.json", option, f"use {AWS}")
    refused(result, f"{place}: aws-access-key")


def test_a_secret_in_a_file_name_is_not_shown(cli, source, tmp_path):
    (source / f"{AWS}.txt").write_text("clean")
    result = cli("pak", "create", source, "-o", tmp_path / "x.json", "--no-include-content")
    refused(result, "[REDACTED:aws-access-key].txt: aws-access-key")


def test_create_keeps_an_older_file(cli, source, tmp_path):
    out = tmp_path / "x.json"
    out.write_text("older")
    (source / "a").write_text(AWS)
    refused(cli("pak", "create", source, "-o", out), "a: aws-access-key")
    assert out.read_text() == "older"


def test_what_is_not_embedded_does_not_count(cli, source, tmp_path):
    (source / "a").write_text(AWS)
    out = tmp_path / "x.json"
    assert cli("pak", "create", source, "-o", out, "--no-include-content")[0] == 0
    assert AWS not in out.read_text()


def test_allowed_secrets_make_the_round_trip(cli, source, tmp_path):
    (source / "a").write_text(AWS)
    (source / "b").write_bytes(f"k {AWS}".encode("utf-16"))
    pak, restored = tmp_path / "x.json", tmp_path / "restored"
    assert cli("pak", "create", source, "-o", pak, "--allow-secrets")[0] == 0
    refused(
        cli("pak", "export", pak, "-o", restored),
        "a: aws-access-key",
        "b: aws-access-key",
        command="export",
    )
    assert not restored.exists()
    assert cli("pak", "export", pak, "-o", restored, "--allow-secrets")[0] == 0
    for name in ("a", "b", "clean.md"):
        assert (restored / name).read_bytes() == (source / name).read_bytes()


def test_what_only_looks_like_a_secret_gives_a_warning(cli, source, tmp_path):
    (source / "a.env").write_text(f"password={PASSWORD}\nssn 123-45-" + "6789\n")
    pak, restored = tmp_path / "x.json", tmp_path / "restored"
    for command in (("create", source, "-o", pak), ("export", pak, "-o", restored)):
        code, out, err = cli("pak", *command)
        assert code == 0 and "✅" in out and PASSWORD not in err
        assert f"pak {command[0]} — these look like secrets:" in err
        assert [line.strip() for line in err.splitlines()[1:-1]] == [
            "a.env: password",
            "a.env: ssn",
        ]
    assert (restored / "a.env").read_bytes() == (source / "a.env").read_bytes()
    assert cli("pak", "create", source, "-o", pak, "--allow-secrets")[2] == ""


def test_the_name_of_a_field_can_make_a_secret(cli, tmp_path):
    pak = tmp_path / "x.json"
    pak.write_text(json.dumps({"pak_id": "pak:x", "password": PASSWORD}))
    code, _, err = cli("pak", "export", pak, "-o", tmp_path / "out")
    assert code == 0 and "password: password" in err and PASSWORD not in err


def test_the_rules_that_refuse_are_known():
    from tokenpak.security.dlp import high_confidence_rule_ids
    from tokenpak.security.retention_policy import _FIXED_KEY_RULES

    assert set(high_confidence_rule_ids()) - _FIXED_KEY_RULES == {
        "access-token",
        "generic-api-key",
        "generic-secret",
        "http-auth-header",
        "jwt-token",
        "password",
        "ssn",
        "url-password",
    }
    assert set(high_confidence_rule_ids()) > _FIXED_KEY_RULES


def test_a_clean_pak_needs_no_option(cli, source, tmp_path):
    """A telephone number and a mail address are no secrets."""
    pak, restored = tmp_path / "x.json", tmp_path / "restored"
    assert cli("pak", "create", source, "-o", pak)[0] == 0
    assert cli("pak", "export", pak, "-o", restored)[0] == 0
    assert (restored / "clean.md").read_bytes() == (source / "clean.md").read_bytes()


@pytest.mark.parametrize(
    "extra, line",
    [
        ({"note": {"deep": [f"x {AWS}"]}}, "note: aws-access-key"),
        ({"aws_secret_access_key": "aB3d" * 10}, "aws_secret_access_key: aws-secret-key"),
        ({"anchors": [{"path": "../a", "content": AWS}]}, "../a: aws-access-key"),
        (
            {"anchors": [{"path": "a", "encoding": "base64", "content": f"{AWS}*"}]},
            "a: aws-access-key",
        ),
        (
            {
                "anchors": [
                    {
                        "path": "a\x1b[2J",
                        "encoding": "base64",
                        "content": base64.b64encode(AWS.encode()).decode(),
                    }
                ]
            },
            "a\\x1b[2J: aws-access-key",
        ),
        ({f"x {AWS}": 1}, "a field name: aws-access-key"),
    ],
    ids=[
        "other-field",
        "field-name",
        "unsafe-path",
        "bad-base64",
        "control-character",
        "secret-as-field-name",
    ],
)
def test_export_reads_all_of_a_foreign_pak(cli, tmp_path, extra, line):
    pak, out = tmp_path / "x.json", tmp_path / "out"
    pak.write_text(json.dumps({"pak_id": "pak:x", **extra}))
    refused(cli("pak", "export", pak, "-o", out), line, command="export")
    assert not out.exists()


def test_export_of_an_installed_and_of_a_vault_pak(cli, tmp_path, monkeypatch):
    from tokenpak.cli.commands import pak as command

    store = tmp_path / "home" / "paks"
    store.mkdir(parents=True)
    payload = {"pak_id": "pak:x", "anchors": [{"path": "a", "content": AWS}]}
    (store / "pak_x.pak.json").write_text(json.dumps(payload))
    out = tmp_path / "out"
    refused(cli("pak", "export", "pak:x", "-o", out), "a: aws-access-key", command="export")

    class Vault:
        def to_dict(self):
            return {"pak_id": "vault:x", "summary": AWS}

    monkeypatch.setattr(command, "_resolve_vault_pak", lambda ref: Vault())
    refused(cli("pak", "export", "vault:x", "-o", out), "summary: aws-access-key", command="export")
    assert not out.exists()
    assert cli("pak", "export", "vault:x", "-o", out, "--allow-secrets")[0] == 0
    assert AWS in (out / "pak.json").read_text()


@pytest.mark.parametrize("where", ["environment", "settings"])
@pytest.mark.parametrize(
    "command",
    [
        ("pak", "create", "{source}", "-o", "{out}"),
        ("pak", "create", "{source}", "-o", "{out}", "--allow-secrets"),
        ("pak", "export", "{pak}", "-o", "{out}"),
        ("reroute", "pack", "--request-json", "{request}", "--out", "{out}"),
        ("reroute", "check", "--request-json", "{request}", "--pack"),
        ("reroute", "transfer", "--hold-id", "tpg_x", "--destination", "new"),
        ("reroute", "transfer", "--hold-id", "tpg_x", "--retrieve", "--out", "{out}"),
        ("reroute", "transfer", "--hold-id", "tpg_x", "--confirm", "--json"),
    ],
    ids=lambda words: "-".join(word.strip("-{}") for word in words[:8] if "tpg" not in word),
)
def test_an_unknown_scanner_mode_comes_first(cli, source, tmp_path, monkeypatch, command, where):
    pak, request, out = tmp_path / "x.json", tmp_path / "r.json", tmp_path / "out"
    pak.write_text(json.dumps({"pak_id": "pak:x"}))
    request.write_text(json.dumps({"messages": [{"role": "user", "content": "Fix main.py"}]}))
    if where == "environment":
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "blok")
    else:
        (tmp_path / "home").mkdir()
        (tmp_path / "home" / "config.yaml").write_text("security:\n  dlp_mode: blok\n")
    code, shown, err = cli(
        *(word.format(source=source, pak=pak, request=request, out=out) for word in command)
    )
    assert code == 1 and "Unknown DLP mode 'blok'" in err and not out.exists()
    assert shown == "" or json.loads(shown) == {"status": "rejected", "reason": "invalid_dlp_mode"}


@pytest.mark.parametrize("end", ["--cancel", "--decline"])
def test_a_wrong_mode_does_not_keep_a_hold_open(cli, monkeypatch, end):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "blok")
    code, _, err = cli("reroute", "transfer", "--hold-id", "tpg_x", end)
    assert code == 1 and "hold_not_found" in err  # It got past the mode.
