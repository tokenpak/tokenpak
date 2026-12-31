# SPDX-License-Identifier: Apache-2.0
"""``pak create`` and ``pak export`` write no key unless the user allows it."""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


@pytest.mark.parametrize("name", ["model_{}", "{}_prod", "a-{}_b"])
def test_a_secret_that_is_joined_to_a_file_name_is_not_shown(cli, source, tmp_path, name):
    (source / f"{name.format(AWS)}.txt").write_text(AWS)
    result = cli("pak", "create", source, "-o", tmp_path / "x.json")
    refused(result, f"{name.format('[REDACTED:aws-access-key]')}.txt: aws-access-key")


def test_an_ordinary_file_name_is_shown_as_it_is(cli, source, tmp_path):
    (source / "my_hf_model-sk-learn_v2.txt").write_text(AWS)
    result = cli("pak", "create", source, "-o", tmp_path / "x.json")
    refused(result, "my_hf_model-sk-learn_v2.txt: aws-access-key")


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


#: The zero byte ends a record, stands in the key, or both.
@pytest.mark.parametrize("data", ["A={}\0AWS_REGION=x\0", "x\0{}\0y", "A={}\0B={}\0"])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-16"])
def test_a_zero_byte_hides_no_key(cli, source, tmp_path, data, encoding):
    (source / "environ").write_bytes(data.replace("{}", AWS).encode(encoding))
    refused(cli("pak", "create", source, "-o", tmp_path / "x"), "environ: aws-access-key")


@pytest.mark.parametrize("ending", ["", "\0AWS_REGION"])
def test_a_place_with_a_zero_byte_does_not_show_the_key(cli, tmp_path, ending):
    pak = tmp_path / "x.json"
    pak.write_text(json.dumps({"anchors": [{"path": f"{AWS[:4]}\0{AWS[4:]}{ending}"}], AWS: "x"}))
    code, _out, err = cli("pak", "export", pak, "-o", tmp_path / "out")
    assert code == 1 and AWS[4:] not in err and "aws-access-key" in err


def test_a_utf_16_place_does_not_show_the_key(cli, tmp_path):
    place = f"{AWS}\0AWS_REGION".encode("utf-16-le").decode("latin-1")
    pak = tmp_path / "x.json"
    pak.write_text(json.dumps({"anchors": [{"path": place}]}))
    code, _out, err = cli("pak", "export", pak, "-o", tmp_path / "out")
    assert code == 1 and AWS[4:] not in err and "aws-access-key" in err


@pytest.mark.parametrize("reason", ["the parent is a file", None])
def test_a_failed_folder_does_not_show_the_path(cli, tmp_path, monkeypatch, reason):
    folder = f"password={PASSWORD}"
    pak, out_dir = tmp_path / "x.json", tmp_path / "out"
    anchors = [{"path": f"{folder}/notes.txt", "content": "x"}, {"path": "b", "content": "y"}]
    pak.write_text(json.dumps({"pak_id": "pak:x", "anchors": anchors}))
    out_dir.mkdir()
    (out_dir / folder).write_text("")
    (out_dir / "b").write_text("mine")
    if reason is None:
        real = Path.mkdir

        def mkdir(self, *args, **kwargs):
            if self.name == folder:
                raise OSError(str(self))
            real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", mkdir)
    code, out, err = cli("pak", "export", pak, "-o", out_dir)
    assert code == 1 and "Exported" not in out
    assert (out_dir / "b").read_text() == "mine"  # The export stops there.
    assert "cannot make the folder" in err and "None" not in err and PASSWORD not in out + err
    assert "Already written: " in err and "pak.json.\n" in err


NAMES = [
    "en-SG.validation-messages.json",
    "SG.messages-for-the-new.validation-messages.json",
    "sk-admin-navigation-and-messages.json",
    "sk-live-release-notes-v2-2026.md",
    "sk-ant-colony-optimization-notes.md",
    "xoxo-2026-holiday-card-draft.txt",
    "xoxb-token-rotation-guide.md",
    "ghs_names_of_all_the_settings_in_one_table.md",
    "github_pat_rotation_guide_for_admins.md",
    "glpat-rotation-guide-for-admins.md",
]
#: The same starts with words as they are in real names. From parts, so that no secret scan of
#: an earlier version stops at this file.
NAMES += [
    "-".join((*start, *word, ending))
    for start in (("glpat",), ("sk", "ant"), ("sk", "proj"), ("sk", "admin"), ("xoxo",))
    for word in (("notes", "for", "GitLab"), ("OAuth2", "GraphQL"), ("macOS", "guide", "OpenAI"))
    for ending in ("release-v2.md", "TokenPak.json")
]


