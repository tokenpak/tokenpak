# SPDX-License-Identifier: Apache-2.0
"""Collect what a fresh session needs to continue the work of a request.

``select_handoff_seed`` is the one place that decides this. A preview and a handoff
file that TokenPak writes by itself use the same result.

It reads the text that the user typed, the statements of the assistant, and which tool
calls have a recorded result. It never copies reasoning, tool output or tool arguments,
apart from the file, the plan items or the program names that a call has.

No request is ever named as the current task: only the user knows whether it is finished,
stopped or replaced. The seed lists the requests, and the user chooses. What a sentence
means is read only for the list, the limits and the notices.
"""

from __future__ import annotations

import json
import re
import shlex
import unicodedata
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tokenpak.proxy._request_text import request_messages
from tokenpak.proxy.tokenpak_guard._gemini import CACHE, LEFT_OUT
from tokenpak.proxy.tokenpak_guard.intent import _NEGATIVE, _POSITIVE, _normalize

#: Longest request in the handoff metadata.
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
    "|user_instructions|turn_aborted|bash-stdout|bash-stderr|user_shell_command"
)
# A shell command that the user ran in Claude Code (``!``) or Codex, and its output.
_SHELL_TAGS = ("bash-input", "bash-stdout", "bash-stderr", "user_shell_command")
_SHELL_START = tuple(f"<{tag}>" for tag in _SHELL_TAGS)
_SHELL_END = tuple(f"</{tag}>" for tag in _SHELL_TAGS)
_CLIENT_TAG = re.compile(rf"<({_CLIENT_TAGS})\b[^<>]*>", re.I)
_PROJECT_RULES = re.compile(r"\s*# AGENTS\.md instructions[^\n]*(?:\n\s*)?<(INSTRUCTIONS)>", re.I)
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]\n]{0,40}\]", re.I)
# Claude Code puts words of its own around what the user types at a refused tool call, and
# around a message that the user sends while the agent works. The exact text counts here.
_REFUSED_CALL = "The user doesn't want to proceed with this tool use."
_REFUSED_WITH_WORDS = (
    f"{_REFUSED_CALL} The tool use was rejected (eg. if it was a file edit, the new_string was"
    " NOT written to the file). To tell you how to proceed, the user said:\n"
)
_REFUSAL_WORDS = "[Tool call refused by user] "
_SENT_DURING_WORK = "The user sent a new message while you were working:\n"
_SENT_DURING_WORK_END = (
    "\n\nThis is how Claude Code surfaces messages the user sends mid-turn \u2014 within the"
    " running turn, often alongside the next tool result, rather than as a separate conversation"
    " turn. Address the message above as you continue this turn."
)
# In any other place these texts are a quotation, for example from a log.
_CLIENT_TEXT = re.compile(
    "|".join(re.escape(t.strip()) for t in (_REFUSED_CALL, _REFUSAL_WORDS, _SENT_DURING_WORK))
)
_COMMAND = re.compile(r"<command-name>\s{0,20}(/?[\w:.-]{1,200})\s{0,20}</command-name>", re.I)
_COMMAND_ARGS = re.compile(r"<command-args>", re.I)
_OTHER_TAG = re.compile(r"<(?!command-)([\w-]{1,80})>[^<]*</\1>", re.I)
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
_LEADING_DIRECTIVES = re.compile(r"\s*(?:\[(?:TPK|TIP):[^\]]*\]\s*)+", re.I)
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
_GO_ON = _CONTROL - _NEGATIVE
_MOST_CONTROL_WORDS = 12

