# SPDX-License-Identifier: Apache-2.0
"""Markdown fences and common coding diagnostics used by local text compaction."""

import re

FENCE = re.compile(r"^[ \t]*(\x60{3,}|~{3,})([^\n]*)", re.MULTILINE)

# Prefer recognizable failures over boilerplate. These are soft priorities.
# Use explicit preserve_patterns or critical blocks for mandatory evidence.
_PREFIX = (
    r"^[ \t]*(?:(?P<heading>\#+[ \t]+)|"
    r"(?:\[[^\]\r\n]{1,40}\][ \t]+)?"
    r"(?:\[?(?:ERROR|FATAL|FAIL(?:ED|URE)?|PANIC|EXCEPTION|TRACEBACK|ASSERT)\b"
    r"|npm[ \t]+ERR!|E[ \t]{2,}\S"
)
_TYPED = (
    r"|[a-z_.][\w.]{0,80}(?:Error|Exception):"
    r"|[^\s:()]{1,200}\.[a-z]{1,5}(?::\d+(?::\d+)?|\(\d+,\d+\)):[ \t]*error\b"
)
_REST = r"))[^\n]*"
_FLAGS = re.MULTILINE | re.IGNORECASE
# A typed exception or file location needs a colon. Plain lists and long
# paragraphs can skip the file and exception alternatives entirely.
IMPORTANT_LINE = re.compile(_PREFIX + _TYPED + _REST, _FLAGS)
PLAIN_LINE = re.compile(_PREFIX + _REST, _FLAGS)
