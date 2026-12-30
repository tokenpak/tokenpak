# SPDX-License-Identifier: Apache-2.0
"""Private subprocess for verify_artifact_docs. Run only in a disposable home."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import io
import json
import os
import platform
import sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname


def _offline(event, args):
    # Migration normally probes a local proxy. Rehearse with no reachable service.
    if event in {"subprocess.Popen", "os.exec", "os.posix_spawn"}:
        raise FileNotFoundError("no client executables in the disposable home")
    if event.startswith("socket.") or event in {"os.system", "os.kill"}:
        raise OSError("offline artifact qualification")


def _check(ok, detail):
    if not ok:
        raise ValueError(detail)


def _installed(request):
    prefix = Path(sys.prefix).resolve()
    _check(prefix != Path(sys.base_prefix).resolve(), "requires a clean virtual environment")
    dist = importlib.metadata.distribution("tokenpak")
    _check(dist.version == request["version"], "installed metadata version differs")
    _check(
        dist.metadata.get_all("Requires-Python") == [request["requires_python"]],
        "installed Requires-Python metadata differs",
    )
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    url = urlsplit(direct.get("url", ""))
    info = direct.get("archive_info")
    _check(
        url.scheme == "file"
        and not url.netloc
        and Path(url2pathname(url.path)).resolve() == Path(request["artifact"])
        and isinstance(info, dict),
        "requires a direct local install of this exact archive",
    )
    # uv can omit hashes for a local file. Compare every installed payload byte too.
    pinned = request["sha256"]
    _check(
        isinstance(info.get("hashes", {}), dict)
        and info.get("hashes", {}).get("sha256", pinned) == pinned
        and info.get("hash", f"sha256={pinned}") == f"sha256={pinned}",
        "installed archive digest differs",
    )
    root = Path(dist.locate_file("tokenpak")).resolve()
    _check(root.is_relative_to(prefix), "package outside the virtual environment")
    payload = {
        path.relative_to(root.parent).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    _check(payload == request["payload"], "installed files differ from release archives")
    entries = [ep for ep in dist.entry_points if ep.group == "console_scripts"]
    scripts = {ep.name: ep for ep in entries}
    _check(
        len(entries) == len(scripts)
        and {name: ep.value for name, ep in scripts.items()} == request["scripts"],
        "installed console entry points differ",
    )
    import tokenpak

    _check(
        Path(tokenpak.__file__).resolve() == root / "__init__.py"
        and tokenpak.__version__ == dist.version,
        "imported package differs from the installation",
    )
    return scripts


class _ParsedValid(Exception):
    """Raised by parse-only sentinels immediately after downstream argument validation."""


_MISSING = object()
_ACTION_ATTRS = (
    "dest",
    "nargs",
    "option_strings",
    "default",
    "required",
    "const",
    "type",
    "choices",
)


_STDLIB_ACTIONS = tuple(
    cls
    for cls in (
        argparse._StoreAction,
        argparse._StoreConstAction,
        argparse._StoreTrueAction,
        argparse._StoreFalseAction,
        argparse._AppendAction,
        argparse._AppendConstAction,
        argparse._CountAction,
        argparse._HelpAction,
        argparse._VersionAction,
        argparse._SubParsersAction,
        argparse._ExtendAction,
        getattr(argparse, "BooleanOptionalAction", None),
    )
    if cls is not None
)


def _validate_and_collect_subparsers(parser, seen=None, ancestors=None, used_dests=None):
    """Verify exact stdlib argparse parser/action types and collect all `_SubParsersAction` nodes.

    Returns `(subparser_actions, used_dests)` or `None` if any custom/untrusted parser,
    action subclass, instance method override, or cyclic parser graph is present
    (fail closed without mutating any class or instance).
    """
    if seen is None:
        seen = set()
    if ancestors is None:
        ancestors = set()
    if used_dests is None:
        used_dests = set()
    parser_id = id(parser)
    if parser_id in ancestors:
        return None
    if parser_id in seen:
        return [], used_dests
    if type(parser) is not argparse.ArgumentParser:
        return None
    if any(callable(getattr(argparse.ArgumentParser, key, None)) for key in parser.__dict__):
        return None
    actions = getattr(parser, "_actions", None)
    defaults = getattr(parser, "_defaults", None)
    opt_actions = getattr(parser, "_option_string_actions", None)
    if type(actions) is not list or type(defaults) is not dict or type(opt_actions) is not dict:
        return None
    for key in defaults:
        if isinstance(key, str):
            used_dests.add(key)
    ancestors.add(parser_id)
    subparsers = []
    validated_action_ids = set()
    try:
        for action in actions:
            action_type = type(action)
            if not any(action_type is cls for cls in _STDLIB_ACTIONS):
                return None
            if any(callable(getattr(action_type, key, None)) for key in action.__dict__):
                return None
            validated_action_ids.add(id(action))
            if any(getattr(action, attr, _MISSING) is _MISSING for attr in _ACTION_ATTRS):
                return None
            if not isinstance(action.option_strings, (list, tuple)):
                return None
            if isinstance(action.dest, str):
                used_dests.add(action.dest)
            if action.nargs == argparse.REMAINDER and action_type is not argparse._StoreAction:
                return None
            if action_type is argparse._SubParsersAction:
                choices = action.choices
                if (
                    type(choices) is not dict
                    or getattr(action, "_name_parser_map", _MISSING) is not choices
                ):
                    return None
                subparsers.append(action)
                visited_children = set()
                for child in choices.values():
                    child_id = id(child)
                    if child_id in ancestors:
                        return None
                    if child_id in visited_children:
                        continue
                    visited_children.add(child_id)
                    result = _validate_and_collect_subparsers(child, seen, ancestors, used_dests)
                    if result is None:
                        return None
                    subparsers.extend(result[0])
        if any(id(action) not in validated_action_ids for action in opt_actions.values()):
            return None
    finally:
        ancestors.discard(parser_id)
    seen.add(parser_id)
    return subparsers, used_dests


def _parse_with_captured_subparsers(parser, subparser_actions, used_dests, args):
    """Parse `args` with temporary instance-only unique dests on stdlib `_SubParsersAction`s."""
    saved = []
    temp_dests = {}
    idx = 0
    try:
        for action in subparser_actions:
            while True:
                candidate = f"__tpk_subparser_{idx}__"
                idx += 1
                if candidate not in used_dests:
                    used_dests.add(candidate)
                    break
            saved.append((action, action.dest, action.default))
            temp_dests[id(action)] = candidate
            action.dest = candidate
            action.default = argparse.SUPPRESS
        ns = parser.parse_args(args)
    finally:
        for action, orig_dest, orig_default in reversed(saved):
            action.dest = orig_dest
            action.default = orig_default

    current = parser
    seen_walk = {id(current)}
    path = []
    while True:
        sp_actions = [a for a in current._actions if type(a) is argparse._SubParsersAction]
        chosen = None
        for sp in sp_actions:
            temp_dest = temp_dests[id(sp)]
            if hasattr(ns, temp_dest):
                value = getattr(ns, temp_dest)
                if value not in sp.choices:
                    return None
                chosen = (value, sp.choices[value])
                break
        if chosen is None:
            if any(sp.required for sp in sp_actions):
                return None
            return ns, tuple(path), current
        next_parser = chosen[1]
        if id(next_parser) in seen_walk:
            return None
        seen_walk.add(id(next_parser))
        path.append(chosen[0])
        current = next_parser


def _validate_creds_args(remainder):
    """Validate `tokenpak creds ...` via the installed creds CLI without dispatching I/O."""
    if not remainder:
        return True
    sub, *rest = remainder
    if sub in ("list", "ls", "doctor"):
        return not rest
    if sub in ("test", "remove", "rm"):
        return len(rest) == 1 and not rest[0].startswith("-")
    if sub not in ("route", "add"):
        return False
    if sub == "add" and not rest:
        return True

    from tokenpak.creds import cli as creds_cli
    from tokenpak.creds import router as creds_router

    def _stop_valid(*_args, **_kwargs):
        raise _ParsedValid()

    saved = (
        creds_router.select,
        creds_cli.discover_all,
        creds_cli.store.add,
        creds_cli.store.remove,
        creds_cli._prompt,
        creds_cli._prompt_secret,
    )
    creds_router.select = _stop_valid
    creds_cli.discover_all = lambda: []
    creds_cli.store.add = _stop_valid
    creds_cli.store.remove = _stop_valid
    creds_cli._prompt = lambda label, default="", required=False: default or "placeholder"
    creds_cli._prompt_secret = lambda label, required=False: "placeholder"
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return creds_cli.main(list(remainder)) == 0
            except _ParsedValid:
                return True
    finally:
        (
            creds_router.select,
            creds_cli.discover_all,
            creds_cli.store.add,
            creds_cli.store.remove,
            creds_cli._prompt,
            creds_cli._prompt_secret,
        ) = saved


def _validate_claude_args(ns, remainder):
    """Validate TokenPak-owned `claude` flags and reject unverified client passthrough."""
    from tokenpak import _cli_core as cli_core

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            budget = getattr(ns, "budget", None)
            if budget is not None:
                cli_core._parse_companion_budget(str(budget), "claude")
            rest = cli_core._claude_namespace_from_tail(list(remainder))
        except SystemExit:
            return False
    return not rest.args


def _validate_codex_args(ns, remainder):
    """Validate TokenPak-owned `codex` flags/subcommands and reject unverified passthrough."""
    from tokenpak import _cli_core as cli_core

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            budget = getattr(ns, "budget", None)
            if budget is not None:
                cli_core._parse_companion_budget(str(budget), "codex")
            rest = cli_core._codex_namespace_from_tail(list(remainder))
            if rest.budget is not None:
                cli_core._parse_companion_budget(str(rest.budget), "codex")
        except SystemExit:
            return False
    install_only = bool(getattr(ns, "install_only", False) or rest.install_only)
    receipt_only = bool(getattr(ns, "receipt_only", False) or rest.receipt_only)
    receipt_out = rest.receipt_out or getattr(ns, "receipt_out", None)
    run_id = rest.run_id or getattr(ns, "run_id", None)
    if receipt_only and (not (receipt_out and run_id) or install_only):
        return False
    forwarded = list(rest.args)
    if not forwarded:
        return True
    if forwarded[0] == "doctor":
        return all(tok == "--refresh-rates" for tok in forwarded[1:])
    if forwarded[0] == "uninstall":
        return len(forwarded) == 1
    return False


def _validate_gemini_args(ns, remainder):
    """Validate TokenPak-owned `gemini` flags/subcommands and reject unverified passthrough."""
    from tokenpak import _cli_core as cli_core
    from tokenpak.companion.gemini import clients as gemini_clients
    from tokenpak.companion.gemini import doctor as gemini_doctor
    from tokenpak.companion.gemini import uninstall as gemini_uninstall

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            budget = getattr(ns, "budget", None)
            if budget is not None:
                budget = cli_core._parse_companion_budget(str(budget), "gemini")
            rest = cli_core._gemini_namespace_from_tail(list(remainder))
            if rest.budget is not None:
                budget = rest.budget
            client = rest.client if rest.client is not None else getattr(ns, "client", None)
            install_only = bool(getattr(ns, "install_only", False) or rest.install_only)
            before, native = list(rest.args), list(rest.native_args)
            if before and before[0] in ("doctor", "uninstall"):
                if budget is not None or install_only:
                    return False
                sub_args = [*before[1:], *(["--", *native] if native else [])]
                parse_fn = (
                    gemini_doctor._parse_args
                    if before[0] == "doctor"
                    else gemini_uninstall._parse_args
                )
                selected, stop = parse_fn(sub_args)
                if stop not in (None, 0):
                    return False
                gemini_clients.normalize_client_choice(selected or client, allow_all=True)
                return True
            if before or native:
                return False
            gemini_clients.normalize_client_choice(client, allow_all=install_only)
            return True
        except (SystemExit, ValueError):
            return False


def _validate_remainder_command(path, ns, remainder):
    """Validate REMAINDER-forwarded subcommands; fail closed on unverified remainders."""
    if path == ("creds",):
        return _validate_creds_args(remainder)
    if path == ("claude",):
        return _validate_claude_args(ns, remainder)
    if path == ("codex",):
        return _validate_codex_args(ns, remainder)
    if path == ("gemini",):
        return _validate_gemini_args(ns, remainder)
    return not remainder


def _accepts(parser, args, *, verified_top_flags=frozenset(), allow_empty=False):
    """Parse examples as data. Never dispatch a command taken from a guide."""
    if not args and not allow_empty:
        return False
    validated = _validate_and_collect_subparsers(parser)
    if validated is None:
        return False
    subparser_actions, used_dests = validated
    if len(args) == 1 and args[0] in verified_top_flags:
        return True
    # argparse can exit successfully on --help before seeing an invalid flag.
    if any(arg in ("--help", "-h") for arg in args):
        if args[-1] not in ("--help", "-h"):
            return False
        for word in args[:-1]:
            choices = next(
                (a.choices for a in parser._actions if type(a) is argparse._SubParsersAction),
                {},
            )
            if word not in choices:
                return False
            parser = choices[word]
        return any(args[-1] in action.option_strings for action in parser._actions)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            parsed = _parse_with_captured_subparsers(parser, subparser_actions, used_dests, args)
        except SystemExit as exc:
            return (
                exc.code == 0
                and len(args) == 1
                and any(
                    args[0] in action.option_strings and isinstance(action, argparse._VersionAction)
                    for action in parser._actions
                )
            )
        except (argparse.ArgumentError, AttributeError):
            return False
    if parsed is None:
        return False
    ns, path, subparser = parsed
    remainder_actions = [
        action for action in subparser._actions if action.nargs == argparse.REMAINDER
    ]
    if remainder_actions:
        remainder = list(getattr(ns, remainder_actions[0].dest, ()) or ())
        return _validate_remainder_command(path, ns, remainder)
    return True


class _CapturedParser(Exception):
    def __init__(self, parser):
        super().__init__()
        self.parser = parser


def _capture_entry_parser(entry):
    """Capture an entry point's ArgumentParser without executing any command body."""
    func = entry.load()
    module = sys.modules.get(getattr(func, "__module__", ""))
    builder = getattr(module, "build_parser", None) if module is not None else None
    if callable(builder):
        built = builder()
        if isinstance(built, argparse.ArgumentParser):
            return built
    original = argparse.ArgumentParser.parse_args
    saved_argv = sys.argv

    def _intercept(self, *args, **kwargs):
        raise _CapturedParser(self)

    argparse.ArgumentParser.parse_args = _intercept
    sys.argv = [entry.name, "--help"]
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                func()
            except _CapturedParser as captured:
                return captured.parser
            except SystemExit:
                return None
    finally:
        argparse.ArgumentParser.parse_args = original
        sys.argv = saved_argv
    return None