# The approval in front of a request: "Yes, ..." or "go ahead and ...".
_LEADING_APPROVAL = re.compile(
    r"\s*(?:(?:yes|yeah|yep|yup|ok|okay|sure|approved|confirmed|alright|all right|go ahead)"
    r"\s*(?:[,.!;]|\s[-\u2013\u2014])\s+|go ahead (?:and|with)\s+)+",
    re.I,
)
_GRANT_STRONG = (
    r"\b(?:I (?:hereby |fully )?(?:approve|authori[sz]e|permit you|give you permission)"
    r"|you(?: have|['’]ve(?: got)?) (?:my |full )?(?:approval|permission|authori[sz]ation|go-ahead)"
    r"|(?:permission|approval) (?:is )?granted)\b"
)
_YOU_MAY = (
    r"\b(?<!if )you(?: (?:may|can)|(?: are|['’]re) (?:now )?(?:allowed|authori[sz]ed) to)"
    r"(?! (?:not|no longer|never)\b)\b"
)
# In these languages the same words are a request or a question as well.
_GRANT_OTHER = (
    r"\b(?:(?:puedes|te (?:permito|autorizo) a|tienes permiso (?:para|de))"
    r"(?: (?:borrar|eliminar|enviar|publicar|desplegar|modificar|editar))"
    r"|(?:tu peux|je t['’]autorise à|tu as (?:ma |l['’])?(?:permission|autorisation) (?:de|pour))"
    r"(?: (?:déployer|supprimer|modifier|publier|envoyer))"
    r"|(?:du darfst|ich erlaube dir|du hast (?:meine )?erlaubnis)"
    r"|(?:você pode|te autorizo a|tem permissão para)"
    r"(?: (?:fazer deploy|deletar|apagar|modificar|publicar|enviar)))\b"
    r"|(?:デプロイ|削除|変更|送信|公開)して(?:いい|よい|も(?:いい|よい))"
    r"|(?:你可以|允许你|授权你)(?:部署|删除|修改|发送|发布)"
    r"|(?:배포|삭제|수정|전송|게시)해도\s*(?:됩니다|돼요|좋아요)"
)
_GRANT = re.compile(f"{_GRANT_STRONG}|{_YOU_MAY}|{_GRANT_OTHER}", re.I)
# A sign that ends a clause. A closing bracket belongs to the words in front of it.
_BREAK = (
    r"(?:[,，、:：;(（\[{|>\u2013\u2014\u2022\u00b7\u2026\u2192]|\.{3}|(?<=\w)--(?=\w)|(?<=[)）\]])\s"
    r"|\s(?:[-=]>|[-/+&=~*]{1,3}|\(?(?:\d{1,2}|[a-h])\))\s)"
)
# The rest of a clause, up to a break or to words that start another one.
_REST = (
    rf"(?:(?!{_BREAK}|\b(?:but|so|then|and (?:i|you|we|it|they|the|this|that|there|also|please|do"
    r"|don['’]?t|never))\b)[^\n])"
)
# Words that start a clause without a sign: "you can deploy because nothing else is open".
_SUBCLAUSE = (
    r"\b(?:because|since|as|if|when|while|once|until|before|after|unless|(?:al)?though|which|who"
    r"|that)\b"
)
# With these words in its clause, "you can" only limits the work or gives a hint: "you can only
# edit src/", "you may use nothing but pytest", "you can find it in docs/", "do it when you can".
# A limit in a later clause does not take the permission back: "you can deploy, but only to
# staging". One at the end does: "you may change docs, but nothing else".
_GRANT_MODAL = (
    r"\b(?=you)"
    + "".join(rf"(?<!\b{word} )" for word in "when whenever as how what where whether".split())
    + _YOU_MAY
    + r"(?! (?:also )?(?:need|want|have to|find|see|tell|notice|expect|assume|imagine|guess)\b)"
    rf"(?!(?:(?!{_SUBCLAUSE}){_REST}){{0,80}}?\b"
    r"(?:(?<!-)(?<!\bthe )only|nothing (?:but|else)|nowhere else|no other|except"
    r"|not(?: \S{1,20}){0,3} outside)\b)"
    r"(?![^\n]{0,200}?(?:[,\u2013\u2014-]\s?(?:(?:but|and)\s)?|\s(?:but|and)\s)"
    r"(?:nothing (?:else|more)|nowhere else|no others?)\W{0,9}$)"
)
_GIVES = re.compile(f"{_GRANT_STRONG}|{_GRANT_MODAL}|{_GRANT_OTHER}", re.I)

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
_POLITE_WORDS = (
    r"(?:please|kindly|(?:could|can|would|will) you|por favor|bitte|s['’]il (?:vous|te) pla[îi]t)\b"
)
_POLITE_PREFIX = re.compile(
    rf"^(?:{_POLITE_WORDS}"
    r"|お願(?:いします|い)|请|請|부탁)",
    re.I,
)
_POLITE_SUFFIX = re.compile(
    # No run of white space here: a search would read it again from each of its places.
    r"(?:(?<=[\s,])(?:por favor|please|s['’]il vous pla[îi]t|s['’]il te pla[îi]t|bitte)"
    r"|てください|て下さい|ていただけますか|てもらえますか|お願いします|お願いいたします"
    r"|해\s*주세요|부탁드립니다|부탁해요|부탁합니다)$",
    re.I,
)
# Words behind the start of a sentence.
_JOINED = re.compile(r"[,，、]|\b(?:but|pero|mais|aber|mas)\b", re.I)
_REQUEST_PERMISSION_WORDING = re.compile(r"\bgo ahead (?:and|with)\b", re.I)
_PERMISSION_WORDING_NOTICE = "Permission wording appeared in a request. Ask before acting."
_LEFT_OUT_NOTICE = (
    "Some words of the user are not listed, such as yes, no, stop or a permission."
    " Ask before you continue."
)
_DENIED_NOTICE = "The user did not approve a tool call. Ask before acting."
_NOTICES = frozenset({_PERMISSION_WORDING_NOTICE, _LEFT_OUT_NOTICE, _DENIED_NOTICE})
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


def _without_polite_end(text: str) -> str:
    text = text.rstrip(" .!。！")
    end = _POLITE_SUFFIX.search(text, max(0, len(text) - 80))
    return text[: end.start()].rstrip(" ,") if end else text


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


