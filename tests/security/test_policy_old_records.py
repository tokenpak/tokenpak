# SPDX-License-Identifier: Apache-2.0
"""The policy and its page say what stays in records of earlier versions and in older copies."""

from __future__ import annotations

from pathlib import Path

import pytest

from tokenpak.security.retention_policy import build_retention_redaction_policy

PAGE = Path(__file__).parents[2] / "docs" / "guides" / "enterprise" / "compliance-mapping.md"


@pytest.mark.parametrize(
    ("store", "field", "sentence", "row"),
    [
        ("companion_state", "redaction", "earlier versions keep what they have", "journal.db`, "),
        ("session_capsules", "redaction", "earlier versions keep what they have", "capsules/`"),
        ("context_store", "retention", "older copy of the file back", "`ctx_store.db`"),
        ("settings_and_counters", "purpose", "config.yaml.bak", None),
    ],
)
def test_policy_names_what_stays(store, field, sentence, row, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    entry = next(s for s in build_retention_redaction_policy()["stores"] if s["store_id"] == store)
    assert sentence in entry[field]
    if row:
        lines = [x for x in PAGE.read_text(encoding="utf-8").splitlines() if x.startswith("| `")]
        assert any(row in x.split("|")[1] + "," and sentence in x for x in lines)