@pytest.mark.parametrize("name", NAMES)
def test_an_ordinary_file_name_gives_a_warning_only(cli, source, tmp_path, name):
    (source / name).write_text("")
    code, out, err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert code == 0 and "✅" in out and "these look like secrets" in err


@pytest.mark.parametrize(
    "text",
    [
        "Look for -----BEGIN " + "PRIVATE KEY----- in the file.",
        "-----BEGIN " + "PRIVATE KEY-----\n...\n-----END " + "PRIVATE KEY-----",
        "aws_secret_access_key=path/to/the/folder/with/all/the/keys/abc",
    ],
    ids=["marker", "example-block", "path"],
)
def test_a_text_about_keys_gives_a_warning_only(cli, source, tmp_path, text):
    (source / "guide.md").write_text(text)
    code, _out, err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert code == 0 and "these look like secrets" in err


def test_a_complete_key_still_refuses():
    """Each format that the scanner knows, also in a log line and in JSON text."""
    from tests.security.test_dlp import FORMATS, _pem
    from tokenpak.security.dlp import _FIXED_KEY_RULES
    from tokenpak.security.retention_policy import _high_confidence_scanner

    scan = _high_confidence_scanner().scan_request_text
    keys = [(form.replace("{}", key), rule) for form, key, rule in FORMATS]
    keys += [
        (_pem(kind + "PRIVATE KEY", eol), "private-key-block")
        for kind in ("", "RSA ")
        for eol in ("\n", "\r\n")
    ]
    keys = [(text, rule) for text, rule in keys if rule in _FIXED_KEY_RULES]
    assert {rule for _, rule in keys} == _FIXED_KEY_RULES
    for text, rule in keys:
        for whole in (text, f"key {text}\nnext line", json.dumps({"k": f"{text}\nnext"})):
            assert any(match.rule_id == rule and match._is_key for match in scan(whole)), (
                rule,
                len(text),
            )


@pytest.mark.parametrize("extra", ["", "7Q", f"\nAWS_ACCESS_KEY_ID={AWS}"])
def test_the_examples_of_aws_give_a_warning_only(cli, source, tmp_path, extra):
    """The exact values, and only when no real key is with them."""
    from tokenpak.security.dlp import _AWS_EXAMPLES

    text = "AWS_ACCESS_KEY_ID={}\nAWS_SECRET_ACCESS_KEY={}".format(*_AWS_EXAMPLES)
    (source / "guide.md").write_text(text + extra)
    code, _out, err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert (code, "these look like secrets" in err) == ((1, False) if extra else (0, True))


@pytest.mark.parametrize("path", ["../{}", "folder/{}"], ids=["unsafe", "not-writable"])
def test_export_prints_no_secret_of_the_pak(cli, tmp_path, path):
    secret = f"password={PASSWORD}"
    pak, out_dir = tmp_path / "x.json", tmp_path / "out"
    place = path.replace("{}", secret)
    (out_dir / "folder" / secret).mkdir(parents=True)
    pak.write_text(
        json.dumps({"pak_id": f"pak:{secret}", "anchors": [{"path": place, "content": "a"}]})
    )
    code, out, err = cli("pak", "export", pak, "-o", out_dir)
    assert code == 0 and "skipped: 1" in out and "[REDACTED:password]" in out
    assert PASSWORD not in out + err and ("Skipped" in err or "Could not write" in err)


def test_the_rules_that_refuse_are_known():
    from tokenpak.security.dlp import _FIXED_KEY_RULES, high_confidence_rule_ids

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


#: The value has no start of its own: only the name before it tells what it is.
NAMED = "Ab1/" * 10
#: The scanner alone does not find this key beside an underscore.
JOINED = "".join(("AI", "za", "Sy", "0a1b2C3d" * 4, "e"))


