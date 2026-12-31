# SPDX-License-Identifier: Apache-2.0
"""``pak create`` and ``pak export`` write no key unless the user allows it."""

from __future__ import annotations

import base64
import json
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
