# SPDX-License-Identifier: Apache-2.0
"""The rules of .gitleaks.toml find the keys that the default rules miss.

scripts/release_gate/check_secret_rules.py makes the values and runs the real
gitleaks in the secret scan workflow. Here the same patterns run in Python, so
that this test needs no gitleaks. A failure names the form, never the value.
"""

import math
import re
import shutil
import sys
import tomllib
from collections import Counter

import pytest

from scripts.release_gate import check_secret_rules as rules
from tokenpak.security.dlp import DLPScanner

STAND_IN = """
import json, pathlib, sys
value = lambda name: sys.argv[sys.argv.index(name) + 1]
names = sorted(pathlib.Path(value("--source")).iterdir(), key=lambda path: int(path.stem))
found = [{"File": str(path)} for path in names[:-6]]
pathlib.Path(value("--report-path")).write_text(json.dumps(found), encoding="utf-8")
"""


def _entropy(text: str) -> float:
    return -sum(n / len(text) * math.log2(n / len(text)) for n in Counter(text).values())


def _own_rules_find(text: str) -> bool:
    """What gitleaks does with the rules of .gitleaks.toml: keyword, pattern, entropy."""
    for rule in tomllib.loads(rules.CONFIG.read_text(encoding="utf-8"))["rules"]:
        if any(word in text.lower() for word in rule["keywords"]):
            for match in re.finditer(rule["regex"], text):
                if _entropy(match[0]) > rule.get("entropy", 0):
                    return True
    return False


def test_own_rules_find_each_form() -> None:
    secrets = [(form, make()) for form, make in rules.AWS_SECRET.items()]
    files = rules.samples(rules.OWN) + secrets
    missed = sorted({name for name, text in files if not _own_rules_find(text)})
    assert not missed


def test_own_rules_leave_ordinary_text() -> None:
    found = [name for name, text in rules.ORDINARY.items() if _own_rules_find(text)]
    assert not found


def test_the_forms_are_the_forms_that_the_product_finds() -> None:
    """A form that the product does not know would prove nothing about its families."""
    scanner = DLPScanner(mode="warn", pii_email=False)
    missed = sorted({name for name, text in rules.all_samples() if not scanner.scan(text)})
    assert not missed


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="needs gitleaks")
def test_gitleaks_finds_each_form_and_leaves_ordinary_text(capsys) -> None:
    status = rules.main()
    assert status == 0, capsys.readouterr().out


@pytest.mark.parametrize(
    ("program", "status"),
    [
        (STAND_IN, 0),
        (STAND_IN.replace("[:-6]", "[:-5]"), 1),  # ordinary text is found
        (STAND_IN.replace("[:-6]", "[1:-6]"), 1),  # one value is missed
        (STAND_IN + "raise SystemExit(1)", 2),
        ("", 2),  # no report
        (STAND_IN.replace("json.dumps(found)", "''"), 2),
        (STAND_IN.replace("json.dumps(found)", "'null'"), 2),
    ],
)
def test_the_check_fails_when_gitleaks_misses_or_stops(tmp_path, program, status) -> None:
    assert len(rules.ORDINARY) == 6
    (tmp_path / "stand_in.py").write_text(program, encoding="utf-8")
    assert rules.main((sys.executable, str(tmp_path / "stand_in.py"))) == status


def test_the_check_fails_without_gitleaks(tmp_path) -> None:
    assert rules.main((str(tmp_path / "none"),)) == 2