@pytest.mark.parametrize(
    "text, rule",
    [
        (f"Use __{JOINED}__ here", "google-api-key"),
        (f"Use _**{JOINED}**_ here", "google-api-key"),
        (f"aws_secret_access_key:\n  `{NAMED}`", "aws-secret-key"),
        (json.dumps({"env": {"aws_secret_access_key": ["old", NAMED]}}), "aws-secret-key"),
        (json.dumps({"aws_secret_access_key": {"value": NAMED}}), "aws-secret-key"),
        (f"AWS_SECRET_ACCESS_KEY=\nbackup: {NAMED}", "aws-secret-key"),
    ],
    ids=["between marks", "between two marks", "next line", "list in JSON", "object in JSON"]
    + ["backup"],
)
def test_a_pak_is_read_like_a_note(cli, source, tmp_path, text, rule):
    pak, out = tmp_path / "x.json", tmp_path / "out"
    (source / "a.md").write_text(text, encoding="utf-8")
    refused(cli("pak", "create", source, "-o", pak), f"a.md: {rule}")
    pak.write_text(json.dumps({"pak_id": "pak:x", "anchors": [{"path": "a", "content": text}]}))
    refused(cli("pak", "export", pak, "-o", out), f"a: {rule}", command="export")
    pak.write_text(json.dumps({"pak_id": "pak:x", "note": {"deep": [text]}}))
    refused(cli("pak", "export", pak, "-o", out), f"note: {rule}", command="export")
    assert not out.exists()


@pytest.mark.parametrize("inner", [{"a": [NAMED]}, {"old": {"password": [NAMED]}}])
def test_a_name_some_levels_above_the_key_counts(cli, tmp_path, inner):
    pak, out = tmp_path / "x.json", tmp_path / "out"
    pak.write_text(json.dumps({"pak_id": "pak:x", "env": {"aws_secret_access_key": inner}}))
    code, _, err = cli("pak", "export", pak, "-o", out)
    assert (code, "aws-secret-key" in err, NAMED in err) == (1, True, False)
    assert not out.exists()


# -- The end and the class of a Pak --------------------------------------------------------


def days_ago(days: float, **fields) -> dict:
    created = datetime.now(timezone.utc) - timedelta(days=days)
    source = {"created_at": created.isoformat(), **fields.pop("source", {})}
    return {
        "pak_id": "pak:x",
        "source": source,
        "anchors": [{"path": "a", "content": "b"}],
    } | fields


def export(cli, tmp_path, payload, *options, name="x.json"):
    pak, out = tmp_path / name, tmp_path / "out"
    pak.write_text(json.dumps(payload), encoding="utf-8")
    code, shown, err = cli("pak", "export", pak, "-o", out, *options)
    assert (code == 0) == out.exists()  # A refusal leaves no folder.
    assert code == 0 or (shown == "" and len(err.splitlines()) == 1)
    return code, err


def test_a_pak_after_its_end_is_not_exported(cli, tmp_path):
    for end in ("2026-12-08T10:00:00Z", "2026-12-08T12:00:00+02:00", "2026-12-08T10:00:00"):
        for options in ((), ("--allow-secrets",)):
            code, err = export(cli, tmp_path, days_ago(0, export_ends_at=end), *options)
            assert code == 1 and "this Pak ended on 2026-12-08 10:00 UTC." in err
            assert "Nothing was written." in err


def test_a_pak_before_its_end_is_exported(cli, tmp_path):
    end = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    assert export(cli, tmp_path, days_ago(400, export_ends_at=end)) == (0, "")


@pytest.mark.parametrize("end", [None, "", "soon", 5, ["2099-01-01"], "0001-01-01T00:00:00+14:00"])
def test_an_end_that_is_no_time_stops_the_export(cli, tmp_path, end):
    code, err = export(cli, tmp_path, days_ago(0, export_ends_at=end))
    assert code == 1 and "the end of this Pak is not a time" in err and "Traceback" not in err


@pytest.mark.parametrize("ttl", ["7d", "1s", "7 days", "until the release", None, 7])
def test_the_ttl_of_an_older_pak_stays_a_note(cli, tmp_path, ttl):
    """Version 1.41 called it a hint, so nobody expected an end."""
    old = {"pak_id": "pak:x", "ttl": ttl, "created_at": "2026-05-01T10:00:00Z"}
    assert export(cli, tmp_path, old) == (0, "")
    assert export(cli, tmp_path, days_ago(400, ttl_hint=ttl), name="y.json") == (0, "")