_ACTIONS = r"(?:deploy|releas|merg|push|publi|delet|remov|install)\w*"
# More words that give a permission when a clause starts with them.
_GRANT_CLAUSE = (
    r"\b(?:I (?:(?:hereby|fully|also|now|do) ){0,2}(?:(?:permit|consent)(?! no)"
    rf"|allow (?:you|it|this|that|(?:the |an? )?{_ACTIONS}|\w{{1,40}}ing)"
    r"|agree (?:to|(?:that )?you(?! (?:should|need|are right|were))"
    rf"|with (?:the |an? |your )?{_ACTIONS}))\b"
    rf"|my permission to\b(?!{_REST}{{0,100}}?\b(?:missing|withdrawn|revoked|denied|refused|not?|never"
    r"|needs?|required?|must|should)\b)"
    rf"|(?:my )?permission to\b(?={_REST}{{1,80}}? is (?:now )?(?:yours|given|granted|there|okay|ok|fine)\b)"
    rf"|\Apermission to\b(?!{_REST}{{0,100}}?\b(?:is|are|was|were|withdrawn|revoked|denied|refused|not?"
    r"|never|has|have|needs?|requires?|must|should|can|may)\b)"
    r"|\Aapproved(?=\s*(?:$|[.,:!)\u2013\u2014-]|(?:to|for)\b))"
    # "[allow=15m] Approved: yes" only copies an approval, and stays complete.
    rf"|(?<!\] )approved(?=\s*(?::|(?:to|for) (?:the |an? )?{_ACTIONS}))"
    rf"|(?P<done>(?:the |an? |your |my )?(?:it|this|that|everything|staging|production|{_ACTIONS})"
    r"(?: (?:to|of|on|in|for)(?: [\w./-]{1,40}){1,2})?(?: is| are|['’]s) (?:now )?"
    r"approved\b(?! by (?!me\b))))"
)
_PERMISSION_WORDS = re.compile(
    rf"{_GRANT.pattern}|\bI [\w ]{{0,20}}(?:allow|agree|permit|consent)\b"
    r"|\b(?:permission to|approved|go ahead)\b",
    re.I,
)
# One of these forms anywhere in a listed text.
_NAMES_PERMISSION = re.compile(
    rf"{_GRANT.pattern}|{_GRANT_CLAUSE.replace('?P<done>', '?:')}|\bapproved:|\bgo ahead (?:and|with)\b",
    re.I,
)
_ASKS_POLITELY = re.compile(rf"\b{_POLITE_WORDS}(?=,?\s+\w)", re.I)
# What people and clients put before a line: "- ", "2) ", "(a) ", "[x] ", "> ", "**", an emoji,
# "[Sam T] ", a name, or several of them. Not "(you can deploy)" and not "[please draw it]".
_MARKS = re.compile(
    rf"(?:{re.escape(_REFUSAL_WORDS)}|</?[a-z]\w{{0,20}}(?:\s[^<>\n]{{0,60}})?/?>|@[\w./\\-]{{1,60}}"
    rf"|\[(?!(?:you|i|we|my|approved|permission)\b|{_POLITE_WORDS})[\w:.,/ +-]{{0,24}}\](?=\W{{0,9}}\w)"
    r"|[\[(（](?!approved)[\w:.+-]{0,12}[\])）]|[^\w¿]|_|\d{1,4}[a-z]?\b"
    r"|(?:[a-z]|[ivx]{2,5})(?=[*_]{0,3}[.):\]}）])|[\u2150-\u218f\u2460-\u24ff\u2776-\u2793]"
    r"|(?:step|item|point|todo|note|p\.?s|n\.?b)\b(?=\.?\s?(?:\d|[.):\]])))*",
    re.I,
)
# The start of a clause: the start of the sentence, or what joins two clauses.
_CLAUSE_START = (
    rf"(?:^|(?:{_BREAK}|{re.escape(_REFUSAL_WORDS)}"
    r"|\b(?:and|but|then|yet|plus|note|know|remember|(?:so|because|since)(?! (?:that )?you can\b)"
    r"|pero|y|mais|et|aber|und|mas|e)\s|但是?|不过|而且)"
    r"(?:[\s,*_|>\u2013\u2014\u2022-]"
    r"|(?:and|but|then|now|also|so(?! (?:that )?you can\b)|yes|okay|ok|however|that"
    r"|well|sure|hey|hi|hello|fyi|btw|by the way|anyway|actually|again|finally|first|next"
    r"|therefore|good|great|fine|right|alright|yeah|yep|no|pero|y|mais|et|aber|und|mas|e)\b){0,5})"
)
# "once the tests pass you can deploy".
_CONDITION = r"(?:(?:when|once|if|after|as soon as)\s[^,;]{1,60}?\s)?"
# In Japanese or Korean the object stands before the verb.
_OBJECT = r"(?:[^\x00-\x7f，、][^\x00-\x1f!-~，、]{0,39}?)?"
# A question behind a permission: "I approve the deploy, how long will it take?"
_ASKS = (
    r"(?:how|what|why|who|where|when)(?:['’]s| (?:is|are|was|were|do|does|did|has|have|can|could|will"
    r"|would|should|long|many|much|about))\b|¿"
)
# These words start a question only in a sentence with a question mark.
_ASKS_WITH_MARK = (
    r"(?:how|what|why|who|whose|which|where|any|is|are|am|was|were|does|did|do(?! not)|has|have|had"
    r"|will|would|can|could|should|shall|must|(?:isn|aren|doesn|didn|won|can|couldn|shouldn)['’]t"
    r"|may (?:i|we))(?! you (?:can|may)\b)\b(?=\s\w)"
)
# A limit behind a permission: "you may deploy, but do not touch production".
_FORBIDS = (
    r"(?:do not|don['’]?t|never)(?= (?!(?:hesitate|worry|wait|ask|bother|mind|hold|be|need|have|to"
    r"|on|in|for|at|after|before|until|with)\b)\w)"
)
# Each clause that asks for something or gives a permission:
# "please leave production alone, but you may deploy to staging".
_CLAUSE = re.compile(
    rf"{_CLAUSE_START}(?:(?P<asks>{_ASKS}|{_FORBIDS}"
    rf"|{_POLITE_WORDS}(?=,?\s+\w)|now(?= (?!you|that|i|it|the|we)\w))"
    rf"|{_CONDITION}(?:{_GRANT_STRONG}"
    rf"|(?P<can_ask>{_GRANT_MODAL}|(?P<order>go ahead\b|{_OBJECT}(?:{_GRANT_OTHER}))))"
    rf"|{_GRANT_CLAUSE}|(?P<question>{_ASKS_WITH_MARK}))",
    re.I,
)
_QUESTION = re.compile(f"{_ASKS}|{_ASKS_WITH_MARK}", re.I)
# "Everything is approved, ship it": the comma ends this permission.
_NEXT_REQUEST = re.compile(
    r"[,，]\s+(?!(?:but|and|or|only|just|not|to|on|in|for|with|by|as|so|if|when|once|after|before"
    r"|until|unless|since|because)\b)",
    re.I,
)
_BY_USER = re.compile(r"\bI\s", re.I)
# "... , ok?" behind a permission.
_TAG = re.compile(rf"{_BREAK}|\b(?:and|but|so|then|also)\b", re.I)
# White space, and the signs around bold words or code.
_GAP = re.compile(r"\s+|(?<![^\W_])[_*~`]{1,3}(?=\S)|(?<=\S)[_*~`]{1,3}(?![^\W_])")
_GO_AHEAD = re.compile(rf"({_CLAUSE_START}{_CONDITION})go ahead (?:and|with)\s+", re.I)
_CONDITIONAL = re.compile(
    r"\b(?:when(?! (?:is|are|was|were|do|does|did|will|would|can|could|should)\b)|once|until|till|if"
    r"|after|before|whether|unless|which)\b(?! you (?:can|may)\b)",
    re.I,
)
# How a sentence starts that tells something and asks for nothing: "The tests pass, you may ...".
_STATEMENT = re.compile(
    r"\W*(?:actually|well|wait|oh|hey|hi|hello|sorry|fyi|btw|by the way|anyway|as|in|on|at|if|when"
    r"|once|since|because|after|before|until|for|from|given|with|now that|while|although|though"
    r"|good|great|nice|cool|awesome|excellent|perfect|thanks?|looks?|sounds?|seems|the|an?|my|your"
    r"|our|it|it['’]s|that|that['’]s|this|these|those|there|here|all|everything|i|i['’]m|i['’]ve|we"
    r"|you|they|yes|ok|okay|sure|fine|right|maybe|perhaps|done|finished)\b",
    re.I,
)


def _without_marks(text: str) -> str:
    marks = _MARKS.match(text)
    return text[marks.end() :] if marks else text


def _plain(text: str) -> str:
    """*text* with one space for each gap: "you  have **my permission**"."""
    if any(sign in text for sign in "_*~`"):
        text = _GAP.sub(" ", text)
    return " ".join(text.split())


