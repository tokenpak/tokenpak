# SPDX-License-Identifier: Apache-2.0
"""A random life of a Codex home: starts, Codex, the user, permissions, stops and uninstalls.

Each text of the user has a word of its own. After each step of TokenPak, all of these texts
are in the file or in a copy beside it, in the same order, and Codex reads the same settings.
After a complete uninstall nothing of TokenPak is left, or the report names it. At the end,
``--hard`` deletes only the private homes without anything of the user.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import random
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tokenpak.cli.commands import permissions
from tokenpak.cli.commands import uninstall as command
from tokenpak.companion.codex import _files, agents_md, hooks, uninstall
from tokenpak.companion.codex import session_home as sh
from tokenpak.companion.codex import skills_installer as skills
from tokenpak.core import _parts, harness
from tokenpak.core.atomic_config_io import atomic_write_bytes
from tokenpak.core.managed_sections import CODEX_GUIDANCE
from tokenpak.harnesses.codex import CodexHarnessAdapter

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

WORD = re.compile(rb"user\d+x")
BEGIN, END = skills._SKILLS_CONFIG_BEGIN, skills._SKILLS_CONFIG_END
SETTING = "suppress_unstable_features_warning = true"
BEFORE_BLOCK = re.compile(rb"([^\r\n]*)\r*\n" + BEGIN.encode())
NAMES = ("config.toml", "hooks.json", "AGENTS.md")
EVENTS = ("Stop", "SessionStart", "PreToolUse", "Mine")
LONG_VALUE = re.compile(r'""".*?"""', re.DOTALL)
CHANGEABLE = re.compile(
    rb'"?(approval_policy|sandbox_mode|sqlite_home)"?[ \t]*=[ \t]*"[^"\n]*"[ \t]*(?=#)'
)
# Each line of our guidance that no user writes by chance.
GUIDANCE = [
    line
    for line in (agents_md.generate_agents_md("lean") + CODEX_GUIDANCE).split("\n")
    if len(line.split()) > 9
]


class Stopped(BaseException):
    """The process ends here. Not even its cleanup runs."""


class Life:
    def __init__(self, seed: int, root: Path) -> None:
        self.random = random.Random(seed)
        self.count = 0
        self.log: list[str] = [f"seed {seed}"]
        self.homes = root / "tpk" / "companion" / "codex"
        self.mode, self.home = self.random.choice(
            [
                ("shared", root / "user" / ".codex"),
                ("workspace", self.homes / "workspaces" / ("0a" * 10)),
                ("isolated", self.homes / "sessions" / "mine"),
            ]
        )
        self.private = self.mode != "shared"
        self.log.append(self.mode)
        #: Whether ``CODEX_HOME`` names the home. Its value is the same in each step.
        self.named = self.random.random() < 0.5
        #: What a change of the permissions sets, or removes.
        self.changes: dict[str, str | None] = {}
        self.home.mkdir(parents=True, mode=0o700)
        self.skills = skills._default_skills_root()
        self.other = root / "other"
        self.other.mkdir()
        #: Files that TokenPak was writing when it was stopped, and nobody changed since then.
        self.halfway: set[str] = set()
        self.said = ""
        self.clock = time.time_ns()
        # A file with a hard link, or one that a container mounts alone, gets the text itself.
        self.linked = {name for name in NAMES[1:] if self.random.random() < 0.3}
        self.busy = {name for name in NAMES[1:] if self.random.random() < 0.2}
        for name in NAMES:
            if self.random.random() < 0.8:
                self.put(name, self.first(name))

    # ── Texts ────────────────────────────────────────────────────────────────

    def word(self) -> str:
        self.count += 1
        return f"user{self.count}x"

    def first(self, name: str) -> bytes:
        if name == "hooks.json":
            text = json.dumps({"description": self.word(), "hooks": {"Stop": [self.group()]}})
            return text.encode()
        pieces = [self.piece(name) for _ in range(self.random.randrange(4))]
        if name == "config.toml":
            pieces.sort(key=lambda piece: piece.startswith("["))  # Keys, and then tables.
            blocks = self.random.randrange(-1, 3) if self.private else 0
            pieces += [self.block() for _ in range(blocks)]
        text = self.random.choice(["", "\n"]).join(pieces)
        text = self.random.choice([text, text.rstrip("\n"), text.replace("\n", "\r\n")])
        if self.random.random() < 0.2:  # Both kinds of line ends.
            text = re.sub("\n", lambda _: self.random.choice(["\r\n", "\n"]), text)
        return (self.random.choice(["", "", "", "\ufeff"]) * (name != NAMES[0]) + text).encode()

    def piece(self, name: str) -> str:
        word = self.word()
        if name == "AGENTS.md":
            return self.random.choice(
                [f"# {word}\n", f"{word}\n\n", f"```\n# TokenPak {word}\n```\n", f"- {word}\n  \n"]
            )
        example = self.random.choice(
            [
                f"log_dir = {word}",
                f'approval_policy = "never" {word}\nsandbox_mode = "{word}"',
                f"{SETTING}\n# {word}",
                f"{BEGIN}\n{self.entry('alpha')}# {word}\n{END}",
                f"[[skills.config]] {word}\n{END}",
            ]
        )
        here = self.read(name).decode("utf-8", "replace")
        keys = (
            f'sqlite_home = "elsewhere" # {word}\n',
            f'approval_policy = "never"# {word}\n',
            f'"sandbox_mode"="read-only"  # {word}\n',
        )
        return self.random.choice(
            [
                f"{word} = 1\n",
                f"# {word}\n",
                f'{word} = """\n# {word}\n[{word}]\n"""\n',
                f'{word} = """\n{example}\n"""\n',
                f'{word} = """\n{example}\n"""\n',
                *(key for key in keys if key.split("=")[0].strip(' "') not in here),
                f'[mcp_servers.{word}]\ncommand = "{word}"\n',
                f'[mcp_servers.{word}]\ncommand = "{word}"\n',
                f'[projects."{word}"] # {word}\ntrust_level = "trusted" # {word}\n',
                f'[[skills.config]] # {word}\npath = "{word}"\nenabled = false # {word}\n',
            ]
        )

    def entry(self, name: str) -> str:
        return f"[[skills.config]]\npath = {json.dumps(str(self.skills / name))}\nenabled = true\n"

    def block(self) -> str:
        """Our block as the last version wrote it, or after some damage."""
        text = f"{BEGIN}\n{self.entry('alpha')}\n{self.entry('beta')}{END}\n"
        lines = text.splitlines(keepends=True)
        for _ in range(self.random.choice([0, 0, 1, 3])):
            if lines:
                del lines[self.random.randrange(len(lines))]
        return "".join(lines)

    def group(self) -> dict:
        return {"hooks": [{"type": "command", "command": f"echo {self.word()}"}]}

    # ── Files ────────────────────────────────────────────────────────────────

    def path(self, name: str) -> Path:
        return self.home / name

    def read(self, name: str) -> bytes:
        return self.path(name).read_bytes() if self.path(name).exists() else b""

    def put(self, name: str, data: bytes) -> None:
        """Somebody else than TokenPak writes the file, some time later."""
        self.path(name).write_bytes(data)
        self.later([self.path(name)])
        self.halfway.discard(name)

    def later(self, changed: list[Path]) -> None:
        """Each step is one minute after the last one. A write of one step takes no time."""
        self.clock += 60_000_000_000
        for path in changed:
            os.utime(path, ns=(self.clock, self.clock))

    def times(self) -> dict[Path, tuple[int, int]]:
        found = [path for path in self.home.glob("*") if path.is_file()]  # The home can be gone.
        return {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in found}

    def copies(self, name: str) -> dict[Path, bytes]:
        found = [*self.home.glob(f".{name}.tpk-*"), *self.home.glob(f"{name}.invalid*")]
        return {copy: copy.read_bytes() for copy in found}

    # ── What Codex does, as its editor of TOML does it ───────────────────────

    def codex(self) -> str:
        """Codex adds or removes a table, a key or a skill. It writes only ``\\n``."""
        text = self.read("config.toml").decode().replace("\r\n", "\n")
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return "Codex cannot read the config"
        if text and not text.endswith("\n"):
            text += "\n"
        lines = text.splitlines(keepends=True)
        items = self.items(lines)
        word = self.word()
        step = self.random.choice(["table", "table", "key", "remove", "off", "on"])
        file = json.dumps(str(self.skills / "alpha" / "SKILL.md"))
        off = ["\n", "[[skills.config]]\n", f"path = {file}\n", "enabled = false\n"]
        ours = [item for item in items if lines[item[1]].startswith("[[skills.config]]")]
        if step == "key":
            first = next((begin for begin, head, _ in items if lines[head].startswith("[")), None)
            end = max([stop for _, head, stop in items if not lines[head].startswith("[")] or [0])
            lines.insert(end if first is not None else len(lines), f"{word} = 1\n")
        elif step == "table":
            end = items[-1][2] if items else 0
            lines[end:end] = ["\n", f"[mcp_servers.{word}]\n", f'command = "{word}"\n']
        elif step == "off" and file not in text:
            end = ours[-1][2] if ours else items[-1][2] if items else 0
            lines[end:end] = off
        else:  # It removes a table with the comments before it.
            servers = [item for item in items if lines[item[1]].startswith("[mcp_servers.")]
            chosen = servers if step == "remove" else ours[:1]
            if not chosen:
                return "nothing for Codex to remove"
            begin, _, stop = self.random.choice(chosen)
            del lines[begin:stop]
        new = "".join(lines)
        with contextlib.suppress(tomllib.TOMLDecodeError):
            assert tomllib.loads(new) != data or step == "off"
            self.put("config.toml", new.encode())
            return f"Codex: {step}"
        return f"Codex refuses: {step}"

    def items(self, lines: list[str]) -> list[tuple[int, int, int]]:
        """Each key or table: the start of the comments before it, its first line, its end."""
        items: list[tuple[int, int, int]] = []
        begin, inside, table = 0, False, False
        for number, line in enumerate(lines):
            quotes = line.count('"""') % 2 == 1
            if not inside and (line.startswith("#") or not line.strip()):
                inside = quotes and not line.startswith("#")
                continue
            if inside or (table and not line.startswith("[")):
                items[-1] = (*items[-1][:2], number + 1)
            else:
                items.append((begin, number, number + 1))
                table = line.startswith("[")
            begin = number + 1
            inside = inside != quotes
        return items

    # ── What the user does ───────────────────────────────────────────────────

    def edit(self) -> str:
        name = self.random.choice(NAMES)
        damaged = self.halfway - {"hooks.json"}
        if damaged and self.random.random() < 0.7:  # The user sees half of a file.
            name = min(damaged)
        if name == "hooks.json":
            return self.edit_hooks()
        if self.random.random() < 0.05:
            self.path(name).unlink(missing_ok=True)
            self.halfway.discard(name)
            return f"the user deletes {name}"
        text = self.read(name).decode("utf-8", "surrogateescape")
        lines = text.splitlines(keepends=True)
        step = self.random.choice(
            [
                "add",
                "add",
                "add",
                "delete",
                "delete",
                "change",
                "line ends",
                "cut",
                "empty",
                "twice" if self.private else "add",
                *["without marks", "without marks", "move", "move"] * (name == "AGENTS.md"),
            ]
        )
        place = self.random.randrange(len(lines) + 1)
        if step == "add":
            if place and not lines[place - 1].endswith("\n"):
                lines[place - 1] += "\n"
            lines.insert(place, self.piece(name))
        elif step == "delete" and lines:
            del lines[place - 1 : place - 1 + self.random.randrange(1, 4)]
        elif step == "change" and lines:
            line = lines[place - 1]
            body = line.rstrip("\r\n")
            changed = body.replace("true", "false") if "true" in body else f"{body} # {self.word()}"
            lines[place - 1] = changed + line[len(body) :]
        elif step == "line ends":
            end = self.random.choice(["\n", "\r\n"])
            lines = [re.sub("\r?\n", end, line) for line in lines]
        elif step == "cut":  # The end is deleted. A stopped write looks like this too.
            lines = ["".join(lines)[: self.random.randrange(len(text) + 1)]]
        elif step == "empty":
            lines = []
        elif step == "without marks":  # The user makes our section a part of the own text.
            marks = ("tokenpak-companion:", "# TokenPak Companion")
            lines = [line for line in lines if not any(mark in line for mark in marks)]
        elif step == "move":  # A line of our section goes under a heading of the user.
            ours = [line for line in lines if line.strip() in GUIDANCE]
            if ours:
                lines.remove(line := self.random.choice(ours))
                lines = [f"# {self.word()}\n", line.strip() + "\n", "\n", *lines]
        elif step == "twice" and name == "config.toml":
            lines.append("\n" * (not text.endswith("\n")) + self.block())
        self.put(name, "".join(lines).encode("utf-8", "surrogateescape"))
        return f"the user, {name}: {step}"

    def edit_hooks(self) -> str:
        document = self.document()
        if document is None:
            self.put("hooks.json", self.first("hooks.json"))
            return "the user, hooks.json: a new file"
        step = self.random.choice(["add", "add", "add", "remove", "broken", "both", "equal names"])
        events = document["hooks"]
        groups = events.setdefault(self.random.choice(EVENTS), [])
        if step == "add":
            groups.insert(self.random.randrange(len(groups) + 1), self.group())
        elif step == "both" and any(hooks._own_commands(document)):
            command = next(hooks._own_commands(document))[1]
            handler = {"type": "command", "command": command, "commandWindows": self.word()}
            if os.name == "nt":
                handler.update(command=self.word(), commandWindows=command)
            groups.append({"hooks": [handler]})
        elif step == "remove":
            for event in list(events):
                events[event] = events[event][1:]
        document["hooks"] = {event: groups for event, groups in events.items() if groups}
        text = json.dumps(document)
        if step == "broken":
            text += f"{self.word()},"
        elif step == "equal names":
            text = f'{{"description": "{self.word()}", {text[1:]}'
        self.put("hooks.json", text.encode())
        return f"the user, hooks.json: {step}"

    def document(self) -> dict | None:
        try:
            return json.loads(self.read("hooks.json").decode("utf-8-sig"))
        except ValueError:
            return None

    # ── TokenPak ─────────────────────────────────────────────────────────────

    def launch(self) -> str:
        """The steps of a start that write files of Codex, in their order."""
        config = self.path("config.toml")
        _files.clear(config)
        if config.exists() and self.private:
            data = config.read_bytes()
            new = sh._sanitized_config(data)
            if new is None:
                return "refused"
            if new != data:
                atomic_write_bytes(config, new)
        hooks._suppress_unstable_warning(self.home)
        hooks._install_hooks(codex_home=self.home)
        agents_md._install_agents_md(codex_home=self.home)
        if self.private:
            skills.install_skills()
            skills._configure_skills(config)
        return ""

    def clean(self) -> str:
        """The steps of an uninstall that write files of Codex, for a stop in one of them."""
        for name in NAMES:
            list(_files.report(self.path(name)))
        cleaners = (
            uninstall.clean_hooks_json,
            uninstall._clean_selected_skills_config,
            uninstall.clean_agents_md,
        )
        for cleaner, name in zip(cleaners, ("hooks.json", "config.toml", "AGENTS.md")):
            if name == "config.toml" and not self.private:
                continue
            with contextlib.suppress(ValueError):  # Then the uninstall says that a file stays.
                cleaner(self.path(name))
        return ""

    def uninstall(self) -> str:
        uninstall._run_home(self.home)
        return ""

    def permissions(self) -> str:
        """``tokenpak permissions``: only these two settings can change."""
        tier = self.random.choice([*permissions.CODEX_TIER_TO_SETTINGS, None])
        keys = ("approval_policy", "sandbox_mode")
        there = self.path("config.toml").exists()
        before, backup = self.read("config.toml"), self.read("config.toml.bak")
        self.changes = dict(permissions.CODEX_TIER_TO_SETTINGS.get(tier) or dict.fromkeys(keys))
        result = permissions.apply_codex_tier(tier) if tier else permissions.reset_codex_tier()
        if not result.ok:
            self.changes = {}
            assert self.read("config.toml") == before, self.story()
        changed = there and self.read("config.toml") != before
        assert self.read("config.toml.bak") == (before if changed else backup), self.story()
        return f"{tier} {result.summary}"

    def default_on(self) -> str:
        plan = CodexHarnessAdapter().plan(harness.EditPlanRequest("http://127.0.0.1:59999"))
        with contextlib.suppress(harness.HarnessError, OSError):
            harness.apply_edit_plan(plan)
            return ""
        return "refused"

    def default_off(self) -> str:
        """The record stays for each text of ours that stays, and the report names it."""
        recorded = harness.list_applied_harness_adapters()
        recorded += harness.list_preserved_harness_entries()
        result = harness.revert_adapter_state("codex")
        failed = [outcome for outcome in result.outcomes if outcome.status == "failed"]
        text = self.read("AGENTS.md").decode("utf-8", "replace")
        if recorded and not failed:
            ours = "Use TokenPak companion MCP tools" in " ".join(text.split())
            parts = ("tokenpak-companion:", "## TokenPak Companion", "vault_search")
            left = harness.list_preserved_harness_entries()
            assert left or not ours, self.story("AGENTS.md", b"", text.encode())
            assert not left or ours or any(part in text for part in parts), self.story()
        return str([(outcome.status, outcome.detail) for outcome in result.outcomes])

    def hard(self) -> str:
        """The complete ``tokenpak uninstall --hard``, without other clients and proxies."""
        output = io.StringIO()
        with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(output):
            for name in ("_unroute_settings", "_stop_proxy", "_check_no_proxy"):
                patch.setattr(command, name, lambda: ("noop", ""))
            patch.setattr(command, "_routing_status", lambda **_: ("active", ""))
            patch.setattr(command, "_find_local_routes", lambda: [])
            patch.setattr(command._installation, "removal_command", lambda: None)
            command.run_uninstall(hard=True, yes=True, output_json=True)
        self.receipt = {line["op"]: line for line in json.loads(output.getvalue())["operations"]}
        print(output.getvalue())
        return ""

    def tokenpak(self, step: Callable[[], str], stop: int = 0) -> str:
        for name in self.linked:
            if self.path(name).exists():
                (self.other / name).unlink(missing_ok=True)
                os.link(self.path(name), self.other / name)
        before = {name: (self.read(name), self.copies(name)) for name in NAMES}
        output, times = io.StringIO(), self.times()
        self.changes = {}
        with pytest.MonkeyPatch.context() as patch:
            state = _prepare(patch, self, stop)
            patch.setenv("TOKENPAK_CODEX_SESSION_MODE", self.mode)
            if self.named or step in (self.default_on, self.default_off):
                patch.setenv("CODEX_HOME", str(self.home))
            patch.setattr(permissions, "_codex_config_path", lambda: self.path("config.toml"))
            result = ""
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                with contextlib.suppress(Stopped):
                    result = step()
        self.later([path for path, time in self.times().items() if times.get(path) != time])
        self.said = output.getvalue()
        what = f"TokenPak: {step.__name__}{f' stopped at {stop}' if state.dead else ''} {result}"
        self.log.append(what)
        for name in NAMES:
            self.check(name, *before[name], stopped=state.dead)
            if state.dead and self.read(name) != before[name][0]:
                self.halfway.add(name)
            elif not any(copy.suffix == ".new" for copy in self.copies(name)):
                self.halfway.discard(name)
        return result if not state.dead else "stopped"

    # ── Checks ───────────────────────────────────────────────────────────────

    def check(self, name: str, old: bytes, copies: dict[Path, bytes], *, stopped: bool) -> None:
        new, left = self.read(name), self.copies(name)
        # A last line without a line end gets one before our lines, and an uninstall removes it.
        # So nobody can know if TokenPak or the user made the line end before our first line.
        files = [old, new, *left.values(), *copies.values()]
        files = [CHANGEABLE.sub(b"", data.removeprefix(b"\xef\xbb\xbf")) for data in files]
        last = {data.rpartition(b"\n")[2].rstrip(b"\r") for data in files}
        last |= {line for data in files for line in BEFORE_BLOCK.findall(data)}

        def texts(data: bytes) -> list[bytes]:
            """The lines of the user with their line ends, or only the words in hooks.json."""
            if name == "hooks.json":
                return WORD.findall(data)
            # TokenPak can change or remove these settings, but not the comment behind one.
            lines = CHANGEABLE.sub(b"", data.removeprefix(b"\xef\xbb\xbf")).split(b"\n")
            lines = [line for line in lines if WORD.search(line)]
            return [line.rstrip(b"\r") if line.rstrip(b"\r") in last else line for line in lines]

        before, after = texts(old), texts(new)
        kept = {text for data in left.values() for text in texts(data)}
        # A copy has the only text just when its name ends with ``.new``.
        only = [texts(data) for copy, data in copies.items() if copy.suffix == ".new"]
        need = set(before).union(*only)
        assert need <= set(after) | kept, self.story(name, old, new)
        if stopped:
            return
        completed = [texts(data) for data in copies.values()]
        allowed = [before, *(completed if name in self.halfway else [])]
        kept_whole = name == "hooks.json" and any(old == data for data in left.values())
        assert after in allowed or kept_whole, self.story(name, old, new)
        if name == "config.toml" and after == before:
            with contextlib.suppress(ValueError):
                expected, theirs = self.settings(old)
                expected.update(self.changes)
                expected = {key: value for key, value in expected.items() if value is not None}
                assert self.settings(new) == (expected, theirs), self.story(name, old, new)

    def settings(self, data: bytes) -> tuple[dict, list]:
        document = tomllib.loads(data.decode())
        # A start adds the first one, and removes the other one from a private home.
        document.pop("suppress_unstable_features_warning", None)
        document.pop("sqlite_home", None)
        entries = document.get("skills", {}).get("config", [])
        paths = [str(self.skills / name) for name in ("alpha", "beta")]
        ours = [
            {**path, **on}
            for path in ({}, *({"path": p} for p in paths))
            for on in ({}, {"enabled": True})
        ]
        rest = [entry for entry in entries if entry not in ours]
        document.pop("skills", None)
        return document, rest

    def check_launch(self) -> None:
        text = LONG_VALUE.sub("", self.read("config.toml").decode())
        assert (
            not self.private
            or (text.count(BEGIN + "\n"), text.count(END + "\n")) in {(1, 1)}
            or ("\r\n" in text and text.count(BEGIN) == text.count(END) == 1)
            or "stays as it is" in self.said
            or f"{BEGIN} #" in text
            or f"{END} #" in text
        ), self.story()
        first = {name: self.read(name) for name in NAMES}
        self.tokenpak(self.launch)
        assert {name: self.read(name) for name in NAMES} == first, self.story()

    def check_uninstall(self) -> None:
        text = LONG_VALUE.sub("", self.read("config.toml").decode()) if self.private else ""
        for name in ("alpha", "beta"):
            if json.dumps(str(self.skills / name)) in text:
                assert f"the entry for {name}" in self.said, self.story()
        for mark in (BEGIN, END, SETTING):
            for line in text.split("\n"):
                if mark in line and WORD.search(line.encode()) is None:
                    assert "[!!] skills config" in self.said or mark in self.said, self.story()
        document = self.document()
        if document is None:
            assert "invalid JSON" in self.said or not self.read("hooks.json"), self.story()
        elif any(hooks._own_commands(document)):
            assert "manually" in self.said or "stays as it is" in self.said, self.story()
        text = self.read("AGENTS.md").decode("utf-8-sig", "replace")
        agents = text.replace("\r", "").split("\n")
        if agents_md._HEADING in agents:
            assert "kept the TokenPak section" in self.said, self.story()
        elif any(line in GUIDANCE for line in agents):
            says = ("because the marks of TokenPak", "the marked TokenPak section is still in")
            assert any(part in self.said for part in says), self.story()
        heading, begin = "", "<!-- tokenpak-companion:begin"
        # All text between two marks is in our section, also a heading of the user.
        text = re.sub(f"{begin}.*?companion:end -->", "", "\n".join(agents), flags=re.DOTALL)
        for line in text.split("\n"):
            if line.startswith(("# ", "## ", begin)):
                heading = line
            elif line in GUIDANCE and "TokenPak Companion" not in heading:
                ours = heading == "## Output style" or heading.startswith(begin)
                assert ours or "because the marks of TokenPak" in self.said, self.story()
        for name in NAMES:
            for copy in self.copies(name):
                assert f"left {copy}" in self.said, self.story()
        first = {name: self.read(name) for name in NAMES}
        self.tokenpak(self.uninstall)
        assert {name: self.read(name) for name in NAMES} == first, self.story()

    def story(self, name: str = "", old: bytes = b"", new: bytes = b"") -> str:
        now = [f"{file}: {self.read(file)!r}" for file in NAMES]
        return "\n".join([*self.log, name, repr(old), "=== now ===", repr(new), *now, self.said])

    def live(self, steps: int) -> None:
        for _ in range(steps):
            chosen = self.random.random()
            if chosen < 0.25:
                self.log.append(self.codex())
            elif chosen < 0.5:
                self.log.append(self.edit())
            elif chosen < 0.62:
                step = self.random.choice([self.launch, self.clean, self.permissions])
                self.tokenpak(step, stop=self.random.randrange(1, 25))
            elif chosen < 0.7:
                self.tokenpak(self.permissions)
            elif chosen < 0.8:
                self.tokenpak(self.random.choice([self.default_on, self.default_off]))
            elif chosen < 0.92:
                if self.tokenpak(self.launch) == "":
                    self.check_launch()
            else:
                self.tokenpak(self.uninstall)
                self.check_uninstall()
        self.tokenpak(self.uninstall)
        self.check_uninstall()
        self.check_there_and_back()
        self.check_hard()

    def check_hard(self) -> None:
        """A private home goes just when it has nothing of the user. No home keeps another one."""
        theirs, empty = self.homes / "workspaces" / "theirs", self.homes / "sessions" / "empty"
        for home in (theirs, empty):
            home.mkdir(parents=True)
            hooks._suppress_unstable_warning(home)
            hooks._install_hooks(codex_home=home)
            agents_md._install_agents_md(codex_home=home)
        note = theirs / "notes.md"
        note.write_text(self.word(), encoding="utf-8")
        words = {word for file in self.files() for word in WORD.findall(file.read_bytes())}
        self.tokenpak(self.hard)
        assert not empty.exists(), self.story()
        if "Rollback incomplete" in self.said:  # The user deletes all text of ours.
            self.put("AGENTS.md", b"\n".join(WORD.findall(self.read("AGENTS.md"))))
            self.tokenpak(self.hard)
        assert not harness.list_preserved_harness_entries(), self.story()
        assert note.exists() and str(note) in self.receipt[f"Delete {theirs}"]["detail"]
        there = {word for file in self.files() for word in WORD.findall(file.read_bytes())}
        assert there == words, self.story()
        if self.private and self.home.exists():
            assert str(self.home) in self.receipt[f"Delete {self.home}"]["detail"], self.story()
            assert self.files(), self.story()

    def files(self) -> list[Path]:
        return [file for file in self.home.rglob("*") if file.is_file() and file.name[:4] != ".tok"]

    def check_there_and_back(self) -> None:
        """A start and an uninstall change no byte of a file without our lines."""
        before = {name: self.read(name) for name in NAMES}
        setting = SETTING.encode()
        if any(mark.encode() in before["config.toml"] for mark in (BEGIN, END, "sqlite_home")):
            return
        if self.tokenpak(self.launch) or "stays as it is" in self.said:
            return
        self.tokenpak(self.uninstall)
        for name in ("config.toml", "AGENTS.md"):
            old, new = before[name], self.read(name)
            if name == "config.toml" and new.count(setting) > old.count(setting):
                new = re.sub(re.escape(setting) + rb"\r?\n", b"", new, count=1)
            # A file with only blanks goes together with our section.
            if old.removeprefix(b"\xef\xbb\xbf").strip():
                assert new.rstrip(b"\r\n") == old.rstrip(b"\r\n"), self.story(name, old, new)