def test_an_older_pak_has_no_end_after_migrate_and_import(cli, source, tmp_path):
    from tokenpak.cli.commands.pak import _compute_checksum

    pak, new, out = tmp_path / "old.json", tmp_path / "new.json", tmp_path / "out"
    assert cli("pak", "create", source, "-o", pak)[0] == 0
    payload = json.loads(pak.read_text(encoding="utf-8"))
    payload |= {"ttl_hint": "7d", "source": {"created_at": "2026-05-01T10:00:00Z"}}
    payload["checksum"] = _compute_checksum(payload)
    first = {"pak_id": "pak:first", "pak_type": "context", "ttl": "7d", "schema_version": 1}
    first |= {"created_at": "2026-05-01T10:00:00Z", "anchors": payload["anchors"]}
    for old in (payload, first | {"checksum": _compute_checksum(first)}):
        pak.write_text(json.dumps(old), encoding="utf-8")
        assert cli("pak", "migrate", pak, "-o", new)[0] == 0
        assert "export_ends_at" not in json.loads(new.read_text(encoding="utf-8"))
        assert cli("pak", "import", new, "--force")[0] == 0
        name = json.loads(new.read_text(encoding="utf-8"))["pak_id"]
        for number, ref in enumerate((pak, new, name)):
            code, _, err = cli("pak", "export", ref, "-o", out / name[4:] / str(number))
            assert (code, err) == (0, "")


@pytest.mark.parametrize(
    "ttl", ["7d", "604800s", "168h", "1w", " 7 Days ", "0007d", "604800 seconds", "168 hours"]
)
def test_equal_durations_give_the_same_end(cli, source, tmp_path, ttl):
    pak = tmp_path / "x.json"
    assert cli("pak", "create", source, "-o", pak, "--ttl", ttl)[0] == 0
    payload = json.loads(pak.read_text(encoding="utf-8"))
    start, end = payload["source"]["created_at"], payload["export_ends_at"]
    assert datetime.fromisoformat(end) - datetime.fromisoformat(start) == timedelta(days=7)
    assert payload["ttl_hint"] == ttl
    assert f"export until: {end}" in cli("pak", "inspect", pak)[1]


@pytest.mark.parametrize(
    "ttl",
    ["6m", "30m", "1 month", "1y", "30 minutes", "until the release", "0d", "7", "-7d", "1.5h"]
    + ["", " ", "1d 2h"]
    + ["\u0667d", "9" * 12 + "d", "9" * 5000 + "s", f"use {AWS}"],
    ids=lambda ttl: ttl[:10],
)
def test_a_ttl_without_a_clear_end_makes_no_pak(cli, source, tmp_path, ttl):
    pak = tmp_path / "new" / "x.json"
    code, out, err = cli("pak", "create", source, "-o", pak, f"--ttl={ttl}", "--allow-secrets")
    assert (code, out, len(err.splitlines())) == (1, "", 1) and not pak.parent.exists()
    assert "--ttl takes a number of seconds, hours, days or weeks" in err
    assert len(ttl) < 3 or ttl not in err  # Not in the output: it can be a key.


def test_a_pak_without_a_ttl_has_no_end(cli, source, tmp_path):
    pak = tmp_path / "x.json"
    assert cli("pak", "create", source, "-o", pak)[0] == 0
    payload = json.loads(pak.read_text(encoding="utf-8"))
    assert payload["ttl_hint"] == "" and "export_ends_at" not in payload


def test_the_checksum_covers_the_end(cli, source, tmp_path):
    pak = tmp_path / "x.json"
    assert cli("pak", "create", source, "-o", pak, "--ttl", "7d")[0] == 0
    payload = json.loads(pak.read_text(encoding="utf-8"))
    for changed in ({}, {"export_ends_at": "2099-01-01T00:00:00Z"}):
        kept = {key: value for key, value in payload.items() if key != "export_ends_at"} | changed
        pak.write_text(json.dumps(kept), encoding="utf-8")
        code, _, err = cli("pak", "import", pak)
        assert code == 1 and "checksum mismatch" in err


def test_the_retention_bucket_sets_no_end(cli, tmp_path):
    payload = days_ago(400, retention={"ttl": "session"}, privacy={"class": "local_only"})
    assert export(cli, tmp_path, payload) == (0, "")


@pytest.mark.parametrize("privacy", [{"class": "secret"}, "secret", {"class": None}, {"class": 3}])
def test_an_unknown_privacy_class_is_not_exported(cli, tmp_path, privacy):
    code, err = export(cli, tmp_path, days_ago(0, privacy=privacy), "--allow-secrets")
    assert code == 1 and "unknown privacy class" in err and "Nothing was written." in err