def _places(text: str) -> list[tuple[int, int]]:
    """Where each word of ``_plain(text)`` starts there, and where it starts in *text*."""
    places: list[tuple[int, int]] = []
    at = size = 0
    for start, end in (*(gap.span() for gap in _GAP.finditer(text)), (len(text), len(text))):
        if start > at:
            places.append((size, at))
            size += start - at + 1
        at = end
    return places


def _drop_marks(kept: list[str]) -> None:
    """Take the mark of a permission off the end: "2." in front of "I allow you to deploy"."""
    while kept and len(kept[-1]) <= 40 and not _without_marks(kept[-1]):
        kept.pop()


def _is_request(part: str) -> bool:
    """Whether the words beside a permission can ask for something, or hold a limit."""
    if _GIVES.search(_plain(part)) or not _CLIENT_TEXT.sub("", part).strip():
        return False
    if _CONSTRAINT.search(part) or _QUESTION.match(part):
        return True
    return len(part.split()) > 1 and not _STATEMENT.match(part) and not is_control_reply(part)


def _asked_beside_grant(
    text: str, *, courteous: bool = False, joined: bool = False
) -> list[str] | None:
    """What the sentence *text* asks for beside a permission. ``None``: it gives no permission.

    The list is empty for a permission alone. A polite word or a question mark makes a request
    of its own clause, and not of a permission in the same sentence. The words behind a
    permission can belong to it, so only a polite clause, a question or a limit ends it.
    *courteous*: the message asks for something politely. *joined*: only a semicolon stands in
    front of *text*, so its question mark can belong to the words before.
    """
    if _PERMISSION_WORDS.search(_plain(text)) is None:
        return None
    typed, text = text, _without_marks(text)
    marks = typed[: len(typed) - len(text)]
    words, places = _plain(text), _places(text)

    here = 0  # The word that ``typed_at`` found last. The clauses come in their order.

    def typed_at(place: int) -> int:
        """Where the sign at *place* of *words* stands in *text*."""
        nonlocal here
        while here and places[here][0] > place:
            here -= 1
        while here + 1 < len(places) and places[here + 1][0] <= place:
            here += 1
        first, at = places[here]
        return at + place - first

    def cut(start: int, end: int) -> str:
        """The words from *start* to *end* as the user typed them, with the signs around them."""
        at, to = typed_at(start), typed_at(end)
        while at and text[at - 1] in "_*~`":
            at -= 1
        while to < len(text) and text[to] in "_*~`":
            to += 1
        return text[at:to]

    is_question = _is_question(text)
    found: list[tuple[str, bool]] = []
    first = None
    at, asks = 0, False  # where the present request starts, -1 in a permission
    condition = _CONDITIONAL.search(words)
    last_mark = max(map(words.rfind, "?？"))
    for clause in _CLAUSE.finditer(words):
        kind = "asks" if clause["asks"] else "question"
        if clause[kind]:
            if kind == "question" and clause.start() > last_mark:
                continue
            if at < 0 or at > clause.start(kind):
                bracket = max(map(clause[0].rfind, "([（"))
                at = clause.start(kind) if bracket < 0 else clause.start() + bracket
            asks = True
            continue
        if clause["done"] and condition and condition.start() < clause.start():
            if clause[0][:4].lower() == "and ":
                continue  # "Wait until the tests pass and the release is approved."
        if at >= 0:
            part = cut(at, clause.start()).strip(" \t,，、")
            if asks and not _POLITE_PREFIX.sub("", part).strip(" ,([（"):
                if clause["order"]:
                    continue  # "Please, go ahead and fix it" asks for this work.
                part = ""
            found.append((part, asks))
        first = first or clause
        behind = clause["done"] and _NEXT_REQUEST.search(words, clause.end(), clause.end() + 200)
        at, asks = (behind.end() if behind else -1), False
    if first is None:
        plain = not is_question and not _is_polite_request(text)
        return [] if plain and _GIVES.search(words) else None
    if at >= 0:
        found.append((cut(at, len(words)), asks))
    asked = [part for part, asks in found if part and (asks or _is_request(part))]
    if asked:
        if text.startswith(asked[0]):
            asked[0] = marks + asked[0]
        return asked
    if is_question and not joined:
        # "You can deploy, right?" asks. "I approve the deploy, ok?" does not.
        if first["can_ask"] or not (_BY_USER.search(first[0]) or _TAG.search(words, first.end())):
            return None
    if first["can_ask"] and not (courteous or joined) and _is_polite_request(text):
        # "You can start with the tests, please." is a request.
        return [] if _JOINED.search(_without_polite_end(text)) else None
    return []


_SENTENCE_END = re.compile(
    r"(?<=[.!?])\s+|(?<=[.!?][)\]\"”’»*_`~])\s+|(?<=[.!?]\*\*)\s+|(?<=[。！？；])\s*|\n+|;\s*"
)


