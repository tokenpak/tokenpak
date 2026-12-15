# SPDX-License-Identifier: Apache-2.0
"""Exercise dashboard row rendering and clipboard commands without running a shell."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from html.parser import HTMLParser

import pytest

from tokenpak.dashboard import DASHBOARD_DIR

SESSION_IDS = [
    "plain-id_01",
    "left;right",
    "left$(",
    "left`right",
    "left right",
    "left\nright",
    "left\x1b[31mright",
    "left'right",
    "left\x7fright",
    "left\x85right",
    "a;$(b` c\nd\x1b[0m'e\x7f\x85",
    "session-" + "x" * 90 + " tail",
    "café-会話",
    "",
    'left<&"right',
    "a\ud800b",
    "safe_@%+=:,./-09",
    "'left'right'",
    "left\n",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_@%+=:,./-",
]

# Run the shipped script with only browser I/O replaced. The startup fetch stays
# pending; each test supplies its own scan directly to the real renderer.
DRIVER = r"""
const vm = require('node:vm');
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = new Map();
let clipboard;
const context = vm.createContext({
    document: {
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, {innerHTML: '', textContent: '', addEventListener() {}});
            return elements.get(id);
        },
        querySelectorAll() { return []; },
    },
    navigator: {clipboard: {async writeText(text) { clipboard = text; }}},
    window: {},
    fetch() { return new Promise(() => {}); },
    AbortController,
    setTimeout() {}, clearTimeout() {}, setInterval() {},
});
vm.runInContext(input.script, context, {timeout: 1000});
(async () => {
    const results = [];
    for (const sessionId of input.ids) {
        const sessions = ['first-row', sessionId, 'last-row'].map(session_id => ({session_id}));
        context.scan = {scan: {sessions}};
        context.handoffs = {handoffs: [{seed_prompt: 'plain seed', source_session_id: 'source'}]};
        vm.runInContext('renderReroute(scan, handoffs)', context, {timeout: 1000});
        const html = elements.get('reroute-radar-wrap').innerHTML;
        const buttons = [...html.matchAll(/<button[^>]*onclick="([^"]*)"[^>]*>Copy CLI<\/button>/g)];
        const commands = [];
        for (const match of buttons) {
            context.selectedButton = {textContent: 'Copy CLI'};
            clipboard = undefined;
            await vm.runInContext('(function () {' + match[1] + '}).call(selectedButton)', context, {timeout: 1000});
            commands.push(clipboard);
        }
        await context.window.__copySeed(0, null);
        results.push({html, commands, seed: clipboard, sessions: context.scan.scan.sessions});
    }
    process.stdout.write(JSON.stringify(results));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


class _Buttons(HTMLParser):
    def __init__(self):
        super().__init__()
        self.handlers = []
        self.titles = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button":
            self.handlers.append(attrs["onclick"])
        if tag == "td" and "title" in attrs:
            self.titles.append(attrs["title"])


@pytest.fixture(scope="module")
def rendered_commands():
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    assert len(scripts) == 1
    result = subprocess.run(
        ["node", "-e", DRIVER],
        input=json.dumps({"script": scripts[0], "ids": SESSION_IDS}),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert result.stderr == ""
    return json.loads(result.stdout)


@pytest.mark.parametrize("index", range(len(SESSION_IDS)))
def test_copy_cli_preserves_selected_row_argument(index, rendered_commands):
    session_id = SESSION_IDS[index]
    result = rendered_commands[index]
    expected_ids = ["first-row", session_id, "last-row"]
    assert len(result["commands"]) == 3
    for command, expected in zip(result["commands"], expected_ids):
        assert command == "tokenpak reroute check --session " + shlex.quote(expected)
        parser = shlex.shlex(command, posix=True, punctuation_chars=True)
        parser.whitespace_split = True
        assert list(parser) == ["tokenpak", "reroute", "check", "--session", expected]
    parsed = _Buttons()
    parsed.feed(result["html"])
    assert parsed.handlers == [f"window.__copyRrCmd({i}, this)" for i in range(3)]
    assert parsed.titles == expected_ids
    assert result["sessions"] == [{"session_id": sid} for sid in expected_ids]
    assert result["seed"] == "plain seed"
    if len(session_id) > 14:
        assert session_id[:14] + "…" in result["html"]