class _State:
    dead = False
    count = 0


def _prepare(patch: pytest.MonkeyPatch, life: Life, stop: int) -> _State:
    """End the process at the change of a file with the number *stop*. Then nothing works."""
    state = _State()

    def tick() -> bool:
        state.count += 1
        if state.dead or state.count == stop:
            state.dead = True
        return state.dead

    def ends(real: Callable) -> Callable:
        def call(*args, **options):
            if tick():
                raise Stopped
            return real(*args, **options)

        return call

    def fill(stream, data: bytes) -> None:
        if tick():
            stream.write(data[: life.random.randrange(len(data) + 1)])
            stream.flush()
            raise Stopped
        stream.write(data)
        stream.flush()
        if tick():
            raise Stopped

    def opened(name, mode="r", *args, **options):
        if state.dead:
            raise Stopped
        stream = open(name, mode, *args, **options)
        if mode == "wb" and tick():
            stream.close()
            raise Stopped
        return stream

    replace = os.replace

    def replaced(old, new, **options):
        if Path(new).name in life.busy and Path(new).parent == life.home:
            raise OSError(errno.EBUSY, "Device or resource busy")
        replace(old, new, **options)

    patch.setattr(_parts, "_REST_SECONDS", 0.0)
    patch.setattr(_parts, "_fill", fill)
    patch.setattr(_parts, "open", opened, raising=False)
    patch.setattr(os, "replace", ends(replaced))
    for module, name in ((os, "rename"), (os, "unlink"), (tempfile, "mkstemp")):
        patch.setattr(module, name, ends(getattr(module, name)))
    return state


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    prepare_environment(tmp_path, monkeypatch)
    return tmp_path


def prepare_environment(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user = root / "user"
    bundled = root / "bundled"
    user.mkdir()
    for name in ("alpha", "beta"):
        (bundled / name).mkdir(parents=True)
        (bundled / name / "SKILL.md").write_text(f"# {name}\n")
    for name, value in {
        "HOME": user,
        "USERPROFILE": user,
        "TOKENPAK_HOME": root / "tpk",
        "TOKENPAK_COMPANION_JOURNAL_DIR": root / "journal",
        "PATH": "",
        # On Windows, the programs of npm are found there without PATH.
        "APPDATA": user / "AppData" / "Roaming",
        "LOCALAPPDATA": user / "AppData" / "Local",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", bundled)
    # Only a power failure needs it, and with it a life takes some seconds.
    monkeypatch.setattr(os, "fsync", lambda _: None)
    skills.install_skills()


@pytest.mark.parametrize("seed", range(24))
def test_a_random_life_loses_no_text_of_the_user(root: Path, seed: int) -> None:
    Life(seed, root).live(12)
