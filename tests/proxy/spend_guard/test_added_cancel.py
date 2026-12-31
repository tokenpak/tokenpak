"""A directive behind background information, or in words of Claude Code, only adds.

The guard did not read it there before. What it held, limited or only counted at that time
stays so: a cancel ends the hold and the grant of the session, and it lifts nothing. A limit
does not turn the text next to it into an approval.
"""

from __future__ import annotations

import itertools

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator
from tokenpak.proxy.tokenpak_guard.intent import _NEGATIVE, _POSITIVE

from .test_framed_like_plain import ASK, COST, HIGH, HIGHER, LOW, STOP
from .test_messages_without_words import decided
from .test_reroute_limit_precedence import _isolated  # noqa: F401

REMINDER = "<system-reminder>Today is Sunday.</system-reminder>\n"
ONCE, SESSION = "[TPK: allow=once] ", "[TPK: allow=session] "
BOTH = "[TPK: max=900k_tokens max=$5] "
STOPS = [
    STOP,
    STOP + " Go on",
    "[TPK: cancel max=900k_tokens] Go on",
    "[TPK: cancel max=$9] Go on",
    "[TPK: cancel allow=session] Go on",
]
ORDERS = ("before", "between", "after")
#: The limits of a request that the guard sent before.
LIMITS = {
    "n": (None, None),
    "t": (900_000, None),
    "c": (None, 5.0),
    "d": (None, 9.0),
    "b": (900_000, 5.0),
    "m": (900_000, 9.0),
}
#: What it did with these texts and each of ``STOPS``: in front of them, behind the first one
#: and behind all of them. "." is a request that it did not send. The first codes are for a cancel
#: behind background information, the others for a last text in words of the client. They were
#: recorded with the guard of that time. A grant of the session changed none of them.
OLD = {
    (): ("nntdn nnnnn nntdn", "nnnnn nnnnn nnnnn"),
    ("A",): ("nnnnn nnnnn nntdn", ".ntdn nnnnn nnnnn"),
    (LOW + "A",): ("..... ..... .....", ".ntdn ..... ....."),
    (HIGH + "A",): ("ttttt ttttt tttmt", ".ntdn ttttt ttttt"),
    (COST + "A",): ("ccccc ccccc ccbcc", ".ntdn ccccc ccccc"),
    (BOTH + "A",): ("bbbbb bbbbb bbbbb", ".ntdn bbbbb bbbbb"),
    (ASK + "A",): ("..... ..... .....", ".ntdn ..... ....."),
    (ONCE + "A",): ("nnnnn nnnnn nntdn", ".ntdn nnnnn nnnnn"),
    (SESSION + "A",): ("nnnnn nnnnn nntdn", ".ntdn nnnnn nnnnn"),
    (STOP,): ("..... ..... .....", ".ntdn ..... ....."),
    (STOP + " A",): ("nnnnn nnnnn nntdn", ".ntdn nnnnn nnnnn"),
    (LOW + "A", COST + "B"): ("ccccc ..... .....", ".ntdn ..... ....."),
    (COST + "A", ASK + "B"): ("..... ..... ccbcc", ".ntdn ccccc ccccc"),
    (ASK + "A", HIGH + "B"): ("ttttt ..... .....", ".ntdn ..... ....."),
    (SESSION + "A", LOW + "B"): ("..... ..... nntdn", ".ntdn nnnnn nnnnn"),
    (ASK + "A", STOP + " B"): ("nnnnn nnnnn .....", ".ntdn ..... ....."),
}


def before(earlier, form, held, order, stop):
    """The limits of the request that the guard sent before, or None."""
    if form in ("queued", "refused"):  # It read nothing there, and an open hold stopped it.
        return None if held else LIMITS["n"]
    if held and (held == "asked" or order == "before" or "allow" not in "".join(earlier[:1])):
        return None
    codes = OLD[earlier][form == "queued-last"].split()[ORDERS.index(order)]
    return LIMITS.get(codes[STOPS.index(stop)])


def joined(earlier, order, stop):
    if order == "between":
        return (*(earlier[:1] or ("Y",)), stop, *(earlier[1:] or ("Z",)))
    return (stop, *earlier) if order == "before" else (*earlier, stop)


