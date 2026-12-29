# SPDX-License-Identifier: Apache-2.0
"""``pak create`` and ``pak export`` refuse a password or a token that looks random.

Each value comes from a seed at run time. A failure names the number of a case, no value.
"""

from __future__ import annotations

import json
import random
import string
import time

import pytest

from tokenpak._cli_core import build_parser

ALNUM = string.ascii_letters + string.digits


def _value(size: int = 32, seed: int = 7, alphabet: str = ALNUM) -> str:
    rng = random.Random(seed)
    return "".join(rng.choice(alphabet) for _ in range(size))


FORMS = [
    ("Authorization: Bearer {}", "http-auth-header"),
    ("DB_PASSWORD={}", "password"),
    ('client_secret = "{}"', "generic-secret"),
    ('"access_token": "{}"', "access-token"),
    ("password: {}", "password"),
    ('auth_token = "Bearer {}"', "access-token"),
]
#: Under the limit, words, a mask, a reference, a template, an example, a sequence.
HARMLESS = [
    _value(19),
    "correct-horse-battery-staple-9",
    "UserPasswordResetTokenFactory2",
    "ab12" + "*" * 20 + "yz89",
    "${" + "DB_PASSWORD_2_OF_THE_CLUSTER}",
    "acme-{environment}-" + _value(20),
    "example-" + _value(20),
    "0123456789abcdef" * 2,
    "a1b2c3d4e5f6g7h8i9j0k1l2",
    "com.acme.auth.v2.token.Factory3",
]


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
    folder.mkdir()
    return folder


def _has(text: str, value: str) -> bool:
    """Not in the assertion itself: a failure would print both."""
    return value in text


@pytest.mark.parametrize("number", range(len(FORMS)))
def test_create_and_export_refuse_it(cli, source, tmp_path, number):
    form, rule = FORMS[number]
    value = _value()
    (source / "a.txt").write_text("one\ntwo\n" + form.format(value) + "\n")
    pak, restored = tmp_path / "x.json", tmp_path / "restored"
    code, out, err = cli("pak", "create", source, "-o", pak)
    shown = _has(out + err, value)
    assert (code, out, shown, pak.exists()) == (1, "", False, False)
    assert err.splitlines()[1] == f"   a.txt: {rule} (line 3)"
    assert "Nothing was written" in err and "--allow-secrets" in err

    assert cli("pak", "create", source, "-o", pak, "--allow-secrets")[0] == 0
    code, out, err = cli("pak", "export", pak, "-o", restored)
    shown = _has(out + err, value)
    assert (code, out, shown, restored.exists()) == (1, "", False, False)
    assert f"a.txt: {rule} (line 3)" in err
    assert cli("pak", "export", pak, "-o", restored, "--allow-secrets")[0] == 0
    same = (restored / "a.txt").read_bytes() == (source / "a.txt").read_bytes()
    assert same


@pytest.mark.parametrize("number", range(len(HARMLESS)))
def test_another_value_is_no_reason_to_refuse(cli, source, tmp_path, number):
    text = 'password = "{}"\ntoken: {}\n'.replace("{}", HARMLESS[number])
    (source / "a.txt").write_text(text)
    code, out, _err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert (code, "✅" in out) == (0, True), f"case {number}"


def test_a_short_value_still_gives_a_warning(cli, source, tmp_path):
    (source / "a.txt").write_text(f"password={_value(19)}\n")
    code, _out, err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert code == 0 and "a.txt: password (line 1)" in err


@pytest.mark.parametrize("option", ["title", "objective", "summary"])
def test_a_field_of_the_pak_has_no_line(cli, source, tmp_path, option):
    argv = (f"--{option}", f"password={_value()}")
    code, _out, err = cli("pak", "create", source, "-o", tmp_path / "x.json", *argv)
    assert code == 1 and err.splitlines()[1] == f"   {option}: password"


def test_very_many_values_give_a_short_message(cli, source, tmp_path):
    lines = [f"password={_value(seed=number)}" for number in range(300)]
    (source / "a.txt").write_text("\n".join(lines))
    code, _out, err = cli("pak", "create", source, "-o", tmp_path / "x.json")
    assert code == 1
    assert err.splitlines()[1:-1] == ["   a.txt: password (line 1, 2, 3, 4, 5 and more)"]


@pytest.mark.timeout(120)
def test_very_many_values_on_one_line_are_no_long_wait(cli, tmp_path):
    """To count the lines from the start for each value takes minutes here."""
    value = _value()
    text = f'{{"password": "{value}"}},' * 35_000  # About 2 MB.
    pak = tmp_path / "x.json"
    pak.write_text(json.dumps({"pak_id": "pak:x", "anchors": [{"path": "a", "content": text}]}))
    start = time.perf_counter()
    code, _out, err = cli("pak", "export", pak, "-o", tmp_path / "out")
    assert code == 1 and "a: password (line 1)" in err
    assert time.perf_counter() - start < 60


@pytest.mark.parametrize("number", range(len(FORMS)))
def test_the_scan_of_a_request_does_not_change(number):
    """There, such a value only gives a warning by default."""
    from tokenpak.security.dlp import DLPScanner
    from tokenpak.security.retention_policy import check_transfer_allowed

    text = json.dumps({"messages": [{"content": FORMS[number][0].format(_value())}]})
    scanner = DLPScanner("block-keys")
    found = scanner.scan_request_text(text)
    refused = len(scanner._refusals(text, found)[0])
    decision = check_transfer_allowed(
        text, destination="api", privacy_class="exportable_redacted", env={}
    )
    assert (len(found) > 0, refused, decision.allowed) == (True, 0, True), f"case {number}"
