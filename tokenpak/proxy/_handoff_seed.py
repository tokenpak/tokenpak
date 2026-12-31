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
import unicodedata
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

# Replies that let the work go on or end it, beside the words that TokenPakGuard knows.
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
_GRANT = re.compile(
    r"\b(?:I (?:hereby |fully )?(?:approve|authori[sz]e|permit you|give you permission)"
    r"|you(?: have|'ve(?: got)?) (?:my |full )?(?:approval|permission|authori[sz]ation|go-ahead)"
    r"|(?:permission|approval) (?:is )?granted"
    r"|(?:puedes|te (?:permito|autorizo) a|tienes permiso (?:para|de))"
    r"(?: (?:borrar|eliminar|enviar|publicar|desplegar|modificar|editar))"
    r"|(?:tu peux|je t['’]autorise à|tu as (?:ma |l['’])?(?:permission|autorisation) (?:de|pour))"
    r"(?: (?:déployer|supprimer|modifier|publier|envoyer))"
    r"|(?:du darfst|ich erlaube dir|du hast (?:meine )?erlaubnis)"
    r"|(?:você pode|te autorizo a|tem permissão para)"
    r"(?: (?:fazer deploy|deletar|apagar|modificar|publicar|enviar))"
    r"|(?<!if )you(?: (?:may|can)|(?: are|['’]re) (?:now )?(?:allowed|authori[sz]ed) to)"
    r"(?! (?:not|no longer|never)\b))\b"
    r"|(?:デプロイ|削除|変更|送信|公開)して(?:いい|よい|も(?:いい|よい))"
    r"|(?:你可以|允许你|授权你)(?:部署|删除|修改|发送|发布)"
    r"|(?:배포|삭제|수정|전송|게시)해도\s*(?:됩니다|돼요|좋아요)",
    re.I,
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

# Only user turns can revise limits. A grant is never an instruction for a new
# session. A withdrawal invalidates older suggestions even across a task switch.
_WITHDRAWAL = re.compile(
    r"\b(?:(?:withdraw(?:n|ing)?|revok(?:e|ed|ing)|rescind(?:ed)?|retract)"
    r" (?:my |your |the )?(?:permission|approval|consent|authori[sz]ation)"
    r"|(?:permission|approval|consent|authori[sz]ation) [^;\n]{0,100}\b(?:withdrawn|revoked)"
    r"|scratch that|hold off|no longer (?:allowed|permitted|authori[sz]ed)"
    r"|(?:cancel|forget) (?:the|that) (?:deploy\w*|permission|approval)|no deploy\w* after all"
    r"|leave [^\n]{1,80} alone|you (?:may|can) not|you cannot|you must not"
    r"|(?:ya no|no) (?:borres|elimines|envíes|publiques|despliegues|modifiques|edites)"
    r"|(?:retiro|revoco|cancelo) (?:mi |el |la )?(?:permiso|autorización|aprobación)"
    r"|je retire (?:mon |ma |l['’])?(?:autorisation|permission|accord)"
    r"|annule(?:r)? le déploiement"
    r"|ne (?:déploie|supprime|modifie|publie|envoie) (?:pas|plus)"
    r"|ich ziehe (?:meine )?(?:erlaubnis|genehmigung|zustimmung) zurück"
    r"|widerrufe (?:meine )?(?:erlaubnis|genehmigung)"
    r"|brich das deployment ab"
    r"|bitte nicht mehr|nicht (?:mehr )?(?:deployen|löschen|ändern|veröffentlichen)"
    r"|(?:retiro|revogo|cancelo) (?:a )?(?:minha )?(?:permissão|autorização|aprovação)"
    r"|não (?:faça deploy|delete|apague|modifique|publique|envie)|cancele o deploy)\b"
    r"|(?:許可|承認|権限)を(?:取り消|撤回)"
    r"|(?:デプロイ|削除|変更|送信|公開)しないで"
    r"|(?:撤销|撤回|收回|取消)(?:部署|删除|修改)?(?:权限|授权|许可|批准|部署)"
    r"|(?:不要|切勿|禁止|别)(?:再)?(?:部署|删除|修改|发布|发送)"
    r"|(?:권한|승인|허가)을?\s*(?:철회|취소)"
    r"|(?:배포|삭제|수정|전송|게시)하지\s*마",
    re.I,
)
_DIRECT_RESTRICTION = re.compile(
    r"^(?:do not|don['’]?t|never"
    r"|no\s+(?:despliegues|borres|elimines|modifiques|edites|publiques|envíes|toques)"
    r"|nunca\s+|ne\s+\S{1,24}\s+(?:pas|plus|jamais)\b"
    r"|nicht\s+|niemals\s+|não\s+|不要|切勿|禁止)",
    re.I,
)
# Carry only the time boundary. Free text after it can contain another grant.
_GRANT_DEADLINE = re.compile(
    r"\buntil[ \t]+(?:(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?[ \t]?(?:am|pm)"
    r"|(?:[01]?[0-9]|2[0-3]):[0-5][0-9])\b(?:[ \t]+(?:today|tomorrow))?",
    re.I,
)
_REVISION = re.compile(r"^change of plan\b", re.I)
_EDIT_LIMIT = re.compile(r"(?:do not|don['’]?t|never) edit (\S+?)\.?", re.I)
_EDIT_LIFT = re.compile(r"you (?:can|may) (?:now )?edit (\S+?)(?: after all| now)?[.!]?", re.I)

_CONSTRAINT = re.compile(
    r"\b(?:must|never|do not|don'?t|only|without|avoid|at (?:most|least)|no (?:more|later) than"
    r"|make sure|ensure|preserve|keep|leave|should not|shouldn'?t|unless"
    r"|nunca|jamás|solo|solamente|únicamente|evita|asegúrate|sin\s+modificar"
    r"|no\s+(?:modifiques|cambies|toques|borres|elimines|uses|despliegues)"
    r"|ne\s+\S{1,24}\s+(?:pas|jamais|plus)|uniquement|seulement|sans\s+modifier|évite"
    r"|niemals|nie|nur\s+in|keine\s+daten|vermeide"
    r"|nicht\s+(?:ändern|löschen|berühren|verwenden|deployen)"
    r"|apenas|somente|não\s+(?:altere|modifique|apague|delete|toque|faça)|evite)\b"
    r"|(?:しないで|禁止|のみ|変更しない|削除しない|触らない)"
    r"|(?:不要|切勿|禁止|仅使用|只使用|不得|不能)"
    r"|(?:하지\s*마|금지|만\s*사용|절대)",
    re.I,
)
_LEADING_WRAPPERS = frozenset("\"'([{*_`“‘«「『《【")
_TRAILING_WRAPPERS = frozenset("!！~〜～….。\"'”’»」』》】)]}）*_`")
_CJK_QUESTION_END = re.compile(
    r"(?:吗|呢|么|嘛|ですか|ますか|でしょうか|かな|かしら"
    r"|(?:いい|よい|できる|できます)か"
    r"|나요|까요|니까|[가-힣](?:까|나|니|냐))$"
)
_CJK_QUESTION_MARKER = re.compile(r"(?:可不可以|能不能|行不行|是否)")
_POLITE_PREFIX = re.compile(
    r"^(?:(?:por favor|please|s['’]il vous pla[îi]t|s['’]il te pla[îi]t|bitte)\b"
    r"|お願(?:いします|い)|请|請|부탁)",
    re.I,
)
_POLITE_SUFFIX = re.compile(
    r"(?:(?:,\s*|\s+)(?:por favor|please|s['’]il vous pla[îi]t|s['’]il te pla[îi]t|bitte)"
    r"|てください|て下さい|ていただけますか|てもらえますか|お願いします|お願いいたします"
    r"|해\s*주세요|부탁드립니다|부탁해요|부탁합니다)$",
    re.I,
)
_REQUEST_PERMISSION_WORDING = re.compile(r"\bgo ahead (?:and|with)\b", re.I)
_PERMISSION_WORDING_NOTICE = "Permission wording appeared in a request. Ask before acting."
_WIN_BACKSLASH = re.compile(r"(?:[A-Za-z]:\\|\.\\|\.\.\\)")


def _strip_question_wrappers(text: str) -> tuple[str, str]:
    """Strip outer quotes, brackets, markdown emphasis, softeners, and trailing emoji in O(N)."""
    s = text.strip()
    start = 0
    while start < len(s) and (s[start].isspace() or s[start] in _LEADING_WRAPPERS):
        start += 1
    end = len(s)
    while end > start:
        ch = s[end - 1]
        if ch in ("?", "？", "؟"):
            break
        if (
            ch.isspace()
            or ch in _TRAILING_WRAPPERS
            or unicodedata.category(ch) in ("So", "Sk", "Cf", "Mn")
        ):
            end -= 1
        else:
            break
    return s[start:], s[start:end]


def _is_question(text: str) -> bool:
    """Whether *text* is phrased as a question rather than an affirmative permission grant."""
    head, tail = _strip_question_wrappers(text)
    if not tail:
        return False
    return (
        head.startswith("¿")
        or tail.endswith(("?", "？", "؟"))
        or bool(_CJK_QUESTION_END.search(tail[-32:]))
        or bool(_CJK_QUESTION_MARKER.search(tail))
    )


def _is_polite_request(text: str) -> bool:
    """Whether *text* carries an explicit polite request marker (prefix or suffix)."""
    head, tail = _strip_question_wrappers(text)
    if not tail:
        return False
    return bool(_POLITE_PREFIX.match(head)) or bool(_POLITE_SUFFIX.search(tail[-80:]))


def _is_grant(text: str) -> bool:
    """Whether *text* is an affirmative permission grant rather than an interrogative/polite request."""
    if _is_question(text) or _is_polite_request(text):
        return False
    return _GRANT.search(text) is not None


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|(?<=[。！？；])\s*|\n+|;\s*")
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
    candidates_shortened: bool = False
    constraints: tuple[str, ...] = ()
    constraints_omitted: int = 0
    constraints_shortened: bool = False
    reported_state: tuple[str, ...] = ()
    recorded_steps: tuple[str, ...] = ()
    unfinished_work: tuple[str, ...] = ()
    uncertain_effects: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    attachments_omitted: int = 0
    #: Why nothing is selected although no instruction changed. Empty after a change.
    to_confirm: tuple[str, ...] = ()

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
            "request_truncated": None,
            "follow_ups_omitted": self.follow_ups_omitted,
            "candidates": list(self.candidates),
            "candidates_omitted": self.candidates_omitted,
            "candidates_shortened": self.candidates_shortened,
            "constraints": list(self.constraints),
            "constraints_omitted": self.constraints_omitted,
            "constraints_shortened": self.constraints_shortened,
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
    # The words, files and identifiers of the first ``read`` requests.
    terms: tuple[set[str], set[str], set[str]] = field(
        default_factory=lambda: (set(), set(), set())
    )
    read: int = 0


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
    attachments: list[tuple[int, int]] = field(default_factory=list)
    hidden: bool = False  # the request does not hold its earlier messages


def redact_handoff_text(text: str) -> str:
    """Replace credentials and contact PII. Raises on scanner failure so nothing goes unchecked."""
    from tokenpak.security import DLPScanner

    return DLPScanner("redact").redact(text)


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
    if approval is not None and not _is_question(text) and not _is_polite_request(text):
        text = text[approval.end() :]
        approved = True
    else:
        approved = False
    text = text.strip()
    return ("" if is_control_reply(text) else text), approved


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


_UNCERTAIN_STATUSES = frozenset(
    {"failed", "incomplete", "error", "unknown", "timeout", "timed_out", "cancelled", "canceled"}
)
_IN_FLIGHT_STATUSES = frozenset({"in_progress", "pending", "queued", "running"})


def _read_item(at: int, item: Mapping[str, Any], calls: _Calls) -> None:
    """A tool call or result that is an item of its own in Responses input."""
    kind = str(item.get("type") or "")
    status = item.get("status")
    status_str = status.lower() if isinstance(status, str) else ""
    if kind.endswith("_output"):
        if status_str in _IN_FLIGHT_STATUSES:
            return
        failed = bool(item.get("error") or item.get("is_error")) or (
            status_str in _UNCERTAIN_STATUSES
        )
        calls.finish(item.get("call_id"), failed)
    elif kind.endswith("_call"):
        arguments = item.get("arguments", item.get("input", item.get("action")))
        key = item.get("call_id")
        call = calls.start(at, item.get("name") or kind, arguments, key)
        if not key:
            # The provider ran it, and its result is in the item.
            if item.get("error") or status_str in _UNCERTAIN_STATUSES:
                call.outcome = "error"
            elif status_str in _IN_FLIGHT_STATUSES:
                call.outcome = "none"
            elif status_str == "completed" or item.get("output") is not None:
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
            if attachments:
                found.attachments.append((at, attachments))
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
            status = message.get("status")
            status_str = status.lower() if isinstance(status, str) else ""
            if status_str not in _IN_FLIGHT_STATUSES:
                failed = bool(message.get("is_error") or message.get("error")) or (
                    status_str in _UNCERTAIN_STATUSES
                )
                calls.finish(message.get("tool_call_id"), failed)
        elif role == "function":
            status = message.get("status")
            status_str = status.lower() if isinstance(status, str) else ""
            if status_str not in _IN_FLIGHT_STATUSES:
                failed = bool(message.get("is_error") or message.get("error")) or (
                    status_str in _UNCERTAIN_STATUSES
                )
                calls.finish(f"function:{message.get('name')}", failed)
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
    # Read each request once: a long conversation has many of them.
    for earlier in thread.replies[thread.read :]:
        for known, new in zip(thread.terms, _extract_terms_and_files(earlier.text)):
            known |= new
    thread.read = len(thread.replies)
    old_words, old_files, old_identifiers = (
        known | new
        for known, new in zip(thread.terms, _extract_terms_and_files(statement[-4_000:]))
    )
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
    win_mode = _WIN_BACKSLASH.search(command[:2_000]) is not None
    lexer = shlex.shlex(command[:2_000], posix=not win_mode, punctuation_chars=True)
    if win_mode:
        lexer.wordchars += r":\/.-+@~="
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
                clean_word = word.strip("\"'") if win_mode else word
                name = re.split(r"[\\/]", clean_word)[-1]
                if not _PROGRAM.fullmatch(name):
                    break
                names.append(name)
                first, parent = False, name if name in _SUBCOMMANDS else ""
            elif parent:
                clean_word = word.strip("\"'") if win_mode else word
                if re.fullmatch(r"[a-z][a-z-]{1,20}", clean_word):
                    names[-1] = f"{parent} {clean_word}"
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


def _counted(texts: list[str]) -> tuple[str, ...]:
    """Preserve multiplicity for repeated identical unresolved tool calls."""
    counts: dict[str, int] = {}
    for text in texts:
        if text:
            counts[text] = counts.get(text, 0) + 1
    return tuple(f"{text} (×{count})" if count > 1 else text for text, count in counts.items())


def _shorten_with_flag(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + " [shortened]", True


def _change_notice(text: str) -> tuple[str, bool]:
    """Redact the whole sentence before clipping around a late correction."""
    safe = " ".join(redact_handoff_text(text).split())
    clipped_head = False
    marker = _WITHDRAWAL.search(safe)
    if marker and marker.start() > 120:
        safe = "[shortened] " + safe[marker.start() - 20 :]
        clipped_head = True
    short, clipped_tail = _shorten_with_flag(safe, 240)
    return short, clipped_head or clipped_tail


def _limit_notice(text: str) -> tuple[str, bool]:
    """Keep a late constraint visible when it sits far into one long sentence."""
    safe = " ".join(redact_handoff_text(text).split())
    clipped_head = False
    marker = _CONSTRAINT.search(safe)
    if marker and marker.start() > 120:
        safe = "[shortened] " + safe[marker.start() - 20 :]
        clipped_head = True
    short, clipped_tail = _shorten_with_flag(safe, 240)
    return short, clipped_head or clipped_tail


def _current_requests(found: _Conversation) -> tuple[list[str], list[str], int, set[str]]:
    """Separate changes of authority from requests before selecting or clipping text.

    Do not infer a new right from a later message. After a correction, old
    tasks and plans are unsafe suggestions. Keep the limits from earlier turns
    and ask about the current task. Only match a very narrow, explicit lift.
    """
    limits: dict[str, None] = {}
    edit_limits: dict[str, set[str]] = {}
    changes: list[str] = []
    shortened_items: set[str] = set()
    requests: list[_Reply] = []
    since = 0
    saw_grant = False
    for reply in found.replies:
        keep: list[str] = []
        changed = False
        for part in _SENTENCE_END.split(reply.text):
            text = part.strip()
            if not text:
                continue
            edit = _EDIT_LIMIT.fullmatch(text)
            if (
                _WITHDRAWAL.search(text)
                or _REVISION.match(text)
                or (
                    (saw_grant or requests)
                    and not keep
                    and not edit
                    and _DIRECT_RESTRICTION.match(text)
                )
            ):
                if keep and keep[-1].strip().lower() in {"stop.", "stop!"}:
                    text = keep[-1].strip() + " " + text
                if _is_grant(text):
                    changes.append("Conflicting permission statements. Ask before acting.")
                else:
                    notice, was_shortened = _change_notice(text)
                    changes.append(notice)
                    if was_shortened:
                        shortened_items.add(notice)
            elif _is_grant(text):
                saw_grant = True
                changed = True
                deadline = _GRANT_DEADLINE.search(text)
                if deadline:
                    changes.append(
                        f"Earlier time limit: {deadline[0]}. No permission transfers. Confirm scope and time."
                    )
                    keep.clear()
                    requests.clear()
                    since = reply.at
                    continue
                lift = _EDIT_LIFT.fullmatch(text)
                if not lift and "after all" not in text.lower():
                    continue
                target = lift[1] if lift else ""
                if target.lower() == "it" and len(edit_limits) == 1:
                    target = next(iter(edit_limits))
                if target in edit_limits:
                    for previous in edit_limits.pop(target):
                        limits.pop(previous)
                    changes.append(f"Edit limit lifted for {target}. Confirm before editing.")
                else:
                    changes.append("A limit may have changed. Confirm the applicable limits.")
            else:
                if (
                    _GRANT.search(text) is not None
                    or _REQUEST_PERMISSION_WORDING.search(text) is not None
                ):
                    limits[_PERMISSION_WORDING_NOTICE] = None
                if _CONSTRAINT.search(text):
                    limit, was_shortened = _limit_notice(text)
                    limits[limit] = None
                    if was_shortened:
                        shortened_items.add(limit)
                    if edit and not was_shortened:
                        normalized_text = " ".join(redact_handoff_text(text).split())
                        if limit == normalized_text:
                            edit_limits.setdefault(edit[1], set()).add(limit)
                keep.append(part)
                continue
            changed = True
            requests.clear()
            keep.clear()
            since = reply.at
        if keep:
            if changed:
                reply.text = " ".join(keep)
            requests.append(reply)
    found.replies = requests
    return list(limits), changes, since, shortened_items


def select_handoff_seed(body: Mapping[str, Any]) -> HandoffSeed:
    """Select the objective, the progress, the limits and the open work of *body*.

    Reads the ``messages`` of Anthropic Messages and OpenAI Chat, and the ``input`` of
    OpenAI Responses. Sends nothing, writes nothing, and leaves *body* as it is.
    """
    from tokenpak.proxy.reroute import _iter_file_paths

    found = _read(body)
    limits, changes, changed_at, shortened_items = _current_requests(found)
    changed = bool(changes)
    # The next client may have different private instructions. Do not export
    # them, or present an incomplete task as ready for execution.
    if (
        body.get("instructions")
        or body.get("system")
        or any(
            isinstance(message, Mapping)
            and message.get("role") in ("developer", "system")
            and message.get("content")
            for message in request_messages(body)
        )
    ):
        changes.append(
            "Private instructions omitted. Confirm applicable restrictions before acting."
        )
    if any(
        "@" in reply.text and redact_handoff_text(reply.text) != reply.text
        for reply in found.replies
    ):
        changes.append("Contact details may be redacted. Confirm the recipient before acting.")
    # Clients send a system prompt with each request: the text must not call that a change.
    to_confirm = () if changed else tuple(changes)
    threads = _threads(found)
    start = max((n for n, thread in enumerate(threads) if thread.clear), default=0)
    choices = threads[start:]
    selected = not changes and len(choices) == 1 and choices[0].clear
    # A clear new task leaves the progress of the earlier ones behind.
    since = max(changed_at, choices[0].replies[0].at if start else 0)

    objective = redact_handoff_text(choices[0].replies[0].text) if selected else ""
    added = choices[-1].replies[1:] if choices else []
    # The latest one counts most, and the first one is the objective or a candidate.
    follow_ups = tuple(
        _shorten(redact_handoff_text(r.text), _FOLLOW_UP_CHARS) for r in added[-_MOST_FOLLOW_UPS:]
    )
    openers = [] if selected else [thread.replies[0].text for thread in choices]
    redacted_openers = [redact_handoff_text(text) for text in openers[-_MOST_CANDIDATES:]]
    candidates = tuple(_shorten(text, OBJECTIVE_CHARS) for text in redacted_openers)
    candidates_shortened = any(len(text) > OBJECTIVE_CHARS for text in redacted_openers)
    if changes:
        reason = "instructions_changed"
    elif selected:
        reason = "single_request" if not added else "request_with_additions"
    elif not choices:
        reason = "no_request"
    elif len(choices) > 1:
        reason = "several_requests"
    else:
        reason = "earlier_messages_missing" if found.hidden else "request_refers_to_something_else"

    # Keep the most recent change ahead of ordinary limits, even when the
    # conversation has outgrown the handoff, and explicitly account for any
    # omitted or shortened restrictions.
    all_constraints = _unique([*reversed(changes), *limits])
    constraints = all_constraints[:12]
    constraints_omitted = max(0, len(all_constraints) - len(constraints))
    constraints_shortened = any(item in shortened_items for item in constraints)
    # Even a later assistant reply or proposed plan can quote an obsolete
    # instruction. Keep actual tool outcomes, never resubmit those proposals.
    statements = (
        []
        if changes
        else [redact_handoff_text(text) for at, text in found.statements if at >= since][-3:]
    )
    current = [call for call in found.calls if call.at >= since]
    open_items, completed = ([], []) if changes else _plan(current)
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
        candidates_shortened=candidates_shortened,
        constraints=constraints,
        constraints_omitted=constraints_omitted,
        constraints_shortened=constraints_shortened,
        reported_state=_unique(
            [
                _shorten(" ".join([s.strip() for s in t.splitlines() if s.strip()][:3]), 320)
                for t in statements
            ]
        ),
        recorded_steps=_unique([*(f"Plan: {item}" for item in completed), *recorded])[-20:],
        unfinished_work=_unique(open_items)[:20],
        uncertain_effects=_counted(uncertain),
        files=_unique([path for text in texts for path in _iter_file_paths(text)])[:20],
        attachments_omitted=sum(count for at, count in found.attachments if at >= since),
        to_confirm=to_confirm,
    )


def _render_seed_with_stats(
    seed: HandoffSeed, header: list[str], *, established: bool, limit: int, request_heading: str
) -> tuple[str, int, int, bool]:
    """Render *seed* strictly within *limit* characters using safety-first priority.

    Priority order:
    1. Mandatory framing: ``header[0]``, safety prefix (for ``instructions_changed``),
       user request, mandatory closing, and minimum safety notices for constraints
       (section 3) and uncertain tool effects (section 5).
    2. Optional non-safety header lines (``header[1:]``, e.g. savings/file stats)
       are trimmed BEFORE compacting framing or shortening the user request.
    3. If combined safety flags still exceed *limit*, mandatory framing switches to
       compact wording (keeping ``Earlier approvals are not part of this handoff.``
       verbatim). If even the compact mandatory frame exceeds *limit*, raises
       ``ValueError`` explicitly rather than silently exceeding *limit*.
    4. Safety sections (constraints, uncertain tool effects) fill remaining budget
       BEFORE optional sections (follow-ups, unfinished work, assistant state,
       recorded steps), which never overflow *limit*.

    Returns ``(rendered_text, rendered_constraints_omitted, rendered_follow_ups_omitted, request_truncated)``.
    """
    safety_prefix = (
        "Instructions changed. Ask the user to confirm the current task and limits.\n"
        if seed.reason == "instructions_changed" and not seed.to_confirm
        else "".join(f"{notice}\n" for notice in seed.to_confirm)
    )
    active_heading = request_heading
    objective_shortened_at_render = False
    candidate_shortened_at_render = False
    if seed.status == "selected":
        request_body = _shorten(seed.objective, 1_000)
        if len(seed.objective) > 1_000:
            objective_shortened_at_render = True
    elif seed.candidates:
        request_body = "Not selected. Ask the user which request to continue:"
        room = max(120, 1_000 // len(seed.candidates))
        for number, text in enumerate(seed.candidates, 1):
            if len(text) > room:
                candidate_shortened_at_render = True
            request_body += f"\n{number}. {_shorten(text, room)}"
        if seed.candidates_omitted:
            request_body += f"\n({seed.candidates_omitted} earlier requests are not listed)"
    else:
        request_body = "Not selected. No request is visible. Ask the user what to continue."

    base_closing = "\nEarlier approvals are not part of this handoff."
    closing = (
        f"\nAttachments that are not included: {seed.attachments_omitted}." + base_closing
        if seed.attachments_omitted
        else base_closing
    )

    mandatory_header = list(header[:1])
    optional_header = list(header[1:])

    has_constraints = bool(seed.constraints or seed.constraints_omitted)
    has_uncertain = bool(seed.uncertain_effects)
    max_s3_omitted = len(seed.constraints) + seed.constraints_omitted
    min_s3_block = f"\nLimits: {max_s3_omitted} more not listed" if has_constraints else ""
    min_s5_label = "Uncertain tool effects"
    min_s5_block = (
        f"\n{min_s5_label}: {len(seed.uncertain_effects)} more not listed" if has_uncertain else ""
    )
    min_s3_reserve = (1 + len(min_s3_block)) if min_s3_block else 0
    min_s5_reserve = (1 + len(min_s5_block)) if min_s5_block else 0

    def _frame_len(
        mand_hdr: list[str],
        opt_hdr: list[str],
        heading_s: str,
        pref_s: str,
        req_body: str,
        close_s: str,
    ) -> int:
        part1 = f"\n{heading_s}\n{pref_s}{req_body}"
        return len("\n".join([*mand_hdr, *opt_hdr, part1, close_s]))

    # Step 1: Drop optional non-safety header lines (stats/files) before touching the request.
    while optional_header and (
        _frame_len(
            mandatory_header, optional_header, active_heading, safety_prefix, request_body, closing
        )
        + min_s3_reserve
        + min_s5_reserve
        > limit
    ):
        optional_header.pop()

    # Step 2: If mandatory framing + minimum safety notices still exceed *limit*, compact
    # mandatory labels (preserving mandatory closing verbatim) BEFORE shortening request_body.
    if (
        _frame_len(
            mandatory_header, optional_header, active_heading, safety_prefix, request_body, closing
        )
        + min_s3_reserve
        + min_s5_reserve
        > limit
    ):
        if mandatory_header and len(mandatory_header[0]) > 13:
            mandatory_header = ["# TIP Handoff"]
        if len(active_heading) > 5:
            active_heading = "Task:"
        if safety_prefix:
            safety_prefix = (
                "Confirm restrictions and recipients before acting.\n"
                if seed.to_confirm
                else "Instructions changed; confirm task & limits.\n"
            )
        if seed.attachments_omitted:
            closing = f"\nAttachments omitted: {seed.attachments_omitted}." + base_closing
        if has_uncertain:
            min_s5_label = "Uncertain effects"
            min_s5_block = f"\n{min_s5_label}: {len(seed.uncertain_effects)} more not listed"
            min_s5_reserve = 1 + len(min_s5_block)

    fixed_without_body = (
        _frame_len(mandatory_header, optional_header, active_heading, safety_prefix, "", closing)
        + min_s3_reserve
        + min_s5_reserve
    )
    if fixed_without_body > limit:
        raise ValueError(
            f"limit={limit} is too small for mandatory handoff framing (minimum {fixed_without_body})"
        )

    # Step 3: If request_body still exceeds remaining budget, shorten it explicitly and set flag.
    body_tightened = False
    avail_body = limit - fixed_without_body
    if avail_body < len(request_body):
        body_tightened = True
        if avail_body >= 16:
            request_body = _shorten(request_body, avail_body - 12)
            if len(request_body) > avail_body:
                request_body = request_body[: max(0, avail_body - 12)].rstrip() + " [shortened]"
        elif avail_body >= 11:
            request_body = "[shortened]"
        else:
            request_body = request_body[:avail_body].rstrip()

    request = safety_prefix + request_body
    rendered_header = [*mandatory_header, *optional_header]
    follow_ups = [f"- {_shorten(text, 400)}" for text in reversed(seed.follow_ups)]
    follow_up_shortened_at_render = any(len(text) > 400 for text in seed.follow_ups)
    # Deduplicate limits strictly against the rendered request text in parts[1].
    shown = request
    # (place in the text, heading, entries), safety-critical first.
    sections: list[tuple[int, str, list[str]]] = [
        (
            3,
            "Limits and changes from the user:",
            [f"- {text}" for text in seed.constraints if text not in shown],
        ),
        (
            5,
            "Uncertain tool effects (check before you repeat them):",
            [f"- {text}" for text in reversed(seed.uncertain_effects)],
        ),
        (2, "Follow-up requests, latest first:", follow_ups),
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
    parts: dict[int, str] = {1: f"\n{active_heading}\n{request}", 7: closing}
    used = len("\n".join([*rendered_header, *parts.values()]))
    rendered_constraints_omitted = 0
    rendered_follow_ups_omitted = 0
    for place, heading, entries in sections:
        extra_omitted = seed.constraints_omitted if place == 3 else 0
        if not entries and not extra_omitted:
            continue
        if place == 3:
            reserved = min_s5_reserve
        elif place == 5 and follow_ups:
            fu_all = 68 + sum(1 + len(entry) for entry in follow_ups)
            fu_one = 80 + len(follow_ups[0])
            if fu_all <= 450 and (limit - used - fu_all >= max(min_s5_reserve, 160)):
                reserved = fu_all
            elif limit - used - fu_one >= min_s5_reserve:
                reserved = fu_one
            else:
                reserved = 0
        else:
            reserved = 0

        block = f"\n{heading}"
        kept = 0
        for entry in entries:
            if used + 1 + len(block) + 1 + len(entry) + 30 > limit - reserved:
                break
            block += f"\n{entry}"
            kept += 1
        dropped_here = len(entries) - kept
        total_omitted = dropped_here + extra_omitted
        if total_omitted > 0:
            block += f"\n- {total_omitted} more not listed"

        if place in (3, 5):
            section_budget = limit - (min_s5_reserve if place == 3 else 0)
            if used + 1 + len(block) > section_budget:
                kept = 0
                dropped_here = len(entries)
                total_omitted = dropped_here + extra_omitted
                short_label = "Limits" if place == 3 else min_s5_label
                block = f"\n{short_label}: {total_omitted} more not listed"
            if place == 3:
                rendered_constraints_omitted = dropped_here
            parts[place] = block
            used += 1 + len(block)
        else:
            if used + 1 + len(block) > limit:
                if place == 2:
                    rendered_follow_ups_omitted = len(entries)
                continue
            if place == 2:
                rendered_follow_ups_omitted = dropped_here
            parts[place] = block
            used += 1 + len(block)

    rendered = "\n".join([*rendered_header, *(parts[place] for place in sorted(parts))])
    request_truncated = bool(
        objective_shortened_at_render
        or candidate_shortened_at_render
        or body_tightened
        or seed.candidates_shortened
        or seed.candidates_omitted > 0
        or any("[shortened]" in c for c in seed.candidates)
        or (
            seed.status == "selected"
            and (
                seed.objective_shortened
                or seed.follow_ups_omitted > 0
                or follow_up_shortened_at_render
                or rendered_follow_ups_omitted > 0
                or "[shortened]" in seed.next_task
            )
        )
    )
    return rendered, rendered_constraints_omitted, rendered_follow_ups_omitted, request_truncated


def render_seed(
    seed: HandoffSeed, header: list[str], *, established: bool, limit: int, request_heading: str
) -> str:
    """The text for the fresh session, strictly at most *limit* characters.

    Raises ``ValueError`` if *limit* is smaller than the mandatory safety framing.
    When it is too long, optional sections and optional header lines go first. The
    objective, constraints, and uncertain effects stay longest. With *established*,
    the statements of the assistant are included. Only they stand under
    ``Recent established state:``, before the request, because the evidence check of
    a handoff reads them there.
    """
    rendered, _, _, _ = _render_seed_with_stats(
        seed, header, established=established, limit=limit, request_heading=request_heading
    )
    return rendered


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