def _check_offline_examples(scripts, offline_examples):
    """Verify documented offline recovery commands against their installed parsers."""
    parsers = {}
    failures = []
    for index, command in enumerate(offline_examples):
        if not command:
            failures.append(index)
            continue
        tool, *args = command
        if tool not in scripts:
            failures.append(index)
            continue
        if tool not in parsers:
            parsers[tool] = _capture_entry_parser(scripts[tool])
        parser = parsers[tool]
        if parser is None:
            failures.append(index)
            continue
        if not _accepts(parser, args, allow_empty=True):
            failures.append(index)
    return failures


def _call(entry, *argv):
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
        sys.argv = [entry.name, *argv]
        try:
            result = entry.load()()
        except SystemExit as exc:
            result = exc.code
    _check(result in (0, None), f"{entry.name} {' '.join(argv)} exited {result}")
    return output.getvalue().strip()


def _supported_combinations():
    """The clients of ``tokenpak integrate``, for each platform that the package supports.

    No client has a platform limit of its own in the package. This is what the
    package declares, not a test on each platform.
    """
    from tokenpak.cli.commands.integrate import INTEGRATIONS
    from tokenpak.platform.process import _SUPPORTED_PLATFORMS

    clients = [item.key for item in INTEGRATIONS]
    return {name: clients for name in _SUPPORTED_PLATFORMS}