@pytest.mark.parametrize("held", ["", "other", "asked"])
@pytest.mark.parametrize("form", ["plain", "queued-last", "queued", "refused"])
@pytest.mark.parametrize("earlier", OLD, ids=lambda texts: " + ".join(texts) or "nothing")
def test_nothing_is_sent_or_unlimited_that_was_not(tmp_path, monkeypatch, earlier, form, held):
    limits = []
    decide = orchestrator.decide

    def seen(*args, tip=None, **kwargs):
        limits.append((tip.max_tokens, tip.max_cost_usd) if tip else (None, None))
        return decide(*args, tip=tip, **kwargs)

    monkeypatch.setattr(orchestrator, "decide", seen)
    cases = itertools.product(ORDERS, STOPS, (True, False) if form == "plain" else (True,))
    for number, (order, stop, granted) in enumerate(cases):
        limits.clear()
        texts = joined(earlier, order, REMINDER + stop if form == "plain" else stop)
        path = tmp_path / f"{number}.db"
        found, body = decided(path, texts, form, "nothing", held, granted)
        case = order, stop, granted, found
        if found[0] == "sent":
            was = before(earlier, form, held, order, stop)
            assert was is not None, case
            for old, new in zip(was, limits[-1]):
                assert old is None or new is not None and new <= old, case
        if order == "after":
            assert found[2] is False, case
            assert not held or found[:2] == ("cancel", None), case
            assert found[0] != "sent" or b"[TPK: cancel" not in body, case


@pytest.mark.parametrize("lead", ["", REMINDER], ids=["cancel in front", "cancel behind"])
@pytest.mark.parametrize("held", ["", "other", "asked"])
def test_a_cancel_lifts_nothing_behind_background_text(tmp_path, held, lead):
    """Also when the directive in front of it stands behind background information."""
    for number, (stop, granted) in enumerate(itertools.product(STOPS, (True, False))):
        for name, first in {"estimate": ASK, "cancel": STOP, "limit": LOW}.items():
            texts = REMINDER + (first if first == STOP else first + "A"), lead + stop
            path = tmp_path / f"{name}-{number}.db"
            found, _ = decided(path, texts, "plain", "nothing", held, granted)
            if first == LOW and not held and stop != STOP:
                assert found == ("refused", "pending", False), (name, stop)
            else:
                assert found == ("cancel", None, False), (name, stop)
        texts = REMINDER + stop, lead + ASK + "A"
        found, _ = decided(tmp_path / f"{number}.db", texts, "plain", "nothing", held, granted)
        assert found == ("counted", "pending" if held else None, granted), stop


#: Whether the guard approved before, with a limit alone in words of the client next to a word that
#: approves: with a hold of another question, and with one of the question in front of them.
APPROVED = {
    ("queued-first", "other"): False,
    ("queued-last", "other"): False,
    ("refused-first", "other"): False,
    ("refused-last", "other"): False,
    ("queued-first", "asked"): True,
    ("queued-last", "asked"): False,
    ("refused-first", "asked"): False,
    ("refused-last", "asked"): False,
}


@pytest.mark.parametrize(("form", "held"), APPROVED)
def test_a_limit_in_words_of_the_client_makes_no_approval(tmp_path, form, held):
    """Each word that approves or denies, also with a capital and a sign behind it."""
    for number, word in enumerate(sorted(_POSITIVE | _NEGATIVE)):
        said = (word, word.capitalize() + "!")[number % 2]
        texts = (HIGHER, said) if form.endswith("first") else (said, HIGHER)
        found, _ = decided(tmp_path / f"{number}.db", texts, form, "nothing", held, False)
        if word in _NEGATIVE:
            assert found == ("cancel", None, False), said
        elif APPROVED[form, held]:
            assert found == ("sent", None, False), said
        else:
            assert found == ("refused", "pending", False), said


#: Directives that did not count before in words of the client. None of them cancels.
NEWER = [
    ASK,
    "[TPK: estimate=on max=1_tokens] ",
    LOW,
    COST,
    "[TPK: allow=once] ",
    "[TPK: allow=session] ",
    "[TPK: bypass] ",
    "[TPK: reroute=on] ",
]


@pytest.mark.parametrize("held", ["", "other"])
@pytest.mark.parametrize("form", ["queued-last", "refused-last"])
def test_words_of_the_client_take_away_no_cancel(tmp_path, form, held):
    """An ordinary cancel still ends the hold and the grant when one of them is behind it."""
    stops = [STOP, *(f"{stop}A" for stop in STOPS if stop != STOP)]
    for number, (stop, newer, words) in enumerate(itertools.product(stops, NEWER, ("", "B"))):
        path = tmp_path / f"{number}.db"
        texts = stop, (newer + words).strip()
        found, _ = decided(path, texts, form, "nothing", held, True)
        assert found[2] is False, texts
        if held or "estimate" in newer or stop == STOP:
            assert found == ("cancel", None, False), texts
        else:
            assert found[0] == ("refused" if newer == LOW else "sent"), texts
