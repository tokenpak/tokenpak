# SPDX-License-Identifier: Apache-2.0
"""Exercise dashboard row rendering and clipboard commands without running a shell."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import unicodedata
from html.parser import HTMLParser

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.dashboard import DASHBOARD_DIR

SESSION_IDS = [
    "plain-id_01",
    "-case",
    "--help",
    "-a b'c",
    "left;right",
    "left$(",
    "left`right",
    "left right",
    "left'right",
    "session-" + "x" * 90 + " tail",
    "café-会話",
    "🌐-e\u0301",
    "left\xa0right",
    " 0 ",
    "0",
    "",
    'left<&"right',
    "safe_@%+=:,./-09",
    "'left'right'",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-",
    "x" * 14,
    "x" * 15,
    "a<&\"'b" + "x" * 20,
    "left~right",
    " ",
    "left\u2003right",
    "left\u2027right",
    "left\u202fright",
]

DISABLED_IDS = [
    "--",
    "a\ud800b",
    "left\nright",
    "left\x1b[31mright",
    "left\x7fright",
    "left\x85right",
    "a;$(b` c\nd\x1b[0m'e\x7f\x85",
    "left\n",
    "\r\nright",
    "session-" + "x" * 90 + "\x15",
    "session-" + "x" * 90 + "\u202e",
    *["a" + chr(code) + "b" for code in [*range(32), *range(127, 160)]],
    *["a" + char + "b" for char in "\u00ad\u0600\u200d\u202e\u2066\ufeff\U000e0001"],
    "\x00",
    "\x1bleft",
    "\u202eright",
    "\u2028right",
    "left\u2028right",
    "left\u2028",
    "x" * 14 + "\u2028tail",
    "\u2029right",
    "left\u2029right",
    "left\u2029",
    "x" * 14 + "\u2029tail",
    "\ufeffright",
]

COPY_REASONS = {
    "Cc": "Control char",
    "Cf": "Format char",
    "Cs": "Invalid text",
    "Zl": "Line break",
    "Zp": "Para. break",
}

# Run the shipped script with only browser I/O replaced. The startup fetch stays
# pending; each test supplies its own scan directly to the real renderer.
DRIVER = r"""
const vm = require('node:vm');
const { json } = require('node:stream/consumers');
const elements = new Map();
const writes = [];
const context = vm.createContext({
    document: {
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, {innerHTML: '', textContent: '', addEventListener() {}});
            return elements.get(id);
        },
        querySelectorAll() { return []; },
    },
    navigator: {clipboard: {async writeText(text) { writes.push(text); }}},
    window: {},
    fetch() { return new Promise(() => {}); },
    AbortController,
    setTimeout() {}, clearTimeout() {}, setInterval() {},
});
(async () => {
    // Wait for the complete dashboard and all cases, even across multiple pipe writes.
    const input = await json(process.stdin);
    vm.runInContext(input.script, context, {timeout: 20000});
    const results = [];
    for (const scan of input.scans) {
        context.data = {scan};
        context.handoffs = {handoffs: [{seed_prompt: 'plain seed', source_session_id: 'source'},
            {omitted: 'a reason', source_session_id: 'other'}]};
        vm.runInContext('renderReroute(data, handoffs)', context, {timeout: 20000});
        const html = elements.get('reroute-radar-wrap').innerHTML;
        const paks = elements.get('handoff-paks-wrap').innerHTML;
        const badge = elements.get('paks-count-badge').textContent;
        const cache = vm.runInContext('cachedRerouteCmds.slice()', context, {timeout: 20000});
        const buttons = [...html.matchAll(/<button\b([^>]*)>Copy CLI<\/button>/g)];
        const clicks = [];
        for (const [i, match] of buttons.entries()) {
            // Exercise the public handler directly even when the row has no click binding.
            const handler = match[1].match(/onclick="([^"]*)"/)?.[1] ?? `window.__copyRrCmd(${i}, this)`;
            context.selectedButton = {textContent: 'Copy CLI'};
            await vm.runInContext('(function () {' + handler + '}).call(selectedButton)', context, {timeout: 20000});
            clicks.push(writes.splice(0));
        }
        await context.window.__copyRrCmd(buttons.length, null);
        const extra = writes.splice(0);
        await context.window.__copySeed(0, null);
        results.push({html, paks, badge, cache, clicks, extra, seed: writes.splice(0), scan: context.data.scan});
    }
    process.stdout.write(JSON.stringify(results));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


class _Buttons(HTMLParser):
    def __init__(self):
        super().__init__()
        self.buttons = []
        self.titles = []
        self.prefixes = []
        self.reasons = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button":
            self.buttons.append(attrs)
        if tag == "td" and "title" in attrs:
            self.titles.append(attrs["title"])
            self.prefixes.append("")
            self.current = "prefix"
        if tag == "small":
            assert attrs["class"] == "reroute-copy-reason"
            assert "hidden" not in attrs and "aria-hidden" not in attrs
            self.current = attrs["id"]
            assert self.current not in self.reasons
            self.reasons[self.current] = ""

    def handle_data(self, data):
        if self.current == "prefix":
            self.prefixes[-1] += data
        elif self.current:
            self.reasons[self.current] += data

    def handle_endtag(self, tag):
        self.current = None


def _render(scans):
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) == 1
    result = subprocess.run(
        ["node", "-e", DRIVER],
        input=json.dumps({"script": scripts[0], "scans": scans}),
        encoding="utf-8",
        errors="strict",
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        pytest.fail(
            f"Dashboard renderer exited with code {result.returncode}: {result.stderr.strip()}",
            pytrace=False,
        )
    assert result.stderr == ""
    results = json.loads(result.stdout)
    assert [result["scan"] for result in results] == scans
    for result in results:
        assert result["seed"] == ["plain seed"]
        assert result["extra"] == []
        # The record of an omission is listed, but it is no saved handoff.
        assert result["badge"] == "(1)" and "Not shown: a reason" in result["paks"]
    return results


def _scan(*ids):
    return {"sessions": [{"session_id": sid} for sid in ids]}


def _check_rows(result, ids, disabled=()):
    parsed = _Buttons()
    parsed.feed(result["html"])
    assert len(parsed.buttons) == len(result["clicks"]) == len(result["cache"]) == len(ids)
    assert parsed.titles == ids
    assert parsed.prefixes == [sid[:14] + "…" if len(sid) > 14 else sid for sid in ids]
    assert len(parsed.reasons) == len(disabled)
    for i, expected in enumerate(ids):
        button = parsed.buttons[i]
        if i in disabled:
            assert "disabled" in button and not any(key.startswith("on") for key in button)
            assert button["aria-describedby"] == f"rr-copy-reason-{i}"
            reason = parsed.reasons[button["aria-describedby"]]
            if expected == "--":
                assert reason == "Reserved ID"
            else:
                assert reason in {COPY_REASONS.get(unicodedata.category(char)) for char in expected}
            assert result["cache"][i] is None
            assert result["clicks"][i] == []
            continue
        assert "disabled" not in button and "aria-describedby" not in button
        assert button["onclick"] == f"window.__copyRrCmd({i}, this)"
        (command,) = result["clicks"][i]
        assert result["cache"][i] == command
        separator = "=" if expected.startswith("-") else " "
        assert command == "tokenpak reroute check --session" + separator + shlex.quote(expected)
        parser = shlex.shlex(command, posix=True, punctuation_chars=True)
        parser.whitespace_split = True
        argv = list(parser)
        assert argv[:3] == ["tokenpak", "reroute", "check"]
        if expected.startswith("-"):
            assert build_parser().parse_args(argv[1:]).session == expected
        else:
            assert argv[3:] == ["--session", expected]


@pytest.fixture(scope="module")
def rendered_commands():
    return _render([_scan("first-row", sid, "last-row") for sid in SESSION_IDS + DISABLED_IDS])


@pytest.mark.parametrize("index", range(len(SESSION_IDS)))
def test_copy_cli_preserves_selected_row_argument(index, rendered_commands):
    _check_rows(rendered_commands[index], ["first-row", SESSION_IDS[index], "last-row"])


@pytest.mark.parametrize("index", range(len(DISABLED_IDS)))
def test_copy_cli_disabled_for_controls_formats_and_breaks(index, rendered_commands):
    result = rendered_commands[len(SESSION_IDS) + index]
    _check_rows(result, ["first-row", DISABLED_IDS[index], "last-row"], disabled=(1,))


def test_copy_cli_refresh_replaces_rows():
    before = [f"row-{i}" for i in range(11)]
    after = ["first\x1b", "middle", "last\u202e"]
    breaks = ["first\u2028", "middle", "last\u2029"]
    full, mixed, separated, refreshed = _render(
        [_scan(*before), _scan(*after), _scan(*breaks), _scan("new")]
    )
    _check_rows(full, before[:10])
    _check_rows(mixed, after, disabled=(0, 2))
    _check_rows(separated, breaks, disabled=(0, 2))
    _check_rows(refreshed, ["new"])


@pytest.mark.parametrize("scan", [_scan(), {"sessions_scanned": 3}, {"sessions": None}, None])
def test_copy_cli_refresh_clears_absent_rows(scan):
    before, after = _render([_scan("first-row"), scan])
    _check_rows(before, ["first-row"])
    _check_rows(after, [])


def test_copy_cli_requires_a_text_id():
    rows = [{}, None] + [{"session_id": sid} for sid in (None, False, 0, -1, 1.5, [], ["id"], {})]
    (result,) = _render([{"sessions": rows}])
    parsed = _Buttons()
    parsed.feed(result["html"])
    assert len(parsed.buttons) == len(rows)
    for button in parsed.buttons:
        assert "disabled" in button and not any(key.startswith("on") for key in button)
        assert parsed.reasons[button["aria-describedby"]] == "Non-text ID"
    assert result["cache"] == [None] * len(rows)
    assert result["clicks"] == [[] for _ in rows]