def _setting_precedence(home):
    """The order of the sources of a setting, highest first, as the installed proxy reads them.

    Nothing here names an order. Each source gets its own value for one setting.
    The source that wins is noted and removed, and the setting is read again.
    """
    from tokenpak.core import config_loader
    from tokenpak.proxy import config

    folder = home / "precedence"
    folder.mkdir()
    in_home, named = folder / "config.yaml", folder / "named.yaml"
    in_home.write_text("mode: from-file\nprofile: transparent\n", encoding="utf-8")
    named.write_text("mode: from-named-file\n", encoding="utf-8")
    variables = {"TOKENPAK_MODE": "from-variable", "TOKENPAK_PROFILE": "aggressive"}

    def without_setting():
        in_home.write_text("profile: transparent\n", encoding="utf-8")

    # The value of each source, its name, and how to remove it.
    sources = {
        "from-variable": ("variable of the setting", lambda: os.environ.pop("TOKENPAK_MODE")),
        "aggressive": ("TOKENPAK_PROFILE", lambda: os.environ.pop("TOKENPAK_PROFILE")),
        "from-file": ("configuration file", without_setting),
        "transparent": ("profile in the configuration file", in_home.unlink),
        "hybrid": ("built-in default", lambda: None),
    }

    def read():
        config_loader._config = None
        config.ACTIVE_PROFILE = config._select_profile()
        return config._cfg("mode", "hybrid", "TOKENPAK_MODE", str)

    changed = ("TOKENPAK_HOME", "TOKENPAK_CONFIG", *variables)
    saved = {key: os.environ.pop(key, None) for key in changed}
    try:
        os.environ["TOKENPAK_HOME"] = str(folder)
        os.environ["TOKENPAK_CONFIG"] = str(named)
        _check(read() == "from-named-file", "TOKENPAK_CONFIG does not name the file")
        del os.environ["TOKENPAK_CONFIG"]
        os.environ.update(variables)
        order = []
        while sources:
            value = read()
            _check(value in sources, f"unexpected source of a setting: {value}")
            name, remove = sources.pop(value)
            remove()
            order.append(name)
    finally:
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value
        read()
    return {
        "configuration_file": ["file in TOKENPAK_CONFIG", "config.yaml in the TokenPak home"],
        "setting": order,
    }