def test_a_class_that_holds_a_secret_is_not_shown(cli, tmp_path):
    code, err = export(cli, tmp_path, days_ago(0, privacy={"class": f"password={PASSWORD}"}))
    assert code == 1 and PASSWORD not in err


def test_a_created_pak_ends_and_can_still_be_read(cli, source, tmp_path, monkeypatch):
    pak, out = tmp_path / "x.json", tmp_path / "out"
    assert cli("pak", "create", source, "-o", pak, "--ttl", "1s")[0] == 0
    payload = json.loads(pak.read_text(encoding="utf-8"))
    assert payload["ttl_hint"] == "1s" and payload["privacy"] == {"class": "local_only"}
    time.sleep(1.1)
    assert cli("pak", "import", pak)[0] == 0 and cli("pak", "inspect", pak)[0] == 0
    for ref in (pak, payload["pak_id"]):
        code, _, err = cli("pak", "export", ref, "-o", out)
        assert code == 1 and "this Pak ended on" in err and not out.exists()
    assert cli("pak", "create", source, "-o", pak, "--ttl", "1d")[0] == 0
    assert cli("pak", "export", pak, "-o", out)[0] == 0


def test_a_vault_pak_follows_the_same_rule(cli, tmp_path, monkeypatch):
    from tokenpak.cli.commands import pak as command

    class Vault:
        def to_dict(self):
            return days_ago(8, export_ends_at="2026-12-08T10:00:00Z")

    monkeypatch.setattr(command, "_resolve_vault_pak", lambda ref: Vault())
    assert "this Pak ended on" in cli("pak", "export", "vault:x", "-o", tmp_path / "out")[2]
    assert not (tmp_path / "out").exists()


def test_no_refusal_repeats_a_key(cli, source, tmp_path, monkeypatch):
    """Each refusal of the two commands that shows an argument, and what a success shows."""
    monkeypatch.chdir(tmp_path)
    Path(f"{AWS}-folder.json").mkdir()
    Path(f"{AWS}-bytes.json").write_bytes(b"\xff\xfe\x00")
    Path(f"{AWS}-text.json").write_text("no JSON", encoding="utf-8")
    Path("file").write_text("x", encoding="utf-8")
    pak = json.dumps({"pak_id": f"pak:{AWS}", "anchors": []})
    Path("wrong.json").write_text(json.dumps({"privacy": {"class": AWS}}), encoding="utf-8")
    Path("ended.json").write_text(json.dumps({"export_ends_at": AWS}), encoding="utf-8")
    Path("clean.json").write_text(json.dumps({"pak_id": "pak:x"}), encoding="utf-8")
    Path("named.json").write_text(pak, encoding="utf-8")
    before = sorted(path.name for path in tmp_path.iterdir())
    create = (
        (AWS, "-o", "x.json"),
        ("source", "-o", f"file/{AWS}/x.json"),
        ("source", "-o", "x.json", "--ttl", AWS),
        ("source", "-o", "x.json", "--title", AWS),
    )
    export = [AWS, f"{AWS}.json", f"{AWS}-folder.json", f"{AWS}-bytes.json", f"{AWS}-text.json"]
    export += [f"pak:{AWS}", f"pak:{AWS}/..", f"vault:{AWS}", f"a/{AWS}"]
    export += ["wrong.json", "ended.json", "named.json"]
    cases = [("create", *words) for words in create] + [("export", ref) for ref in export]
    for number, words in enumerate([*cases, ("export", "clean.json", "-o", f"file/{AWS}")]):
        words += ("-o", "out") if words[0] == "export" and "-o" not in words else ()
        code, out, err = cli("pak", *words)
        assert (number, code, AWS in out + err, "✗ tokenpak pak" in err) == (number, 1, False, True)
    assert sorted(path.name for path in tmp_path.iterdir() if path.name != "home") == before
    for words in (("create", "source", "-o", f"{AWS}/x"), ("export", "clean.json", "-o", AWS)):
        code, out, err = cli("pak", *words)
        assert (code, AWS in out + err, "[REDACTED:aws-access-key]" in out) == (0, False, True)


class CleanVaultPak:
    def to_dict(self):
        return {"pak_id": "vault:x"}


def refused_in_one_line(result, command: str) -> str:
    code, out, err = result
    assert (code, out, AWS in err, len(err.splitlines())) == (1, "", False, 1)
    assert err.startswith(f"✗ tokenpak pak {command} — file error: ")
    assert "[REDACTED:aws-access-key]" in err
    return err


