# SPDX-License-Identifier: Apache-2.0
"""Corrected operations for packaged recipes whose shipped operations are wrong.

Some packaged YAML recipes use regular expressions that damage what they
compress. For example, ``cp-base64-truncation`` keeps the whole payload and
appends ``[:64]...``, and ``py-fstring-simplification`` appends a ``#``
comment inside a call. Only ``RecipeSDK.apply`` and ``apply_builtin`` use this
table. The shipped YAML files, the catalog engine and ``RecipeSDK.test`` and
``benchmark`` keep their behavior.

A record is corrected only when its name and its operations are exactly the
shipped ones, so an edited copy runs as written. Each corrected list is the
list that tokenpak/tokenpak#739 ships in the YAML file.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

_Ops = list[dict[str, Any]]

# name: (shipped operations, corrected operations)
CORRECTIONS: dict[str, tuple[_Ops, _Ops]] = {
    "cp-base64-truncation": (
        [
            {
                "type": "regex_replace",
                "pattern": '(?<=["\\s:,])([A-Za-z0-9+/]{64,}={0,2})(?=["\\s,}])',
                "replacement": "\\1[:64]...",
            }
        ],
        [
            {
                "type": "regex_replace",
                "pattern": '(?<=["\\s:,])([A-Za-z0-9+/]{64})[A-Za-z0-9+/]{4,}={0,2}(?=["\\s,}])',
                "replacement": "\\1...",
            }
        ],
    ),
    "cp-notebook-output-stripping": (
        [
            {
                "type": "regex_replace",
                "pattern": '("image/(?:png|jpeg|gif|bmp|svg\\+xml)":\\s*")'
                '[A-Za-z0-9+/=\\s\\\\n]{64,}(")',
                "replacement": "\\1\u2026\\2",
            },
            {
                "type": "regex_replace",
                "pattern": "[A-Za-z0-9+/]{512,}={0,2}",
                "replacement": "\u2026",
            },
            {
                "type": "regex_replace",
                "pattern": '"execution_count":\\s*\\d+',
                "replacement": '"execution_count": null',
            },
            {"type": "json_compact"},
        ],
        [{"type": "notebook_strip_outputs"}, {"type": "json_compact"}],
    ),
    "cp-sql-normalization": (
        [
            {"type": "sql_uppercase_keywords"},
            {"type": "regex_replace", "pattern": "--[^\\n]*", "replacement": ""},
            {"type": "regex_replace", "pattern": "\\s+", "replacement": " ", "scope": "inline"},
        ],
        [
            {
                "type": "sql_uppercase_keywords",
                "strip_line_comments": True,
                "collapse_whitespace": True,
            }
        ],
    ),
    "gen-empty-block-pruning": (
        [
            {"type": "regex_replace", "pattern": "\\n(\\s*\\n){3,}", "replacement": "\n\n"},
            {"type": "remove_lines", "condition": "blank_only"},
        ],
        [{"type": "remove_lines", "condition": "blank_only"}],
    ),
    "gen-long-url-shortening": (
        [
            {
                "type": "regex_replace",
                "pattern": "https?://[^\\s\\\"'<>]{120,}",
                "replacement": "[URL]",
            }
        ],
        [
            {
                "type": "regex_replace",
                "pattern": "(https?://(?=[^\\s\"'<>]{112,})[^\\s\"'<>\\x23?]+)[?\\x23][^\\s\"'<>]+",
                "replacement": "\\1",
            }
        ],
    ),
    "gen-markdown-formatting-normalization": (
        [
            {"type": "regex_replace", "pattern": "\\*{3,}", "replacement": "**"},
            {
                "type": "regex_replace",
                "pattern": "#{1,6}(?!\\s)",
                "replacement_fn": "add_space_after_hash",
            },
            {
                "type": "regex_replace",
                "pattern": "\\n(#{1,6} .+)\\n(?!\\n)",
                "replacement": "\n\\1\n\n",
            },
        ],
        [{"type": "md_normalize_formatting"}],
    ),
    "js-console-log-removal": (
        [
            {
                "type": "regex_replace",
                "pattern": "^\\s*console\\.(log|debug|info|warn)\\(.*\\);\\s*$",
                "replacement": "",
                "flags": "multiline",
            }
        ],
        [
            {
                "type": "regex_replace",
                "pattern": "^[ \\t]*console\\.(log|debug|info)\\([^;\\n]*\\);[ \\t]*$",
                "replacement": "",
                "flags": "multiline",
            }
        ],
    ),
    "md-heading-hierarchy-normalization": (
        [
            {"type": "md_normalize_heading_levels"},
            {
                "type": "regex_replace",
                "pattern": "\\n(#{1,6} .+)\\n(?!\\n)",
                "replacement": "\n\\1\n\n",
            },
        ],
        [{"type": "md_normalize_heading_levels"}],
    ),
    "py-comment-density-reduction": (
        [
            {
                "type": "regex_replace",
                "pattern": "(?m)(\\s+)#(?!:)(?! type:)(?! noqa)(?! pragma).*$",
                "replacement": "",
            }
        ],
        [{"type": "python_remove_inline_comments"}],
    ),
    "py-fstring-simplification": (
        [
            {
                "type": "regex_replace",
                "pattern": 'f"([^"{}]*)\\{(\\w+)\\}([^"{}]*)"',
                "replacement": '"\\1{\\2}\\3" # f-str',
            }
        ],
        [{"type": "python_fstring_hint"}],
    ),
    "py-init-dedup": (
        [
            {"type": "dedup_consecutive_lines", "strip_before_compare": True},
            {"type": "python_init_dedup_all_entries"},
        ],
        [{"type": "python_import_dedup"}, {"type": "python_init_dedup_all_entries"}],
    ),
}


def corrected_operations(name: Any, operations: Any) -> _Ops | None:
    """Return a fresh copy of the corrected operations, or None to run the record as written."""
    entry = CORRECTIONS.get(name) if isinstance(name, str) else None
    if entry is None or operations != entry[0]:
        return None
    return deepcopy(entry[1])