def _sentences(text: str) -> Iterator[tuple[str, bool]]:
    """The sentences of *text*, and whether only a semicolon stands in front of each."""
    at, joined = 0, False
    for end in _SENTENCE_END.finditer(text):
        yield text[at : end.start()], joined
        at, joined = end.end(), end[0].startswith(";")
    yield text[at:], joined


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

    #: What the requests look like, or that an instruction changed. It never names a task.
    reason: str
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
    #: What to confirm first although no instruction changed. Empty after a change.
    to_confirm: tuple[str, ...] = ()

    def metadata(self) -> dict[str, Any]:
        return {
            # Handoffs of earlier versions can have "selected" and an objective here.
            "objective_status": "needs_selection",
            "objective_reason": self.reason,
            "objective_shortened": False,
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
    approval: str  # the approval that stood in front of it
    attachments: int = 0
    #: Typed at a refused tool call or while the agent worked. It is listed, and takes
    #: nothing out of the handoff.
    framed: bool = False


@dataclass
class _Thread:
    """A request and the ones that add to it."""

    replies: list[_Reply]
    clear: bool  # it needs no earlier message to have a meaning
    # The words, files, identifiers and file names of the first ``read`` requests.
    terms: tuple[set[str], ...] = field(default_factory=lambda: (set(), set(), set(), set()))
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
    #: What the user said that is not in the list of requests, in neutral words.
    notices: dict[str, None] = field(default_factory=dict)
    #: Position of the last words behind a request that are not listed as one.
    unlisted_at: int = -1


def redact_handoff_text(text: str) -> str:
    """Replace credentials and contact PII. Raises on scanner failure so nothing goes unchecked."""
    from tokenpak.security import DLPScanner

    return DLPScanner("redact").redact(text)


def is_control_reply(text: str, known: frozenset[str] = _CONTROL) -> bool:
    """Whether *text* only answers a question of TokenPak or the client, and asks for nothing.

    "Yes", "ok, go ahead" and a ``[TPK: ...]`` directive are control replies. "Run pytest" is not.
    """
    directives = _LEADING_DIRECTIVES.match(text)
    normal = _normalize(text[directives.end() :] if directives else text)
    if not normal or normal in known or normal.split()[0] in _CLIENT_COMMANDS:
        return True
    words = re.split(r"[\s,.!;:]+", normal)
    if len(words) > _MOST_CONTROL_WORDS:
        return False
    at = 0
    while at < len(words):
        # The longest known phrase first: "go ahead" is one phrase, not "go" and a word.
        size = next((n for n in (3, 2, 1) if " ".join(words[at : at + n]) in known), 0)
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


def _is_shell_record(text: str) -> bool:
    """Whether *text* is only a shell command that the user ran, or what it wrote.

    The output can hold the same tags, so the end of the text counts, not the first end tag.
    """
    text = text.strip()
    return text.startswith(_SHELL_START) and (
        text.endswith(_SHELL_END) or not any(end in text for end in _SHELL_END)
    )


def _typed_text(text: str, known: frozenset[str] = _CONTROL) -> tuple[str, str]:
    """The request in a text of the user, and the approval that stood in front of it."""
    if _is_shell_record(text) or _is_shell_record(text := _without_client_text(text)):
        return "", ""
    command = _COMMAND.search(text)
    if command is not None:
        between, *behind = _COMMAND_ARGS.split(text[command.end() :], maxsplit=1)
        given, _, rest = "".join(behind).partition("</command-args>")
        # Other words beside a command show a quotation, for example of a transcript.
        if not _OTHER_TAG.sub("", text[: command.start()] + between + rest).strip():
            text = f"/{command[1].lstrip('/')} {given}"
    text = _LINE_DIRECTIVE.sub("", text).strip()
    if is_control_reply(text, known):
        return "", ""
    approval = _LEADING_APPROVAL.match(text)
    if approval is not None and not _is_question(text) and not _is_polite_request(text):
        text, stood = text[approval.end() :], approval[0]
    else:
        stood = ""
    text = text.strip()
    return ("" if is_control_reply(text, known) else text), stood


def _result_text(content: object) -> str:
    """The text at the start of a tool result."""
    return next((_text_of(b, "text", "input_text", "output_text") for b in _blocks(content)), "")


def _framed_words(text: str, refusals: Counter[str], after_result: bool) -> str | None:
    """What the user typed in a text of a Messages turn that Claude Code framed, or ``None``.

    Only the client writes a text block behind a tool result. A tool can write the same
    words into its result, so a result alone never gives words of the user. *refusals* are
    the words in the refused calls of the same message: both places must agree, and each
    refusal answers one text.
    """
    if text.startswith(_REFUSAL_WORDS):
        words = text[len(_REFUSAL_WORDS) :]
        if refusals[words.strip()]:
            refusals[words.strip()] -= 1
            return words
    elif text.startswith(_SENT_DURING_WORK) and after_result:
        framed = text.rstrip("\n")
        if framed.endswith(_SENT_DURING_WORK_END):
            return framed[len(_SENT_DURING_WORK) : -len(_SENT_DURING_WORK_END)]
    return None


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
        self._open: dict[str, deque[_Call]] = {}

    def start(self, at: int, name: object, arguments: Any, key: object) -> _Call:
        clean = _TOOL_NAME.sub("_", name)[:64] if isinstance(name, str) else ""
        call = _Call(at, clean or "unnamed tool", arguments)
        self.calls.append(call)
        if isinstance(key, str) and key:
            # Some providers use an ID again in a later turn.
            self._open.setdefault(key, deque()).append(call)
        return call

    def finish(self, key: object, failed: bool) -> None:
        waiting = self._open.get(key) if isinstance(key, str) else None
        if waiting:
            waiting.popleft().outcome = "error" if failed else "recorded"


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
    found.hidden = bool(
        body.get("previous_response_id") or body.get("conversation") or body.get(CACHE)
    )
    for at, message in enumerate(request_messages(body)):
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        if role is None:
            kind = str(message.get("type") or "")
            found.hidden |= kind == "item_reference" or kind.startswith("compaction")
            _read_item(at, message, calls)
            if kind == "mcp_approval_response" and message.get("approve") is not True:
                found.notices[_DENIED_NOTICE] = None
        elif role == "user":
            replies: list[_Reply] = []
            refusals: Counter[str] = Counter()
            after_result = False
            attachments = 0
            for block in _blocks(message.get("content")):
                _read_block_call(at, block, calls)
                kind = str(block.get("type") or "text")
                if kind.endswith("tool_result"):
                    after_result = True
                    result = _result_text(block.get("content"))
                    if block.get("is_error") is True and result.startswith(_REFUSED_WITH_WORDS):
                        refusals[result[len(_REFUSED_WITH_WORDS) :].strip()] += 1
                raw = _text_of(block, "text", "input_text")
                if raw and _SUMMARY.match(raw):
                    found.hidden = True
                elif raw:
                    words = _framed_words(raw, refusals, after_result)
                    framed, words = words is not None, raw if words is None else words
                    earlier = replies or found.replies
                    # "No" at a tool call can stop the work. Elsewhere it answers a question.
                    known = _GO_ON if framed and earlier else _CONTROL
                    text, approval = _typed_text(words, known)
                    if text:
                        replies.append(_Reply(at, text, approval, framed=framed))
                    elif earlier and (
                        "<user_shell_command>" in words or _without_client_text(words).strip()
                    ):
                        found.unlisted_at = at
                elif kind not in ("text", "input_text") and not kind.endswith("tool_result"):
                    attachments += 1  # Each other kind of content is left out, and counted.
            # At two refused calls, Claude Code puts the words of the user only in the results.
            if any(+refusals) and (replies or found.replies):
                found.unlisted_at = at
            if attachments:
                found.attachments.append((at, attachments))
                if replies:
                    replies[0].attachments = attachments
            found.replies.extend(replies)
        elif role == "assistant":
            parts = []
            left_out = 0
            for block in _blocks(message.get("content")):
                _read_block_call(at, block, calls)
                parts.append(_text_of(block, "text", "output_text"))
                left_out += block.get("type") == LEFT_OUT
            if left_out:
                found.attachments.append((at, left_out))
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


def _terms(text: str) -> tuple[set[str], ...]:
    """The words, files, identifiers and file names without a folder in *text*."""
    from tokenpak.proxy.reroute import _extract_terms_and_files

    words, files, identifiers = _extract_terms_and_files(text)
    return words, files, identifiers, {name.rsplit("/", 1)[-1] for name in files}


def _said(statement: str) -> tuple[bool, tuple[set[str], ...]]:
    """Whether a statement of the assistant ends with a question, and the terms at its end."""
    return "?" in statement.rstrip().rsplit("\n", 1)[-1], _terms(statement[-4_000:])


def _adds_to(reply: _Reply, thread: _Thread, said: tuple[bool, tuple[set[str], ...]]) -> bool:
    """Whether there is evidence that *reply* continues the request of *thread*.

    *said* is what the assistant said last before it. Many replies can follow one statement.
    """
    if reply.approval or _ADDITION.match(reply.text) or _is_reference(reply.text):
        return True
    asks, stated = said
    if asks and len(reply.text.split()) <= _SHORT_WORDS:
        return True
    words, files, identifiers, names = _terms(reply.text)
    # Read each request once, and never copy what is known: a long conversation has many of them.
    for earlier in thread.replies[thread.read :]:
        for known, new in zip(thread.terms, _terms(earlier.text)):
            known |= new
    thread.read = len(thread.replies)
    shared: set[str] = set()
    for old_words, old_files, old_identifiers, old_names in (thread.terms, stated):
        # A name without a folder can mean any folder.
        if identifiers & old_identifiers or files & old_files:
            return True
        if files & old_names or names & old_files:
            return True
        shared |= words & old_words
    return len(shared) >= 2 and len(shared) >= 0.3 * len(words)


def _threads(found: _Conversation) -> list[_Thread]:
    """Group the requests. A request without evidence of a relation opens an unclear thread."""
    threads: list[_Thread] = []
    statements = iter(found.statements)
    upcoming = next(statements, None)
    said = _said("")
    for reply in found.replies:
        statement = None
        while upcoming is not None and upcoming[0] < reply.at:
            statement = upcoming[1]
            upcoming = next(statements, None)
        if statement is not None:
            said = _said(statement)
        if _NEW_TASK.match(reply.text) and not reply.framed:
            threads.append(_Thread([reply], clear=True))
        elif not threads:
            threads.append(_Thread([reply], not found.hidden and not _is_reference(reply.text)))
        elif reply.framed:
            threads.append(_Thread([reply], clear=False))
        elif threads[-1].replies[-1].at == reply.at or _adds_to(reply, threads[-1], said):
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
        # A quotation of the client is listed and has no authority. Nobody knows its end.
        quote = _CLIENT_TEXT.search(reply.text)
        at = quote.start() if quote else len(reply.text)
        courteous = _ASKS_POLITELY.search(reply.text) is not None
        named = _PERMISSION_WORDS.search(_plain(reply.text)) is not None
        if _PERMISSION_WORDS.search(reply.approval):
            found.notices[_LEFT_OUT_NOTICE] = None
        for part, joined in _sentences(reply.text[:at]):
            text = part.strip()
            if not text:
                continue
            edit = _EDIT_LIMIT.fullmatch(text)
            withdraws = (
                _WITHDRAWAL.search(text)
                or _REVISION.match(text)
                or (
                    (saw_grant or requests)
                    and not keep
                    and not edit
                    and _DIRECT_RESTRICTION.match(text)
                )
            )
            if (
                _REQUEST_PERMISSION_WORDING.search(text)
                and not (courteous or withdraws or reply.framed)
                and not (_is_question(text) or _is_polite_request(_without_marks(text)))
            ):
                # Nobody can tell this permission from the request. List it without these words.
                body = _without_marks(text)
                rest, cut = _GO_AHEAD.subn(r"\1", body)
                text = text[: len(text) - len(body)] + rest
                if cut:
                    part, changed = text, True
                    found.notices[_LEFT_OUT_NOTICE] = None
            asked = None
            if named:
                asked = _asked_beside_grant(
                    text, courteous=courteous or bool(withdraws), joined=joined
                )
            if withdraws and not reply.framed:
                stop = " ".join(asked or ())
                polite = courteous or _is_question(text) or _is_polite_request(text)
                if (polite or not _GIVES.search(text)) and (
                    _WITHDRAWAL.search(stop) or _DIRECT_RESTRICTION.match(stop)
                ):
                    found.notices[_LEFT_OUT_NOTICE] = None
                    text, asked = stop, None
                if keep and keep[-1].strip().lower() in {"stop.", "stop!"}:
                    text = keep[-1].strip() + " " + text
                if asked is not None:
                    changes.append("Conflicting permission statements. Ask before acting.")
                else:
                    notice, was_shortened = _change_notice(text)
                    changes.append(notice)
                    if was_shortened:
                        shortened_items.add(notice)
            elif asked == []:
                saw_grant = True
                changed = True
                _drop_marks(keep)
                if reply.framed:
                    found.notices[_LEFT_OUT_NOTICE] = None
                    continue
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
                    found.notices[_LEFT_OUT_NOTICE] = None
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
                if asked is not None:
                    saw_grant = changed = True
                    found.notices[_LEFT_OUT_NOTICE] = None
                for part in [part] if asked is None else asked:
                    text = part.strip()
                    if named and _NAMES_PERMISSION.search(text):
                        found.notices[_PERMISSION_WORDING_NOTICE] = None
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
        if quote:
            quoted = [reply.text[at:]]
            if named:
                parts = [(part, joined) for part, joined in _sentences(quoted[0]) if part]
                listed: list[str] = []
                for part, joined in parts:
                    asked = _asked_beside_grant(part, courteous=courteous, joined=joined)
                    if asked == []:
                        _drop_marks(listed)
                    listed += [part] if asked is None else asked
                if listed != [part for part, _ in parts]:
                    quoted, changed = listed, True
                    found.notices[_LEFT_OUT_NOTICE] = None
            keep += quoted
        if changed:
            _drop_marks(keep)
            if keep and is_control_reply(" ".join(keep)):
                keep = []  # "Thanks!" behind a permission.
                found.notices[_LEFT_OUT_NOTICE] = None
        if keep:
            if changed:
                reply.text = " ".join(keep)
            requests.append(reply)
            # A form over two lines, or with a sign in it. Never list one without a notice.
            if named and _NAMES_PERMISSION.search(_plain(reply.text)):
                found.notices[_PERMISSION_WORDING_NOTICE] = None
    found.replies = requests
    return list(limits), changes, since, shortened_items


def select_handoff_seed(body: Mapping[str, Any]) -> HandoffSeed:
    """Collect the requests, the progress, the limits and the open work of *body*.

    Reads the ``messages`` of Anthropic Messages and OpenAI Chat, and the ``input`` of
    OpenAI Responses. Sends nothing, writes nothing, and leaves *body* as it is.
    """
    from tokenpak.proxy.reroute import _iter_file_paths

    found = _read(body)
    limits, changes, changed_at, shortened_items = _current_requests(found)
    changed = bool(changes)
    latest = changes[-1:]  # What the user changed last. The notices below are always the same.
    cached = body.get(CACHE)  # Google allows instructions only in the cache itself.
    # The next client may have different private instructions. Do not export
    # them, or present an incomplete task as ready for execution.
    if (
        cached
        or body.get("instructions")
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
    if cached:
        changes.append("Earlier messages or files are missing. Ask the user what they contain.")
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
    if found.unlisted_at >= (choices[0].replies[0].at if choices else 0):
        found.notices[_LEFT_OUT_NOTICE] = None
    # A clear new task leaves the progress of the earlier ones behind.
    since = max(changed_at, choices[0].replies[0].at if start else 0)

    # Only the last request shows its additions, the latest ones. The others are counted.
    added = choices[-1].replies[1:] if choices else []
    follow_ups = tuple(
        _shorten(redact_handoff_text(r.text), _FOLLOW_UP_CHARS) for r in added[-_MOST_FOLLOW_UPS:]
    )
    openers = [thread.replies[0].text for thread in choices]
    listed = openers[-_MOST_CANDIDATES:]
    if len(openers) > len(listed):  # The first request can be the main task.
        listed.insert(0, openers[0])
    redacted_openers = [redact_handoff_text(text) for text in listed]
    candidates = tuple(_shorten(text, OBJECTIVE_CHARS) for text in redacted_openers)
    candidates_shortened = any(len(text) > OBJECTIVE_CHARS for text in redacted_openers)
    if changes:
        reason = "instructions_changed"
    elif not choices:
        reason = "no_request"
    elif len(choices) > 1:
        reason = "several_requests"
    elif choices[0].clear:
        reason = "single_request" if not added else "request_with_additions"
    else:
        reason = "earlier_messages_missing" if found.hidden else "request_refers_to_something_else"

    # Keep the most recent change ahead of ordinary limits, even when the
    # conversation has outgrown the handoff, and explicitly account for any
    # omitted or shortened restrictions. A notice never gives its place to an
    # earlier change or a limit: without it, a permission would read like a request.
    all_constraints = _unique([*latest, *found.notices, *reversed(changes), *limits])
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
    # An effect outlives its task, so the calls before the first request count here as well.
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
    texts = [*candidates, *follow_ups, *statements, *recorded, *uncertain]
    return HandoffSeed(
        reason=reason,
        follow_ups=follow_ups,
        follow_ups_omitted=sum(len(t.replies) - 1 for t in choices) - len(follow_ups),
        candidates=candidates,
        candidates_omitted=len(openers) - len(listed),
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
        # A Gemini model makes pictures, and the words after a change can still mean one of them.
        attachments_omitted=sum(n for at, n in found.attachments if at >= since or CACHE in body),
        to_confirm=to_confirm,
    )


# This part of the heading goes first when there is little room.
_LIST_NOTE = (
    "A later message can stop or replace an earlier one, and work in this list can be finished"
    ' already. The user can also answer "none of these". '
)


_LIMITS_HEADING = "Limits and changes from the user:"
#: A request that is cut below this says nothing.
_SHORTEST_REQUEST = 24


def _request_list(texts: Sequence[str], room: int, left_out: int, note: str = "") -> str:
    """The requests to choose from, each with about *room* characters."""
    lines = [f"{number}. {_shorten(text, room)}" for number, text in enumerate(texts, 1)]
    if left_out:
        place = "between 1 and 2" if len(texts) > 1 else "after 1"
        lines.insert(1, f"(Requests left out {place}: {left_out})")
    return "\n".join([f"Not selected. {note}Ask the user which request to continue:", *lines])


def _tight_request_list(seed: HandoffSeed, limit: int) -> str:
    """The first request and the newest ones that fit in *limit*, empty if none does."""
    total = len(seed.candidates)
    for kept in range(total, 0, -1):
        texts = [seed.candidates[0], *seed.candidates[total - kept + 1 :]]
        left_out = seed.candidates_omitted + total - kept
        free = limit - len(_request_list([""] * kept, 0, left_out))
        room = max(_SHORTEST_REQUEST, free // kept - len(" [shortened]"))
        text = _request_list(texts, room, left_out)
        if len(text) <= limit:
            return text
    return ""


def _render_seed_with_stats(
    seed: HandoffSeed, header: list[str], *, established: bool, limit: int, request_heading: str
) -> tuple[str, int, int, bool]:
    """Render *seed* strictly within *limit* characters using safety-first priority.

    Priority order:
    1. Mandatory framing: ``header[0]``, safety prefix (for ``instructions_changed``),
       user request, mandatory closing, and minimum safety notices for constraints
       (section 3) and uncertain tool effects (section 5).
    2. Optional non-safety header lines (``header[1:]``, e.g. savings/file stats)
       are trimmed BEFORE compacting framing or shortening the user request, and
       BEFORE a notice (``_NOTICES``) or the latest change is left out.
    3. If combined safety flags still exceed *limit*, mandatory framing switches to
       compact wording (keeping ``Earlier approvals are not part of this handoff.``
       verbatim). If even the compact mandatory frame exceeds *limit*, raises
       ``ValueError`` explicitly rather than silently exceeding *limit*.
    4. Safety sections (constraints, uncertain tool effects) fill remaining budget
       BEFORE optional sections (follow-ups, unfinished work, assistant state,
       recorded steps), which never overflow *limit*. They leave room for the
       number of follow-ups that are not listed.
    5. Each request is in the text, at least with its beginning, or it is counted there.
       With little room the requests are cut, then fewer are listed, then one number counts
       them all. Only a *limit* below 270 with all safety notices can be too small for that
       number. The list is then cut at any place.

    Returns ``(rendered_text, rendered_constraints_omitted, rendered_follow_ups_omitted, request_truncated)``.
    """
    safety_prefix = (
        "Instructions changed. Ask the user to confirm the current task and limits.\n"
        if seed.reason == "instructions_changed" and not seed.to_confirm
        else "".join(f"{notice}\n" for notice in seed.to_confirm)
    )
    active_heading = request_heading
    candidate_shortened_at_render = False
    if seed.candidates:
        room = max(120, 1_000 // len(seed.candidates))
        candidate_shortened_at_render = any(len(text) > room for text in seed.candidates)
        request_body = _request_list(seed.candidates, room, seed.candidates_omitted, _LIST_NOTE)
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
    all_follow_ups = len(seed.follow_ups) + seed.follow_ups_omitted
    min_s2_block = f"\nFollow-up requests: {all_follow_ups} more not listed"
    min_s2_reserve = (1 + len(min_s2_block)) if all_follow_ups else 0
    max_s3_omitted = len(seed.constraints) + seed.constraints_omitted
    min_s3_block = f"\nLimits: {max_s3_omitted} more not listed" if has_constraints else ""
    min_s5_label = "Uncertain tool effects"
    min_s5_block = (
        f"\n{min_s5_label}: {len(seed.uncertain_effects)} more not listed" if has_uncertain else ""
    )
    min_s3_reserve = (1 + len(min_s3_block)) if min_s3_block else 0
    min_s5_reserve = (1 + len(min_s5_block)) if min_s5_block else 0
    # The room of the latest change and the notices behind it, with the check of section 3.
    last = max((at for at, text in enumerate(seed.constraints, 1) if text in _NOTICES), default=0)
    notices = sum(len(f"\n- {text}") for text in seed.constraints[:last])
    notices_reserve = len(f"\n\n{_LIMITS_HEADING}") + notices + 30 if last else min_s3_reserve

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
        + min_s2_reserve
        + notices_reserve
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
        + min_s2_reserve
        + min_s3_reserve
        + min_s5_reserve
        > limit
    ):
        if mandatory_header and len(mandatory_header[0]) > 13:
            mandatory_header = ["# TPK Handoff"]
        if len(active_heading) > 5:
            active_heading = "Task:"
        request_body = request_body.replace(_LIST_NOTE, "", 1)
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
    # What is not listed is counted. Without room for one request, one number counts them all.
    body_tightened = False
    all_counted = False
    avail_body = limit - fixed_without_body
    if avail_body - min_s2_reserve < len(request_body):
        body_tightened = True
        tight = _tight_request_list(seed, avail_body - min_s2_reserve)
        if seed.candidates and not tight:
            total = len(seed.candidates) + seed.candidates_omitted + all_follow_ups
            tight = f"Not selected. Ask the user. Requests not listed: {total}."
            all_counted = len(tight) <= avail_body
        if tight and len(tight) <= avail_body:
            request_body = tight
        elif avail_body >= 16:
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
    if all_counted:
        follow_ups, min_s2_reserve = [], 0
    follow_up_shortened_at_render = any(len(text) > 400 for text in seed.follow_ups)
    # Deduplicate limits strictly against the rendered request text in parts[1].
    shown = request
    # (place in the text, heading, entries), safety-critical first.
    sections: list[tuple[int, str, list[str]]] = [
        (
            3,
            _LIMITS_HEADING,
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
    rendered_follow_ups_omitted = len(seed.follow_ups) if all_counted else 0
    for place, heading, entries in sections:
        if place == 2 and all_counted:
            continue
        extra_omitted = {2: seed.follow_ups_omitted, 3: seed.constraints_omitted}.get(place, 0)
        if not entries and not extra_omitted:
            continue
        if place == 3:
            reserved = min_s5_reserve + min_s2_reserve
        elif place == 5 and follow_ups:
            fu_all = 68 + sum(1 + len(entry) for entry in follow_ups)
            fu_one = 80 + len(follow_ups[0])
            if fu_all <= 450 and (limit - used - fu_all >= max(min_s5_reserve, 160)):
                reserved = fu_all
            elif limit - used - fu_one >= min_s5_reserve:
                reserved = fu_one
            else:
                reserved = min_s2_reserve
        else:
            reserved = min_s2_reserve if place == 5 else 0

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
            section_budget = limit - min_s2_reserve - (min_s5_reserve if place == 3 else 0)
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
            if place == 2:
                if used + 1 + len(block) > limit:
                    dropped_here, block = len(entries), min_s2_block
                rendered_follow_ups_omitted = dropped_here
            if used + 1 + len(block) > limit:
                continue
            parts[place] = block
            used += 1 + len(block)

    rendered = "\n".join([*rendered_header, *(parts[place] for place in sorted(parts))])
    request_truncated = bool(
        candidate_shortened_at_render
        or body_tightened
        or seed.candidates_shortened
        or seed.candidates_omitted > 0
        or seed.follow_ups_omitted > 0
        or follow_up_shortened_at_render
        or rendered_follow_ups_omitted > 0
        or any("[shortened]" in text for text in (*seed.candidates, *seed.follow_ups))
    )
    return rendered, rendered_constraints_omitted, rendered_follow_ups_omitted, request_truncated


def render_seed(
    seed: HandoffSeed, header: list[str], *, established: bool, limit: int, request_heading: str
) -> str:
    """The text for the fresh session, strictly at most *limit* characters.

    Raises ``ValueError`` if *limit* is smaller than the mandatory safety framing.
    When it is too long, optional sections and optional header lines go first. The
    requests, constraints, and uncertain effects stay longest. With *established*,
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
