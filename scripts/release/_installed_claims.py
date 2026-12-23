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


def _accepts(parser, args):
    """Parse examples as data. Never dispatch a command taken from a guide."""
    if args in (["--version"], ["-V"], ["--json"]):
        return True
    # argparse can exit successfully on --help before seeing an invalid flag.
    if any(arg in ("--help", "-h") for arg in args):
        if len(args) == 1:
            return True
        if args[-1] not in ("--help", "-h"):
            return False
        for word in args[:-1]:
            choices = next(
                (a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
                {},
            )
            if word not in choices:
                return False
            parser = choices[word]
        return True
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            parser.parse_args(args)
        except (SystemExit, argparse.ArgumentError):
            return False
    return True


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
    history = json.loads(_call(scripts["tokenpak-history"], "--store", "canonical"))
    _check(
        client["proxy"] == client["retention"] == "untouched"
        and client["routes"]
        == [{"client": name, "status": "absent"} for name in ("aider", "continue")]
        and history["status"] == "preview"
        and history["eligible"] == {}
        and history["removed"] == 0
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
    failures = [
        index
        for index, args in enumerate(request["examples"])
        if args[0] in pro_only or not _accepts(parser, args)
    ]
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
    # Import tokenpak.cli.main last. Python binds the submodule to its parent.
    for name in ("tokenpak", "tokenpak-main"):
        if _call(scripts[name], "--version") != "tokenpak " + request["version"]:
            errors.append(f"{name} version differs")
    print(
        json.dumps(
            {
                "prefix": sys.prefix,
                "python": platform.python_version(),
                "system": platform.system(),
                "guard_flat_low_to_high": GUARD_SECTIONS,
                "examples_checked": len(request["examples"]),
                "unsupported": failures,
                "errors": errors,
            }
        )
    )


if __name__ == "__main__":
    main()