def _smoke(entry, home):
    """Only fixed actions below can run, against in-memory examples or scratch files."""
    from tokenpak import _paths

    canonical = home / ".tpk"
    legacy = home / ".tokenpak"
    override = home / "override"

    def expect(path):
        _check(_paths.home() == path and _paths.write_home() == path, "home precedence changed")

    expect(canonical)
    legacy.mkdir(exist_ok=True)
    canonical.mkdir(exist_ok=True)
    contents = b"port: 9876\n"
    source = legacy / "config.yaml"
    target = canonical / "config.yaml"
    source.write_bytes(contents)
    expect(legacy)
    os.environ["TOKENPAK_HOME"] = "  ~/override  "
    expect(override)
    del os.environ["TOKENPAK_HOME"]
    preview = json.loads(_call(entry, "home", "migrate", "--dry-run", "--json"))
    _check(
        preview.get("applied") is False
        and preview.get("outcome") == "planned"
        and not target.exists()
        and not preview.get("idle_check_error"),
        "invalid migration preview",
    )
    applied = json.loads(_call(entry, "home", "migrate", "--apply", "--json"))
    _check(
        applied.get("applied") is True
        and applied["outcome"] == "complete"
        and source.read_bytes() == target.read_bytes() == contents,
        "legacy migration incomplete",
    )
    expect(canonical)
    # No clients or proxies are started. Only the known synthetic route should be undone.
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(exist_ok=True)
    route = "http://127.0.0.1:8766"
    saved = {
        "env": {"KEEP": "user", "ANTHROPIC_BASE_URL": route, "TOKENPAK_INSTALLED_BASE_URL": route}
    }
    settings.write_text(json.dumps(saved), encoding="utf-8")
    before = json.loads(_call(entry, "uninstall", "--soft", "--dry-run", "--json"))
    _check(
        before["dry_run"] is True and json.loads(settings.read_text(encoding="utf-8")) == saved,
        "uninstall preview changed client routing",
    )
    result = json.loads(_call(entry, "uninstall", "--soft", "--json"))
    _check(
        result["mode"] == "soft"
        and result["dry_run"] is False
        and result["errors"] == 0
        and json.loads(settings.read_text(encoding="utf-8")) == {"env": {"KEEP": "user"}}
        and target.read_bytes() == contents,
        "client route or state incorrect after soft removal",
    )


