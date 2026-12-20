# SPDX-License-Identifier: Apache-2.0
"""Which blocks an explicit search shows.

BM25 gives low scores in a small vault: in nine files, a word that only one of them has
scores 1.9. The limit of 2.0 for text that goes into a prompt without a question would
hide all of them. So a person who asks gets the matches of a small vault with any score.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

SMALL_VAULT_BLOCKS = 20
#: The default limit of each index. A file that has the asked path counts as much.
_LIMIT = 2.0

_WORD = re.compile(r"[A-Za-z0-9_]+")
#: A folder, or a file name with an ending.
_PATH = re.compile(r"[/\\]|\.\w+$")
#: Words that say nothing about a file. Most have their own token after an apostrophe.
_COMMON = frozenset(
    "a about all also am an and any are as at be been but by can could d did do does for from "
    "get had has have how i if in into is it its just ll m may me more my no not of on one or "
    "our re s should so some such t than that the their them then there these they this those "
    "to up us use ve was we were what when where which who why will with would you your".split()
)


def explicit_search(
    index: Any, query: str, *, top_k: int, min_score: Optional[float] = None
) -> Sequence[tuple[Mapping[str, object], float]]:
    """Search *index* for a person or a tool call that asks.

    *min_score* counts if the caller gives it. Else files whose path has *query* in it come
    first, then the best matches. A large vault keeps its default limit for these, and there
    *query* must look like a path: a word such as "test" is in too many of them.
    """
    search: Callable[..., Sequence[tuple[Mapping[str, object], float]]] = index.search
    if min_score is not None:
        return search(query, top_k=top_k, min_score=min_score)
    count = getattr(index, "block_count", None)
    if not isinstance(count, int):
        count = len(_blocks(index))
    if 0 < count <= SMALL_VAULT_BLOCKS:
        words = _WORD.sub(lambda word: "" if word[0].lower() in _COMMON else word[0], query)
        if not words.strip():
            return []
        found = search(words, top_k=count, min_score=0.0)
        paths = _with_path(index, query)
    else:
        found = search(query, top_k=top_k, min_score=_LIMIT)
        paths = _with_path(index, query) if _PATH.search(query.strip()) else []
    scores = {str(block.get("block_id")): (block, score) for block, score in found}
    first = [scores.get(str(block["block_id"]), (block, 0.0)) for block in paths[:top_k]]
    names = {block.get("block_id") for block, _ in first}
    rest = [match for match in found if match[0].get("block_id") not in names]
    return [*((block, max(score, _LIMIT)) for block, score in first), *rest][:top_k]


def _blocks(index: Any) -> Mapping[str, Mapping[str, object]]:
    """The entries of *index*. The SQLite index has a list without the text of the files."""
    found = index._entries() if hasattr(index, "_entries") else getattr(index, "blocks", None)
    return found if isinstance(found, Mapping) else {}


def _with_path(index: Any, query: str) -> list[dict[str, object]]:
    """The blocks whose path has *query* in it. The shortest path is the closest match."""
    part = query.strip().replace("\\", "/").lower()
    if len(part) < 3:
        return []
    found = []
    for name, block in list(_blocks(index).items()):
        path = block.get("source_path")
        if isinstance(path, str) and part in path.replace("\\", "/").lower():
            shown = {k: v for k, v in block.items() if k[:1] != "_" or k == "_content_file"}
            found.append((len(path), name, {**shown, "block_id": name}))
    return [block for _, _, block in sorted(found, key=lambda match: match[:2])]
