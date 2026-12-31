# SPDX-License-Identifier: Apache-2.0
"""A synthetic secret in a name must not leave in a command export.

The handoff commands have their own markers in ``tests/proxy/test_handoff_check.py`` and
``tests/proxy/test_transfer_cli.py``.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from tokenpak import _cli_core, models
from tokenpak.cli.commands import cost as cost_command
from tokenpak.cli.commands.telemetry import _FIELDS, cmd_telemetry_export
from tokenpak.proxy import _retention_policy
from tokenpak.security import dlp as dlp_rules
from tokenpak.security import retention_policy
from tokenpak.security.dlp import DLPScanner
from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage
from tokenpak.telemetry.storage import TelemetryDB

AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
# Names that people use. The telephone number is not a high-confidence finding.
CLEAN = [
    "claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-4-1-20250805-v1:0",
    "ft:gpt-4o-mini-2024-07-18:team::9XyZabCD",
    'агент "7", 用户\nnext',
    "call 555-123-4567",
    "7f3c1a52-0b9e-4a41-9a51-3f6f0c1d2e3f",
    "=1+2",
    "",
]

#: The value is hidden or empty already. What stands after it is none.
MASKED = [
    "password: ****\nadmin1234 logged in",
    "password=**** user=admin1234",
    "password: ---\nadmin1234 is new",
    "DB_PASSWORD=***\nDB_HOST=db1.example.com",
    "secret: `****` admin1234x",
    "* password: \n* admin1234",
    "**password**:\n- admin1234",
    'password: REQUIRED\n"has_password":[1,2e4,null]',
]


@pytest.mark.parametrize("text", MASKED)
def test_a_text_after_a_masked_value_stays(text):
    value = {"text": text, "list": [text]}
    assert retention_policy._redact_export_value(value) == value


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda *args: None)
    return tmp_path


@pytest.fixture(params=["redact", "warn", "block", "off"])
def dlp(request, monkeypatch):
    """The setting for provider traffic does not change an export."""
    if request.param == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", request.param)


def telemetry(tmp_path, capsys, names, fmt, trace="trace", provider=None):
    path = tmp_path / "telemetry.db"
    path.unlink(missing_ok=True)
    db = TelemetryDB(str(path))
    for number, name in enumerate(names):
        key = f"{trace}-{number}"
        event = TelemetryEvent(
            trace_id=key,
            request_id=key,
            ts=1_700_000_000.0 + number,
            provider=name,
            model=name,
            agent_id=name,
            status=name,
        )
        usage = Usage(trace_id=key, input_billed=5551234567, output_billed=1)
        db.insert_trace(event, usage, Cost(trace_id=key, cost_total=0.0015), [])
    db.close()
    cmd_telemetry_export(
        argparse.Namespace(format=fmt, since=None, until=None, provider=provider, _db_path=path)
    )
    return capsys.readouterr().out


def requests_db(tmp_path, names):
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
            "estimated_cost REAL, status_code INTEGER, cost_basis TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, agent_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO requests(timestamp, model, estimated_cost, status_code, cost_basis, "
            "input_tokens, output_tokens, agent_id) VALUES(?, ?, 0.25, 200, '', 5551234567, 2, ?)",
            [(date.today().isoformat(), name, name) for name in names],
        )


def cost(capsys, *options):
    parser = argparse.ArgumentParser()
    _cli_core._build_cost_parser(parser.add_subparsers())
    args = parser.parse_args(["cost", "--export-csv", *options])
    args.func(args)
    return capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_telemetry_export_hides_a_secret(tmp_path, capsys, dlp, fmt):
    out = telemetry(tmp_path, capsys, [AWS, f"bot {GITHUB} x"], fmt)
    assert AWS not in out and GITHUB not in out
    if fmt == "json":
        rows = json.loads(out)["data"]
    else:
        rows = list(csv.DictReader(io.StringIO(out.split("# summary")[0])))
    for row, name in zip(
        rows, ["[REDACTED:aws-access-key]", "bot [REDACTED:github-token] x"], strict=True
    ):
        assert {row[key] for key in ("provider", "model", "agent_id", "status")} == {name}
        assert int(row["input_tokens"]) == 5551234567 and float(row["cost_usd"]) == 0.0015
    assert [row["trace_id"] for row in rows] == ["trace-0", "trace-1"]


@pytest.mark.parametrize("rule", ["slack-token", "url-password", "password", "ssn"])
def test_each_high_confidence_severity_counts(rule):
    text = {
        "slack-token": "xoxb-" + "123456789012-123456789012-AbCdEfGhIjKlMnOpQrStUvWx",
        "url-password": "https://bot:" + "s3cr3tPassw0rdX@example.com",
        "password": "password=" + "Tr0ub4dor9xQz",
        "ssn": "123-45-" + "6789",
    }[rule]
    assert f"[REDACTED:{rule}]" in retention_policy._redact_export_text(f"bot {text}")


def fixed_starts():
    """A made-up key for each start that a rule knows, and more of the same format."""
    from tests.security.test_dlp import FORMATS

    words = {
        needle.decode(): rule.rule_id
        for rule in dlp_rules._RULES
        if rule.pattern.pattern.startswith(dlp_rules._START)
        for needle in rule.needles
    }
    keys = [
        (key, rule) for form, key, rule in FORMATS if form == "{}" and key.startswith(tuple(words))
    ]
    keys += [
        (word + "0a1b2c3d" * 8, "service-token")
        for word in words
        if word in ("do" + "o_v1_", "do" + "r_v1_")
    ]
    begin = "-" * 5 + "BEGIN " + "PRIVATE KEY" + "-" * 5
    block = begin + "\n" + "Ab1+" * 40 + "\n" + begin.replace("BEGIN", "END")
    keys.append((base64.b64encode(block.encode()).decode(), "private-key-block"))
    missing = [word for word in words if not any(key.startswith(word) for key, _ in keys)]
    assert missing == []
    return keys


def keys_in_text():
    """A made-up key for each rule of the scanner that knows a key, as rule, text and key.

    ``{}`` in the text is the place of the key.
    """
    from tests.security.test_dlp import _pem

    keys = [(rule, "{}", key) for key, rule in fixed_starts()]
    # The alphabet of these holds "_" and "-", so a key can end in a mark too.
    keys += [
        (rule, "{}", key[:-1] + end)
        for rule, _, key in list(keys)
        if rule in ("anthropic-api-key", "google-api-key", "sendgrid-key")
        for end in "_-"
    ]
    keys.append(("private-key-block", "{}", _pem("PRIVATE" + " KEY")))
    keys.append(("aws-secret-key", "aws_secret_access_key: {}", "Ab1/" * 10))
    assert {rule for rule, _, _ in keys} == dlp_rules._FIXED_KEY_RULES | {"jwt-token"}
    return keys


#: What people put around a key in a text.
MARKS = {
    "underscore": ("_", "_"),
    "two underscores": ("__", "__"),
    "three underscores": ("___", "___"),
    "star": ("*", "*"),
    "two stars": ("**", "**"),
    "stars and underscore": ("**_", "_**"),
    "tildes": ("~~", "~~"),
    "backtick": ("`", "`"),
    "backticks": ("```", "```"),
    "quote": ("'", "'"),
    "double quote": ('"', '"'),
    "square brackets": ("[", "]"),
    "round brackets": ("(", ")"),
    "braces": ("{", "}"),
    "angle brackets": ("<", ">"),
    "dashes": ("--", "--"),
    "typographic quotes": ("\u201c", "\u201d"),
    "pipes": ("| ", " |"),
    "no-break space": ("\u00a0", "\u00a0"),
    "hidden underscore": ("\\_", "\\_"),
}


#: What people put between the parts of a name.
SEPARATORS = ["_", "-", "/", ":", ".", "@", "__", "_-", " ", "|", "+", "#"]


@pytest.mark.parametrize("separator", SEPARATORS)
def test_a_key_in_a_name_is_hidden_after_and_before_each_separator(separator):
    """A failure names the rule and never prints the key."""
    wrong = []
    for number, (key, rule) in enumerate(fixed_starts()):
        for before, after in (("claude_4", ""), ("claude-4", "x"), ("", "prod")):
            name = (before and before + separator) + key + (after and separator + after)
            row = retention_policy._redact_export_row({"model": name})
            value = retention_policy._redact_export_value({"note": [name], name: 1})
            shown = [row["model"], value["note"][0], list(value)[1]]
            # Of a key with an open end, the text after it can belong to it.
            clean = all(
                f"[REDACTED:{rule}]" in text
                and text.startswith(before)
                and not any(key[at : at + 12] in text for at in range(0, len(key) - 11, 4))
                for text in shown
            )
            if not clean:
                wrong.append((number, rule, before, after))
    assert wrong == []


def test_a_joined_key_with_an_escape_or_a_great_length_is_hidden():
    from tests.security.test_dlp import _jwt

    aws, github = AWS, GITHUB
    escaped = "m_\\u0041" + aws[1:]
    long = "m_sk-" + "proj-" + "aB3x" * 2000
    token = _jwt()  # After a word with the same start, also a very long one.
    for before in ("m_eyJx_", "eyJ_" * 1000):
        text = retention_policy._redact_export_text(before + token)
        hidden_token = token[-12:] not in text and "[REDACTED:jwt-token]" in text
        assert hidden_token
    texts = [escaped, f"{aws}_{github}_{aws}", long, f"x_{aws} y_{github}"]
    shown = [retention_policy._redact_export_text(text) for text in texts]
    hidden = "[REDACTED:aws-access-key]", "[REDACTED:github-token]"
    right = [
        shown[0] == hidden[0],
        shown[1].startswith(f"{hidden[0]}_{hidden[1]}") and aws not in shown[1],
        shown[2] == "m_[REDACTED:openai-api-key]",
        shown[3] == f"x_{hidden[0]} y_{hidden[1]}",
    ]
    assert right == [True] * 4


def test_a_key_in_a_name_in_lower_case_is_hidden():
    """The ingest stores a provider so."""
    wrong = []
    starts = {word.lower() for word, _rule, _length in retention_policy._KEY_STARTS}
    for number, (key, rule) in enumerate(fixed_starts()):
        if rule == "private-key-block":
            continue  # Nobody can read it from its Base64 text in lower case.
        assert key.lower().startswith(tuple(starts))
        for name in ("{}", "team_{}", "team/{}", "{}_prod", "a-{}-b"):
            shown = retention_policy._redact_export_text(name.format(key).lower())
            if f"[REDACTED:{rule}]" not in shown or key.lower()[4:16] in shown:
                wrong.append((number, rule, name))
    assert wrong == []


def test_a_long_record_hides_a_key_in_lower_case_and_keeps_its_bytes():
    low = AWS.lower()
    message = 'say "hi"\\n\u00e9 ' * 80
    record = {"z": 1.50, "a": [1e3, None, True], "text": message, "p": "openai", "n": 10**30}
    ordinary = [
        json.dumps(record),
        json.dumps(record, indent=3, ensure_ascii=False),
        json.dumps(record, separators=(",", ":")) + " \n",
        '{"b":1.0,  "a" : 1E+2, "a":0.10, "asia": "asiapacificnortheast \\u00e9\\/", "t": "'
        + "eyj sg. " * 90
        + '"}',
    ]
    same = [retention_policy._redact_export_text(text) == text for text in ordinary]
    assert same == [True] * 4
    for text in ordinary:
        for joined, shown in (
            (f"team_{low}", "team_[REDACTED:aws-access-key]"),
            (low, "[REDACTED:aws-access-key]"),
        ):
            for form in ('"q": "{}",', '"{}": 1,', '"q": ["{}"],'):
                given, wanted = (
                    text.replace("{", "{" + form.replace("{}", name), 1) for name in (joined, shown)
                )
                right = retention_policy._redact_export_text(given) == wanted
                assert right
    # Also after an escape. A text that is no record stays, and so does a long value.
    escaped = retention_policy._redact_export_text(json.dumps({**record, "q": f"x\n{low}"}))
    assert json.loads(escaped)["q"] == "x\n[REDACTED:aws-access-key]"
    for text in ("w " * 300 + low, "{" + "w " * 300 + low, json.dumps(["w " * 300 + low])):
        same = retention_policy._redact_export_text(text) == text
        assert same


def test_ordinary_names_stay():
    catalogue = json.loads(
        (Path(models.__file__).parent / "data" / "seed_catalog.json").read_text(encoding="utf-8")
    )
    found = set()
    stack = [catalogue]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack += [*item, *item.values()]
        elif isinstance(item, list):
            stack += item
        elif isinstance(item, str):
            found.add(item)
    assert len(found) > 100 and "claude-haiku-4-5" in found
    joined = {
        f"{a}{separator}{name}"
        for name in found
        for a in ("my", "team_1")
        for separator in "_-/:.@"
    }
    under = {name.replace("-", "_") for name in found}
    more = {
        *(
            "my_agent",
            "task_runner_7",
            "AKIA_team",
            "xai-grok_4",
            "model_xai-grok-4-fast",
            "my_hf_model",
        ),
        *(
            "npm_build_agent",
            "agent_sk-learn",
            "bot_ghp_reader",
            "team_SG.east",
            "gsk_llama-3_3-70b",
        ),
        *("hf_mirror_deepseek-r1-distill-llama-70b", "signed X-Amz-Credential=" + "ASIA" + AWS[4:]),
    }
    more |= {
        "asia-northeast1",
        "asiapacific",
        "asia_pacific_southeast_1",
        "asiapacificnortheast",
        "sg.team.model",
    }
    more |= {name.lower() for name in found | joined | under | more if "Credential" not in name}
    changed = [
        name
        for name in sorted(found | joined | under | more)
        if retention_policy._redact_export_text(name) != name
    ]
    assert changed == []


def test_the_scan_of_a_request_does_not_change():
    """There, a long random text can have the start of a key after "_" by chance."""
    for mode in ("block-keys", "redact"):
        scanner = DLPScanner(mode=mode)
        for name in (f"claude_{AWS}", f"claude_{GITHUB}", f"{AWS}_prod"):
            untouched = scanner.scan(name) == [] and scanner.redact(name) == name
            assert untouched


def test_the_filter_in_the_telemetry_header_is_a_name_too(tmp_path, capsys):
    out = telemetry(tmp_path, capsys, [AWS], "json", provider=AWS)
    assert AWS not in out and len(json.loads(out)["data"]) == 1


def test_the_filter_is_hidden_also_without_a_database(tmp_path, capsys):
    cmd_telemetry_export(
        argparse.Namespace(
            format="json", since=None, until=None, provider=AWS, _db_path=tmp_path / "none.db"
        )
    )
    out = capsys.readouterr().out
    assert json.loads(out)["meta"]["filters"]["provider"] == "[REDACTED:aws-access-key]"


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_telemetry_export_never_changes_an_id(tmp_path, capsys, fmt):
    """Two records with one redacted ID could not be told apart."""
    out = telemetry(tmp_path, capsys, ["m"], fmt, trace=AWS)
    assert f"{AWS}-0" in out and "REDACTED" not in out


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_a_clean_telemetry_export_is_byte_identical(tmp_path, capsys, monkeypatch, fmt):
    monkeypatch.setattr("tokenpak.cli.commands.telemetry.datetime", _Clock)
    out = telemetry(tmp_path, capsys, CLEAN, fmt)
    monkeypatch.setattr(_retention_policy, "_redact_export_row", lambda row: row)
    assert telemetry(tmp_path, capsys, CLEAN, fmt) == out and "555-123-4567" in out


class _Clock:
    @staticmethod
    def now(zone):
        return _Clock

    @staticmethod
    def isoformat():
        return "2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize("options", [(), ("--by-model",)], ids=["entries", "by-model"])
def test_cost_export_hides_a_secret(home, capsys, dlp, options):
    requests_db(home, [AWS, f"bot {GITHUB} x"])
    out = cost(capsys, *options)
    assert AWS not in out and GITHUB not in out
    rows = list(csv.DictReader(io.StringIO(out)))
    assert {row["model"] for row in rows} == {
        "[REDACTED:aws-access-key]",
        "bot [REDACTED:github-token] x",
    }
    assert all(row["tokens_input"] == "5551234567" for row in rows)
    if not options:
        assert {row["agent"] for row in rows} == {row["model"] for row in rows}


def test_the_other_cost_export_hides_a_secret(home):
    requests_db(home, [AWS, "claude"])
    lines = cost_command.export_csv_data("today").splitlines()
    today = date.today().isoformat()
    assert lines[1:] == [
        f"{today},[REDACTED:aws-access-key],5551234567,2,0.25",
        f"{today},claude,5551234567,2,0.25",
    ]


@pytest.mark.parametrize("options", [(), ("--by-model",), None], ids=["entries", "by-model", "old"])
def test_a_clean_cost_export_is_byte_identical(home, capsys, monkeypatch, options):
    def export():
        return cost_command.export_csv_data() if options is None else cost(capsys, *options)

    requests_db(home, CLEAN)
    out = export()
    monkeypatch.setattr(_retention_policy, "_redact_export_row", lambda row: row)
    assert export() == out and "555-123-4567" in out


def test_every_column_is_either_a_name_or_left_alone():
    """A new column needs a decision here."""
    from tokenpak.telemetry._spend_report import COLUMNS

    names = retention_policy._EXPORT_NAME_FIELDS
    assert set(_FIELDS) - names == {
        "trace_id",
        "ts",
        "ts_iso",
        "duration_ms",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cost_usd",
    }
    assert set(COLUMNS) - names == {
        "request_id",
        "timestamp",
        "cost_usd",
        "tokens_input",
        "tokens_output",
    }


def test_the_policy_names_the_message_store(capsys):
    policy = retention_policy.build_retention_redaction_policy()
    (store,) = [s for s in policy["stores"] if s["store_id"] == "task_message_store"]
    assert store["exists"] is None and "host chooses" in store["location"]
    assert "30 days" in store["retention"] and "Off:" in store["purpose"]
    assert "plain text" in store["redaction"]
    shown = retention_policy.format_retention_redaction_policy(policy)
    assert "Task message store (companion pilot) [unknown (the host chooses the path)]" in shown


def test_the_policy_and_the_message_store_give_the_same_time():
    from tokenpak.companion import _task_capture

    assert _task_capture._KEPT_SECONDS == 30 * 24 * 3600


@pytest.mark.parametrize(
    "value", ["short", {"n": 1}, {"a": ["short"]}, '{"n": 1}', '["short"]', 'x: [{"n": 1}]']
)
def test_a_long_name_with_many_values_takes_linear_time(value) -> None:
    def seconds(size: int) -> float:
        row = {"x" * size + "_api_key": [value] * (size // 50)}
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            _retention_policy._redact_export_value(row)
            retention_policy._secrets_in(row)
            best = min(best, time.perf_counter() - start)
        return best

    assert seconds(80_000) < 8 * seconds(20_000)  # Four times as much, sixteen if quadratic.


@pytest.mark.parametrize("length", [0, 150, 199, 200, 201, 5000])
def test_the_end_of_a_long_name_counts(length) -> None:
    part = "Zq7xKp2vLm9TqR4w"
    for name in ("api_key", "db_password", "x-api-key", "Authorization"):
        value = f"Bearer {part * 2}" if name == "Authorization" else part * 2
        named = "x" * (length - 1) + "_" * bool(length) + name
        for given in (value, [value], [[value]]):
            clean = _retention_policy._redact_export_value({named: given})
            if part in json.dumps(clean):
                pytest.fail(f"a value of {name} stays")
        assert _retention_policy._redact_export_value({named: ["short", 7]}) == {
            named: ["short", 7]
        }