def test_an_export_into_a_folder_where_the_metadata_cannot_be_written(cli, tmp_path, monkeypatch):
    from tokenpak.cli.commands import pak as command

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(command, "_resolve_vault_pak", lambda ref: CleanVaultPak())
    Path("clean.json").write_text(json.dumps({"pak_id": "pak:x"}), encoding="utf-8")
    Path(AWS, "pak.json", "kept").mkdir(parents=True)
    for ref in ("clean.json", "vault:x"):
        err = refused_in_one_line(cli("pak", "export", ref, "-o", AWS), "export")
        assert "Already written" not in err
    assert Path(AWS, "pak.json", "kept").is_dir()


@pytest.mark.parametrize(
    "method, words",
    [
        ("exists", ("create", AWS, "-o", "x.json")),
        ("is_dir", ("create", AWS, "-o", "x.json")),
        ("rglob", ("create", AWS, "-o", "x.json")),
        ("is_symlink", ("create", AWS, "-o", "x.json")),
        ("is_file", ("create", AWS, "-o", "x.json")),
        ("exists", ("export", f"{AWS}.json", "-o", "out")),
        ("exists", ("export", f"pak:{AWS}", "-o", "out")),
        ("write_text", ("export", "clean.json", "-o", AWS)),
        ("write_text", ("export", "vault:x", "-o", AWS)),
    ],
)
def test_each_file_error_is_a_refusal(cli, tmp_path, monkeypatch, method, words):
    from tokenpak.cli.commands import pak as command

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(command, "_resolve_vault_pak", lambda ref: CleanVaultPak())
    Path(AWS).mkdir()
    Path(AWS, "a.txt").write_text("x", encoding="utf-8")
    Path("clean.json").write_text(json.dumps({"pak_id": "pak:x"}), encoding="utf-8")
    real = getattr(Path, method)

    def fails(self, *args, **options):
        if AWS in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, method, fails)
        result = cli("pak", *words)
    assert "Permission denied" in refused_in_one_line(result, words[0])
    assert not Path("x.json").exists() and not Path("out").exists()


def test_what_was_written_before_an_error_is_named(cli, tmp_path, monkeypatch):
    from tokenpak.cli.commands import pak as command

    monkeypatch.chdir(tmp_path)
    anchors = [{"path": f"{name}.txt", "content": "x"} for name in "abcd"]
    Path("x.json").write_text(json.dumps({"pak_id": "pak:x", "anchors": anchors}))
    real, limit = command._within_dir, "b.txt"

    def fails(base, rel):
        if rel == limit:
            raise OSError(5, "Input/output error", f"{AWS}/{rel}")
        return real(base, rel)

    monkeypatch.setattr(command, "_within_dir", fails)
    err = refused_in_one_line(cli("pak", "export", "x.json", "-o", "out"), "export")
    assert err.endswith(f" Already written: {Path('out/pak.json')}, {Path('out/a.txt')}.\n")
    limit = "d.txt"
    err = refused_in_one_line(cli("pak", "export", "x.json", "-o", "out"), "export")
    assert err.endswith(f"{Path('out/b.txt')}, 1 more.\n") and Path("out/c.txt").is_file()


def test_a_reader_that_has_ended_is_no_file_error(cli, tmp_path, monkeypatch):
    from tokenpak.cli.commands import pak as command

    def ended(*_):
        raise BrokenPipeError

    monkeypatch.setattr(command, "_export_file_pak", ended)
    with pytest.raises(BrokenPipeError):
        cli("pak", "export", "x.json", "-o", tmp_path / "out")


#: A file of settings with an empty name of a key and another value of 40 characters.
SETTINGS = 'AWS_SECRET_ACCESS_KEY: ""\nPUBLIC_URL: {}\n'.format(
    base64.b64encode(b"https://example.com/index.html").decode()
)


def test_a_file_of_settings_without_a_key_is_packed(cli, source, tmp_path):
    (source / "settings.yaml").write_text(SETTINGS, encoding="utf-8", newline="")
    pak, out = tmp_path / "x.json", tmp_path / "out"
    for words in (("create", source, "-o", pak), ("export", pak, "-o", out)):
        code, _, err = cli("pak", *words)
        assert (code, err) == (0, "")
    assert (out / "settings.yaml").read_text(encoding="utf-8") == SETTINGS