def _empty_previews(scripts, home):
    """Unrelated settings and retention must be untouched in an empty profile."""
    if "tokenpak-repair" not in scripts:
        return
    before = set(home.rglob("*"))
    client = json.loads(_call(scripts["tokenpak-repair"]))
    history = None
    if "tokenpak-history" in scripts:
        history = json.loads(_call(scripts["tokenpak-history"], "--store", "canonical"))
    _check(
        client["proxy"] == client["retention"] == "untouched"
        and client["routes"]
        == [{"client": name, "status": "absent"} for name in ("aider", "continue")]
        and (
            "tokenpak-history" not in scripts
            or (history["status"], history["eligible"], history["removed"]) == ("preview", {}, 0)
        )
        and set(home.rglob("*")) == before,
        "offline previews changed state or returned unsupported output",
    )


def main():
    home = Path.cwd()
    _check(
        home == Path.home() and not any(home.iterdir()) and "TOKENPAK_HOME" not in os.environ,
        "requires an empty disposable home",
    )
    sys.addaudithook(_offline)
    request = json.load(sys.stdin)
    scripts = _installed(request)
    _empty_previews(scripts, home)
    from tokenpak import _cli_core
    from tokenpak.core.config_loader import GUARD_SECTIONS, guard_settings

    parser = _cli_core.build_parser()
    pro_only = getattr(_cli_core, "PRO_COMMANDS", ())
    errors = []
    legacy = ("spend_guard", "tip_spend_guard")
    _check(
        tuple(GUARD_SECTIONS) in (legacy, (*legacy, "tokenpak_guard")), "unexpected guard aliases"
    )
    for i, name in enumerate(GUARD_SECTIONS):
        values = {key: {"enabled": key == name} for key in reversed(GUARD_SECTIONS[: i + 1])}
        _check(guard_settings(values).get("enabled") is True, "guard precedence differs")
    try:
        _smoke(scripts["tokenpak"], home)
    except (ValueError, OSError, KeyError) as exc:
        errors.append(f"synthetic checks failed: {exc}")
    precedence = _setting_precedence(home)
    # Import tokenpak.cli.main last. Python binds the submodule to its parent.
    version_ok = True
    for name in ("tokenpak", "tokenpak-main"):
        if _call(scripts[name], "--version") != "tokenpak " + request["version"]:
            errors.append(f"{name} version differs")
            version_ok = False
    verified_top_flags = frozenset({"--version"}) if version_ok else frozenset()
    failures = [
        index
        for index, args in enumerate(request["examples"])
        if not args
        or args[0] in pro_only
        or not _accepts(parser, args, verified_top_flags=verified_top_flags)
    ]
    offline_examples = request.get("offline_examples", [])
    offset = len(request["examples"])
    failures.extend(offset + idx for idx in _check_offline_examples(scripts, offline_examples))
    print(
        json.dumps(
            {
                "prefix": sys.prefix,
                "python": platform.python_version(),
                "system": platform.system(),
                "guard_flat_low_to_high": GUARD_SECTIONS,
                "setting_precedence": precedence,
                "supported_combinations": _supported_combinations(),
                "examples_checked": len(request["examples"]) + len(offline_examples),
                "unsupported": failures,
                "errors": errors,
            }
        )
    )


if __name__ == "__main__":
    main()
