"""Source-line index for ordinary Git text patches. Never resolve paths."""

from __future__ import annotations

import re
from typing import Any

_FILE = re.compile(r"diff --git a/(\S+) b/\1")
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")


def changed_files(source: str) -> dict[str, Any]:
    lines = source.split("\n")
    if lines[-1] == "":
        lines.pop()
    files = []
    seen = set()
    i = 0
    while i < len(lines):
        header = _FILE.fullmatch(lines[i])
        if not header or header[1] in seen:
            raise ValueError("unknown or repeated path")
        path = header[1]
        seen.add(path)
        file_line = i + 1
        i += 1
        kind = "modified"
        if i < len(lines) and re.fullmatch(r"(new file|deleted file) mode 100[67]\d\d", lines[i]):
            kind = "added" if lines[i].startswith("new") else "deleted"
            i += 1
        if i < len(lines) and re.fullmatch(
            r"index [a-f0-9]+\.\.[a-f0-9]+(?: 100[67]\d\d)?", lines[i]
        ):
            i += 1
        old = "/dev/null" if kind == "added" else "a/" + path
        new = "/dev/null" if kind == "deleted" else "b/" + path
        if lines[i : i + 2] != ["--- " + old, "+++ " + new]:
            raise ValueError("inconsistent file headers")
        i += 2
        hunks = []
        added = removed = 0
        while i < len(lines) and (h := _HUNK.fullmatch(lines[i])):
            hunks.append([i + 1, lines[i]])
            before, after = int(h[2] or 1), int(h[4] or 1)
            if (kind == "added" and before) or (kind == "deleted" and after):
                raise ValueError("invalid file range")
            i += 1
            changed = False
            while i < len(lines) and not lines[i].startswith(("diff --git ", "@@ ")):
                line = lines[i]
                i += 1
                if line == r"\ No newline at end of file":
                    continue
                if not line or line[0] not in " +-":
                    raise ValueError("unexpected patch line")
                before -= line[0] != "+"
                after -= line[0] != "-"
                added += line[0] == "+"
                removed += line[0] == "-"
                changed |= line[0] != " "
            if before or after or not changed:
                raise ValueError("incomplete hunk")
        if not hunks:
            raise ValueError("missing file content")
        files.append(
            dict(path=path, line=file_line, kind=kind, added=added, removed=removed, hunks=hunks)
        )
    if not files:
        raise ValueError("empty patch")
    return {"files": files}
