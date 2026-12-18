"""Private compatibility module for TokenPak Pro 0.7.1 and earlier.

The ``tokenpak pakplan`` command moved to ``tokenpak pak plan`` in 1.36.0, and
its code moved to :mod:`tokenpak.cli.commands.pak`. The Pro daemon imports
three private helpers from this module path to read the recall database, so
this module keeps that path working. It registers no command and has no
public names.
"""

from __future__ import annotations

from tokenpak.cli.commands.pak import _pak_summary as _pak_summary
from tokenpak.cli.commands.pak import _query_paks as _query_paks
from tokenpak.cli.commands.pak import _recall_db as _recall_db

__all__: list[str] = []
