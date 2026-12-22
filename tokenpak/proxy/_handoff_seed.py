# SPDX-License-Identifier: Apache-2.0
"""Select what a fresh session needs to continue the work of a request.

``select_handoff_seed`` is the one place that decides this. A preview and a handoff
file that TokenPak writes by itself use the same result.

It reads the text that the user typed, the statements of the assistant, and which tool
calls have a recorded result. It never copies reasoning, tool output or tool arguments,
apart from the file, the plan items or the program names that a call has.

An objective is a guess when several requests can be meant, or when none is visible.
The seed then has the status ``needs_selection`` and the requests to choose from.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from tokenpak.proxy._request_text import request_messages
from tokenpak.proxy.tokenpak_guard.directive import _DIRECTIVE_RE
from tokenpak.proxy.tokenpak_guard.intent import _NEGATIVE, _POSITIVE, _normalize

SeedStatus = Literal["selected", "needs_selection"]

#: Longest objective in the handoff metadata.
OBJECTIVE_CHARS = 1_200
_FOLLOW_UP_CHARS = 600
_LINE_CHARS = 320
_TARGET_CHARS = 120
_MOST_CANDIDATES = 4
_MOST_FOLLOW_UPS = 3

# --- What the user typed ----------------------------------------------------------

# Text that a client adds to a user message.
_CLIENT_TAGS = (
    "task-notification|system-reminder|local-command-caveat|local-command-stdout"
    "|local-command-stderr|command-message|ide_opened_file|ide_selection|environment_context"
    "|user_instructions|turn_aborted"
)
_CLIENT_TAG = re.compile(rf"<({_CLIENT_TAGS})\b[^<>]*>", re.I)
_PROJECT_RULES = re.compile(r"\s*# AGENTS\.md instructions[^\n]*\s*<(INSTRUCTIONS)>", re.I)
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]\n]{0,40}\]", re.I)
_COMMAND = re.compile(r"<command-name>\s{0,20}(/?[\w:.-]{1,200})\s{0,20}</command-name>", re.I)
_COMMAND_ARGS = re.compile(r"<command-args>", re.I)
# Commands that control the client. They ask the model for nothing.
_CLIENT_COMMANDS = frozenset(
    "/clear /compact /config /context /cost /effort /exit /fast /help /login /logout /memory "
    "/model /permissions /resume /rewind /status /usage".split()
)
# A client that shortened the conversation puts a summary in place of the earlier messages.
_SUMMARY = re.compile(
    r"\s*(?:This session is being continued from a previous conversation"
    r"|Another language model started to solve this problem)",
    re.I,
)
_LINE_DIRECTIVE = re.compile(r"^[ \t]*\[(?:TPK|TIP):[^\]\n]*\][ \t]*", re.I | re.M)

# Replies that let the work go on or end it, beside the words that Spend Guard knows.
_CONTROL = (
    _POSITIVE
    | _NEGATIVE
    | frozenset(
        {
            "please",
            "thanks",
            "thank you",
            "lgtm",
            "looks good",
            "sounds good",
            "great",
            "perfect",
            "next",
            "resume",
            "retry",
            "try again",
            "keep going",
            "carry on",
            "go on",
        }
    )
)
_MOST_CONTROL_WORDS = 12

# The approval in front of a request: "Yes, ..." or "go ahead and ...".
_LEADING_APPROVAL = re.compile(
    r"\s*(?:(?:yes|yeah|yep|yup|ok|okay|sure|approved|confirmed|alright|all right|go ahead)"
    r"\s*(?:[,.!;]|\s[-\u2013\u2014])\s+|go ahead (?:and|with)\s+)+",
    re.I,
)
_APPROVAL_SENTENCE = re.compile(
    r"(?:^|(?<=[.!?] ))[ \t]*(?:I (?:hereby |fully )?(?:approve|authori[sz]e)\b"
    r"|you(?: have|'ve(?: got)?) (?:my |full )?(?:approval|permission|authori[sz]ation|go-ahead)\b"
    r"|(?:permission|approval) (?:is )?granted\b)[^.!?\n]*[.!?]?[ \t]*",
    re.I | re.M,
)

# --- How a request relates to the ones before it ----------------------------------

_NEW_TASK = re.compile(
    r"\W*(?:(?:ok|okay|now|next|so|and|alright|great|thanks|done|good)\W+)*"
    r"(?:let'?s\s+|please\s+)?"
    r"(?:switch(?:ing)? gears\b|pivot(?:ing)? to\b|moving on to\b|change of subject\b"
    r"|(?:this is |here'?s |here is )?(?:an? )?(?:completely )?(?:new|different|separate|unrelated)"
    r" (?:task|topic|subject|question|project|request)\b"
    r"|unrelated\s*[:,]"
    r"|forget (?:about )?(?:everything|the above|all (?:of )?that)\b)",
    re.I,
)
_ADDITION = re.compile(
    r"\W*(?:(?:also|and|but|plus|instead|actually|wait|oh|no|never|only|keep|don'?t|do not"
    r"|make sure|remember)\b)",
    re.I,
)
# A word for something said before: "fix that too", "the second one", "option 2", "b".
_REFERENCE = re.compile(
    r"\b(?:it|that|this|them|those|these|ones?|same|former|latter)\b"
    r"(?=\s*(?:$|[.,!?;)]|(?:too|now|again|also|instead|first|next|please|as well)\b))"
    r"|^\W*(?:option\s+)?\w\W*$",
    re.I,
)
_SHORT_WORDS = 8

_CONSTRAINT = re.compile(
    r"\b(?:must|never|do not|don'?t|only|without|avoid|at (?:most|least)|no (?:more|later) than"
    r"|make sure|ensure|preserve|keep|leave|should not|shouldn'?t|unless)\b",
    re.I,
)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
_INLINE_REASONING = re.compile(r"<(think|thinking|reasoning)>.*?(?:</\1>|\Z)", re.S | re.I)

# --- Tool calls -------------------------------------------------------------------

# Tools of the coding clients and providers that change nothing.
_READ_ONLY = frozenset(
    "Read Grep Glob LS NotebookRead WebFetch WebSearch web_search web_search_call "
    "file_search_call tool_search_call".split()
)
_PLANS = {"TodoWrite": ("todos", "content"), "update_plan": ("plan", "step")}
_TOOL_NAME = re.compile(r"[^\w.:-]+")
_PATCHED_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
_PROGRAM = re.compile(r"[A-Za-z][\w.+-]{0,30}")
_ASSIGNMENT = re.compile(r"\w+=")
_SUBCOMMANDS = frozenset(
    "aws cargo docker gh git helm kubectl make npm pip pnpm terraform uv yarn".split()
)


@dataclass(frozen=True)
class HandoffSeed:
    """What a fresh session gets. Each text is redacted."""

    status: SeedStatus
    reason: str
    objective: str = ""
    objective_shortened: bool = False
    follow_ups: tuple[str, ...] = ()
    follow_ups_omitted: int = 0
    candidates: tuple[str, ...] = ()
    candidates_omitted: int = 0
    constraints: tuple[str, ...] = ()
    reported_state: tuple[str, ...] = ()
    recorded_steps: tuple[str, ...] = ()
    unfinished_work: tuple[str, ...] = ()
    uncertain_effects: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    attachments_omitted: int = 0

    @property
    def next_task(self) -> str:
        """The objective and the requests that add to it, empty until one is selected."""
        if self.status != "selected":
            return ""
        return "\n\n".join((self.objective, *self.follow_ups))

    def metadata(self) -> dict[str, Any]:
        return {
            "objective_status": self.status,
            "objective_reason": self.reason,
            "objective_shortened": self.objective_shortened,
            "follow_ups_omitted": self.follow_ups_omitted,
            "candidates": list(self.candidates),
            "candidates_omitted": self.candidates_omitted,
            "constraints": list(self.constraints),
            "recorded_steps": list(self.recorded_steps),
            "unfinished_work": list(self.unfinished_work),
            "uncertain_effects": list(self.uncertain_effects),
            "attachments_omitted": self.attachments_omitted,
        }


@dataclass
class _Reply:
    at: int  # position of the message
    text: str
    approved: bool  # an approval stood in front of it
    attachments: int = 0


@dataclass
class _Thread:
    """A request and the ones that add to it."""

    replies: list[_Reply]
    clear: bool  # nothing before it can be the objective instead


@dataclass
class _Call:
    at: int
    name: str
    arguments: Any
    outcome: Literal["none", "error", "recorded"] = "none"


@dataclass
class _Conversation:
    replies: list[_Reply] = field(default_factory=list)
    statements: list[tuple[int, str]] = field(default_factory=list)
    calls: list[_Call] = field(default_factory=list)
    hidden: bool = False  # the request does not hold its earlier messages


def redact_handoff_text(text: str) -> str:
    """Replace credentials. A failure is raised, so that no text goes out unchecked."""
    from tokenpak.security import DLPScanner, redact_pii

    return redact_pii(DLPScanner("redact").redact(text))


def is_control_reply(text: str) -> bool:
    """Whether *text* only answers a question of TokenPak or the client, and asks for nothing.

    "Yes", "ok, go ahead" and a ``[TPK: ...]`` directive are control replies. "Run pytest" is not.
    """
    while (directive := _DIRECTIVE_RE.match(text)) is not None:
        text = text[directive.end() :]
    normal = _normalize(text)
    if not normal or normal in _CONTROL or normal.split()[0] in _CLIENT_COMMANDS:
        return True
    words = re.split(r"[\s,.!;:]+", normal)
    if len(words) > _MOST_CONTROL_WORDS:
        return False
    at = 0
    while at < len(words):
        # The longest known phrase first: "go ahead" is one phrase, not "go" and a word.
        size = next((n for n in (3, 2, 1) if " ".join(words[at : at + n]) in _CONTROL), 0)
        if not size:
            return False
        at += size
    return True


def _without_client_text(text: str) -> str:
    """*text* without the parts that a client added, in linear time.

    A tag that is not closed is text of the user.
    """
    kept: list[str] = []
    at = 0
    never_closed: set[str] = set()
    opened = _PROJECT_RULES.match(text) or _CLIENT_TAG.search(text)
    while opened is not None:
        name, end = opened[1].lower(), None
        if name not in never_closed:
            end = re.compile(rf"</{name}\s{{0,20}}>", re.I).search(text, opened.end())
        if end is None:
            never_closed.add(name)
        else:
            kept.append(text[at : opened.start()])
            at = end.end()
        opened = _CLIENT_TAG.search(text, max(at, opened.end()))
    return _INTERRUPTED.sub("", "".join([*kept, text[at:]]))


def _typed_text(text: str) -> tuple[str, bool]:
    """The request in a text of the user, and whether an approval stood in front of it."""
    text = _without_client_text(text)
    command = _COMMAND.search(text)
    if command is not None:
        arguments = _COMMAND_ARGS.split(text, maxsplit=1)[1:]
        given = arguments[0].partition("</command-args>")[0] if arguments else ""
        text = f"/{command[1].lstrip('/')} {given}"
    text = _LINE_DIRECTIVE.sub("", text).strip()
    if is_control_reply(text):
        return "", False
    approval = _LEADING_APPROVAL.match(text)
    if approval is not None:
        text = text[approval.end() :]
    text = _APPROVAL_SENTENCE.sub("", text).strip()
    return ("" if is_control_reply(text) else text), approval is not None


def _blocks(content: object) -> Iterator[Mapping[str, Any]]:
    if isinstance(content, str):
        yield {"type": "text", "text": content}
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                yield {"type": "text", "text": block}
            elif isinstance(block, Mapping):
                yield block


def _text_of(block: Mapping[str, Any], *kinds: str) -> str:
    text = block.get("text")
    return text if block.get("type", "text") in kinds and isinstance(text, str) else ""


class _Calls:
    """Pairs each tool call with its result, in the order of the conversation."""

    def __init__(self) -> None:
        self.calls: list[_Call] = []
        self._open: dict[str, list[_Call]] = {}

    def start(self, at: int, name: object, arguments: Any, key: object) -> _Call:
        clean = _TOOL_NAME.sub("_", name)[:64] if isinstance(name, str) else ""
        call = _Call(at, clean or "unnamed tool", arguments)
        self.calls.append(call)
        if isinstance(key, str) and key:
            # Some providers use an ID again in a later turn.
            self._open.setdefault(key, []).append(call)
        return call

    def finish(self, key: object, failed: bool) -> None:
        waiting = self._open.get(key) if isinstance(key, str) else None
        if waiting:
            waiting.pop(0).outcome = "error" if failed else "recorded"


def _read_block_call(at: int, block: Mapping[str, Any], calls: _Calls) -> None:
    """A tool call or result in the content of a Messages turn."""
    kind = str(block.get("type") or "")
    if kind.endswith("tool_use"):
        calls.start(at, block.get("name"), block.get("input"), block.get("id"))
    elif kind.endswith("tool_result"):
        content = block.get("content")
        inner = content.get("type") if isinstance(content, Mapping) else ""
        failed = bool(block.get("is_error")) or str(inner or "").endswith("_error")
        calls.finish(block.get("tool_use_id"), failed)


def _read_item(at: int, item: Mapping[str, Any], calls: _Calls) -> None:
    """A tool call or result that is an item of its own in Responses input."""
    kind = str(item.get("type") or "")
    if kind.endswith("_output"):
        calls.finish(item.get("call_id"), item.get("status") in ("failed", "incomplete"))
    elif kind.endswith("_call"):
        arguments = item.get("arguments", item.get("input", item.get("action")))
        key = item.get("call_id")
        call = calls.start(at, item.get("name") or kind, arguments, key)
        if not key:
            # The provider ran it, and its result is in the item.
            if item.get("error") or item.get("status") in ("failed", "incomplete"):
                call.outcome = "error"
            elif item.get("status") == "completed" or item.get("output") is not None:
                call.outcome = "recorded"


def _read_chat_calls(at: int, message: Mapping[str, Any], calls: _Calls) -> None:
    listed = message.get("tool_calls")
    for call in listed if isinstance(listed, list) else ():
        if isinstance(call, Mapping):
            what = call.get("function") or call.get("custom")
            what = what if isinstance(what, Mapping) else {}
            arguments = what.get("arguments", what.get("input"))
            calls.start(at, what.get("name"), arguments, call.get("id"))
    legacy = message.get("function_call")
    if isinstance(legacy, Mapping):
        name = legacy.get("name")
        calls.start(at, name, legacy.get("arguments"), f"function:{name}")


def _read(body: Mapping[str, Any]) -> _Conversation:
    """Read Messages, Chat Completions and Responses requests into one form."""
    found, calls = _Conversation(), _Calls()
    found.hidden = bool(body.get("previous_response_id") or body.get("conversation"))
    for at, message in enumerate(request_messages(body)):
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        if role is None:
            kind = str(message.get("type") or "")
            found.hidden |= kind == "item_reference" or kind.startswith("compaction")
            _read_item(at, message, calls)
        elif role == "user":
            texts: list[tuple[str, bool]] = []
            attachments = 0
            for block in _blocks(message.get("content")):
                _read_block_call(at, block, calls)
                raw = _text_of(block, "text", "input_text")
                if raw and _SUMMARY.match(raw):
                    found.hidden = True
                elif raw:
                    texts.append(_typed_text(raw))
                elif str(block.get("type")).endswith(("image", "file", "document", "image_url")):
                    attachments += 1
            replies = [_Reply(at, text, approved) for text, approved in texts if text]
            if replies:
                replies[0].attachments = attachments
            found.replies.extend(replies)
        elif role == "assistant":
            parts = []
            for block in _blocks(message.get("content")):
                _read_block_call(at, block, calls)
                parts.append(_text_of(block, "text", "output_text"))
            text = _INLINE_REASONING.sub("", "\n".join(filter(None, parts))).strip()
            if text:
                found.statements.append((at, text))
            _read_chat_calls(at, message, calls)
        elif role == "tool":
            calls.finish(message.get("tool_call_id"), False)
        elif role == "function":
            calls.finish(f"function:{message.get('name')}", False)
    found.calls = calls.calls
    return found


def _is_reference(text: str) -> bool:
    """Whether a short request only has a meaning together with an earlier message."""
    from tokenpak.proxy.reroute import _extract_terms_and_files

    if len(text.split()) > _SHORT_WORDS or _REFERENCE.search(text) is None:
        return False
    _, files, identifiers = _extract_terms_and_files(text)
    return not files and not identifiers


def _names_same_file(files: set[str], others: set[str]) -> bool:
    """Whether a file is in both sets. A name without a folder can mean any folder."""
    if files & others:
        return True
    names = {name.rsplit("/", 1)[-1] for name in files}
    other_names = {name.rsplit("/", 1)[-1] for name in others}
    return bool(files & other_names or names & others)


def _adds_to(reply: _Reply, thread: _Thread, statement: str) -> bool:
    """Whether there is evidence that *reply* continues the request of *thread*.

    *statement* is what the assistant said last before it.
    """
    from tokenpak.proxy.reroute import _extract_terms_and_files

    if reply.approved or _ADDITION.match(reply.text) or _is_reference(reply.text):
        return True
    last_line = statement.rstrip().rsplit("\n", 1)[-1]
    if "?" in last_line and len(reply.text.split()) <= _SHORT_WORDS:
        return True
    words, files, identifiers = _extract_terms_and_files(reply.text)
    before = "\n".join([*(r.text for r in thread.replies), statement[-4_000:]])
    old_words, old_files, old_identifiers = _extract_terms_and_files(before)
    if identifiers & old_identifiers or _names_same_file(files, old_files):
        return True
    shared = len(words & old_words)
    return shared >= 2 and shared >= 0.3 * len(words)


def _threads(found: _Conversation) -> list[_Thread]:
    """Group the requests. A request without evidence of a relation opens an unclear thread."""
    threads: list[_Thread] = []
    statements = iter(found.statements)
    upcoming = next(statements, None)
    statement = ""
    for reply in found.replies:
        while upcoming is not None and upcoming[0] < reply.at:
            statement = upcoming[1]
            upcoming = next(statements, None)
        if _NEW_TASK.match(reply.text):
            threads.append(_Thread([reply], clear=True))
        elif not threads:
            threads.append(_Thread([reply], not found.hidden and not _is_reference(reply.text)))
        elif threads[-1].replies[-1].at == reply.at or _adds_to(reply, threads[-1], statement):
            # The provider reads the texts of one message together, so the seed does too.
            threads[-1].replies.append(reply)
        else:
            threads.append(_Thread([reply], clear=False))
    return threads


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " [shortened]"


def _line(text: str, limit: int = _LINE_CHARS) -> str:
    return _shorten(" ".join(redact_handoff_text(text).split()), limit)


def _arguments(call: _Call) -> Any:
    if isinstance(call.arguments, str):
        try:
            return json.loads(call.arguments)
        except (ValueError, RecursionError):
            return call.arguments
    return call.arguments


def _programs(command: object) -> str:
    """The names of the programs in a shell command, without their arguments."""
    if isinstance(command, list) and command and all(isinstance(c, str) for c in command):
        command = command[-1] if len(command) > 2 and command[1].startswith("-") else command[0]
    if not isinstance(command, str):
        return ""
    lexer = shlex.shlex(command[:2_000], posix=True, punctuation_chars=True)
    names: list[str] = []
    first = True  # the next word starts a command
    parent = ""
    try:
        for word in lexer:
            if word.startswith("<<"):
                break  # The text behind it is data.
            if set(word) <= set("();<>|&"):
                first, parent = not set(word) & set("<>"), ""
            elif first and not _ASSIGNMENT.match(word):
                name = re.split(r"[\\/]", word)[-1]
                if not _PROGRAM.fullmatch(name):
                    break
                names.append(name)
                first, parent = False, name if name in _SUBCOMMANDS else ""
            elif parent:
                if re.fullmatch(r"[a-z][a-z-]{1,20}", word):
                    names[-1] = f"{parent} {word}"
                parent = ""
    except ValueError:
        pass  # An open quote. The names before it are known.
    return ", ".join(dict.fromkeys(names[:6]))


def _label(call: _Call) -> str:
    """The name of a tool and what it worked on, without its arguments."""
    arguments = _arguments(call)
    target = ""
    if isinstance(arguments, Mapping):
        for key in ("file_path", "path", "notebook_path", "description"):
            if isinstance(arguments.get(key), str):
                target = arguments[key]
                break
        else:
            target = _programs(arguments.get("command", arguments.get("cmd")))
    elif isinstance(arguments, str):
        target = ", ".join(_PATCHED_FILE.findall(arguments)[:4])
    target = _line(target, _TARGET_CHARS)
    return f"{call.name} ({target})" if target else call.name


def _plan(calls: list[_Call]) -> tuple[list[str], list[str]]:
    """The open and the completed items of the last plan that the assistant made."""
    for call in reversed(calls):
        if call.name not in _PLANS:
            continue
        items, text = _PLANS[call.name]
        arguments = _arguments(call)
        listed = arguments.get(items) if isinstance(arguments, Mapping) else None
        if not isinstance(listed, list):
            continue
        open_items, completed = [], []
        for item in listed:
            if isinstance(item, Mapping) and isinstance(item.get(text), str):
                group = completed if item.get("status") == "completed" else open_items
                group.append(_line(item[text], 200))
        return open_items, completed
    return [], []


def _unique(texts: Iterator[str] | list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(text for text in texts if text))


def select_handoff_seed(body: Mapping[str, Any]) -> HandoffSeed:
    """Select the objective, the progress, the limits and the open work of *body*.

    Reads the ``messages`` of Anthropic Messages and OpenAI Chat, and the ``input`` of
    OpenAI Responses. Sends nothing, writes nothing, and leaves *body* as it is.
    """
    from tokenpak.proxy.reroute import _iter_file_paths

    found = _read(body)
    threads = _threads(found)
    start = max((n for n, thread in enumerate(threads) if thread.clear), default=0)
    choices = threads[start:]
    selected = len(choices) == 1 and choices[0].clear
    # A clear new task leaves the progress of the earlier ones behind.
    since = choices[0].replies[0].at if start else 0

    objective = redact_handoff_text(choices[0].replies[0].text) if selected else ""
    added = choices[-1].replies[1:] if choices else []
    # The latest one counts most, and the first one is the objective or a candidate.
    follow_ups = tuple(
        _shorten(redact_handoff_text(r.text), _FOLLOW_UP_CHARS) for r in added[-_MOST_FOLLOW_UPS:]
    )
    openers = [] if selected else [thread.replies[0].text for thread in choices]
    candidates = tuple(
        _shorten(redact_handoff_text(text), OBJECTIVE_CHARS) for text in openers[-_MOST_CANDIDATES:]
    )
    if selected:
        reason = "single_request" if not added else "request_with_additions"
    elif not choices:
        reason = "no_request"
    elif len(choices) > 1:
        reason = "several_requests"
    else:
        reason = "earlier_messages_missing" if found.hidden else "request_refers_to_something_else"

    replies = [reply for thread in choices for reply in thread.replies]
    constraints = [
        _line(sentence, 240)
        for reply in replies
        if _CONSTRAINT.search(reply.text)
        for sentence in _SENTENCE_END.split(redact_handoff_text(reply.text))
        if _CONSTRAINT.search(sentence)
    ]
    statements = [redact_handoff_text(text) for at, text in found.statements if at >= since][-3:]
    current = [call for call in found.calls if call.at >= since]
    open_items, completed = _plan(current)
    # An effect outlives its task, so the calls before the objective count here as well.
    uncertain = [
        f"{_label(call)}: "
        + ("the result is an error" if call.outcome == "error" else "no result is recorded")
        for call in found.calls
        if call.outcome != "recorded" and call.name not in _READ_ONLY and call.name not in _PLANS
    ]
    recorded = [
        _label(call)
        for call in current
        if call.outcome == "recorded" and call.name not in _READ_ONLY and call.name not in _PLANS
    ]
    texts = [objective, *candidates, *follow_ups, *statements, *recorded, *uncertain]
    return HandoffSeed(
        status="selected" if selected else "needs_selection",
        reason=reason,
        objective=_shorten(objective, OBJECTIVE_CHARS),
        objective_shortened=len(objective) > OBJECTIVE_CHARS,
        follow_ups=follow_ups,
        follow_ups_omitted=max(0, len(added) - _MOST_FOLLOW_UPS),
        candidates=candidates,
        candidates_omitted=max(0, len(openers) - _MOST_CANDIDATES),
        constraints=_unique(constraints)[-12:],
        reported_state=_unique(
            [
                _shorten(" ".join([s.strip() for s in t.splitlines() if s.strip()][:3]), 320)
                for t in statements
            ]
        ),
        recorded_steps=_unique([*(f"Plan: {item}" for item in completed), *recorded])[-20:],
        unfinished_work=_unique(open_items)[:20],
        uncertain_effects=_unique(uncertain),
        files=_unique([path for text in texts for path in _iter_file_paths(text)])[:20],
        attachments_omitted=sum(reply.attachments for reply in replies),
    )


def render_seed(
    seed: HandoffSeed, header: list[str], *, established: bool, limit: int, request_heading: str
) -> str:
    """The text for the fresh session, at most *limit* characters.

    When it is too long, whole entries go, the least important first. The objective and
    the uncertain effects stay longest. With *established*, the statements of the assistant
    are included. Only they stand under ``Recent established state:``, before the request,
    because the evidence check of a handoff reads them there.
    """
    if seed.status == "selected":
        request = _shorten(seed.objective, 1_000)
    elif seed.candidates:
        request = "Not selected. Ask the user which request to continue:"
        room = max(120, 1_000 // len(seed.candidates))
        for number, text in enumerate(seed.candidates, 1):
            request += f"\n{number}. {_shorten(text, room)}"
        if seed.candidates_omitted:
            request += f"\n({seed.candidates_omitted} earlier requests are not listed)"
    else:
        request = "Not selected. No request is visible. Ask the user what to continue."
    shown = "\n".join([request, *seed.follow_ups])
    closing = "\nEarlier approvals are not part of this handoff."
    if seed.attachments_omitted:
        closing = f"\nAttachments that are not included: {seed.attachments_omitted}." + closing

    follow_ups = [f"- {_shorten(text, 400)}" for text in reversed(seed.follow_ups)]
    # (place in the text, heading, entries), the most important first.
    sections: list[tuple[int, str, list[str]]] = [
        (
            5,
            "Uncertain tool effects (check before you repeat them):",
            [f"- {text}" for text in reversed(seed.uncertain_effects)],
        ),
        (2, "Follow-up requests, latest first:", follow_ups),
        (
            3,
            "Limits that the user set:",
            [f"- {text}" for text in seed.constraints if text not in shown],
        ),
        (4, "Unfinished work:", [f"- {text}" for text in seed.unfinished_work]),
        (
            0,
            "Statements of the assistant, not verified.\nRecent established state:",
            [f"- {text}" for text in reversed(seed.reported_state)] if established else [],
        ),
        (
            6,
            "Tool calls with a recorded result:",
            [f"- {text}" for text in reversed(seed.recorded_steps)],
        ),
    ]
    parts: dict[int, str] = {1: f"\n{request_heading}\n{request}", 7: closing}
    used = len("\n".join([*header, *parts.values()]))
    for place, heading, entries in sections:
        block = f"\n{heading}"
        kept = 0
        # Many open calls must not push out the latest request of the user.
        reserved = 80 + len(follow_ups[0]) if place == 5 and follow_ups else 0
        for entry in entries:
            # 30 characters stay free for the count of the entries that do not fit.
            if used + 1 + len(block) + 1 + len(entry) + 30 > limit - reserved:
                break
            block += f"\n{entry}"
            kept += 1
        if not kept and place != 5:
            continue
        if kept < len(entries):
            block += f"\n- {len(entries) - kept} more not listed"
        if entries:
            parts[place] = block
            used += 1 + len(block)
    return "\n".join([*header, *(parts[place] for place in sorted(parts))])


def replaces_seed(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Whether the handoff metadata *new* may replace *old* of the same session.

    A request that shows no task at all, such as a bare "yes", knows less than the
    handoff that an earlier request of the session left.
    """
    if new.get("objective_reason") != "no_request":
        return True
    if old.get("candidates"):
        return False
    task = old.get("next_task")
    return not isinstance(task, str) or is_control_reply(task)


__all__ = [
    "HandoffSeed",
    "is_control_reply",
    "redact_handoff_text",
    "render_seed",
    "replaces_seed",
    "select_handoff_seed",
]
