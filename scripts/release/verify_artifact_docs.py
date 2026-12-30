# SPDX-License-Identifier: Apache-2.0
"""Local checks of trusted TokenPak archives against their source and guides.

Install the wheel and sdist directly in two separate clean virtual environments
first. Supply independent SHA-256 pins and the last public wheel. This offline
check cannot establish recency, download provenance or promotion approval.
Only fixed smoke cases execute installed code, in disposable homes. The checked
Markdown examples are data. The output must be a new path.
"""

from __future__ import annotations

import argparse
import configparser
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

GUIDES = (
    "README.md",
    "docs/quickstart.md",
    "docs/getting-started.md",
    "docs/DEPLOYMENT.md",
    "docs/faq.md",
    "docs/guides/proxy-setup.md",
    "docs/guides/recipes.md",
    "docs/onboarding.md",
    "docs/telemetry.md",
    "docs/guides/telemetry.md",
    "docs/teacher-pack-builder.md",
    "docs/BETA_ONBOARDING.md",
    "docs/EXAMPLES.md",
    "docs/KNOWN_LIMITATIONS.md",
    "docs/MIGRATION_GUIDE.md",
    "docs/cache.md",
    "docs/claude-code-integration.md",
    "docs/companion-mcp.md",
    "docs/compression.md",
    "docs/configuration/memory-optimization.md",
    "docs/configuration/proxy-auth.md",
    "docs/errors.md",
    "docs/first-receipt.md",
    "docs/guides/dashboard-per-mode.md",
    "docs/guides/dispatch.md",
    "docs/guides/enterprise/deployment.md",
    "docs/guides/enterprise/security-architecture.md",
    "docs/guides/recipe-sdk.md",
    "docs/guides/reconcile-costs.md",
    "docs/guides/team-server.md",
    "docs/guides/value-proof.md",
    "docs/index.md",
    "docs/install-guide.md",
    "docs/integrations/anthropic.md",
    "docs/integrations/google-gemini.md",
    "docs/integrations/openai.md",
    "docs/monitoring.md",
    "docs/oauth-routing.md",
    "docs/observability.md",
    "docs/receipt-v1.md",
    "docs/recipe-sdk.md",
    "docs/sdk-request-fidelity.md",
    "docs/tokenpak-guard.md",
    "docs/troubleshooting.md",
    "docs/updating.md",
    "examples/cli_usage/README.md",
)
SCRIPTS = {"tokenpak": "tokenpak.cli:main", "tokenpak-main": "tokenpak.cli.main:main"}
OFFLINE_SCRIPTS = {
    "tokenpak-repair": "tokenpak._offline_repair:main",
    "tokenpak-history": "tokenpak._offline_history:main",
}
# Named here, not read from the table, so that a changed table cannot hide one.
SOURCE_ONLY_ADAPTERS = ("langchain-tokenpak",)
ARCHIVED_ADAPTERS = (
    "autogen-tokenpak",
    "crewai-tokenpak",
    "langfuse-tokenpak",
    "llamaindex-tokenpak",
    "tokenpak-agents",
)
SOURCE_ONLY = (*SOURCE_ONLY_ADAPTERS, "tokenpak-local", "tokenpak-vectordb")
UNPUBLISHED = (*SOURCE_ONLY, *ARCHIVED_ADAPTERS)


def _installs_unpublished(text):
    """The unpublished names that a command installs by name. A source path is fine."""
    text = re.sub(r"\\\r?\n", " ", text)
    tool = r"(?i)\b(?:pip[3x]?|uvx?|poetry)\b[^\n\x60]*(?<![\w./\\-])"
    return [
        name
        for name in UNPUBLISHED
        if re.search(tool + name.replace("-", "[-_.]") + r"(?![\w-])", text)
    ]


def _adapter_table(text):
    """Require one row in the known form, with the known status, for each adapter."""
    known = {
        **dict.fromkeys(SOURCE_ONLY_ADAPTERS, "In-repo (not yet published to PyPI"),
        **dict.fromkeys(ARCHIVED_ADAPTERS, "Inactive / Archived"),
    }
    rows = [line for line in text.splitlines() if "|" in line][2:]
    for name, status in known.items():
        form = rf"\| \*\*\[{name}\]\(\./{name}/\)\*\* \|[^|]+\| {re.escape(status)}[^|]*\|"
        _require(
            sum(bool(re.fullmatch(form, row)) for row in rows) == 1,
            f"packages/README.md needs one row for {name}: {status}",
        )
    _require(len(rows) == len(known), "packages/README.md has an unknown or duplicate row")


def _expected_scripts(paths):
    """The two main commands, and each offline command whose module is in ``paths``."""
    found = dict(SCRIPTS)
    for name, target in OFFLINE_SCRIPTS.items():
        if target.split(":")[0].replace(".", "/") + ".py" in paths:
            found[name] = target
    return found


def _offline_guide(text, tools=OFFLINE_SCRIPTS):
    """Check only fixed shapes and return parsed commands for installed parser verification."""
    allowed = {
        ("tokenpak-repair",),
        ("tokenpak-repair", "--client", "aider"),
        ("tokenpak-repair", "--client", "continue"),
        ("tokenpak-repair", "--client", "aider", "--confirm", "PREVIEW_ID"),
        ("tokenpak-repair", "--client", "continue", "--confirm", "PREVIEW_ID"),
        ("tokenpak-repair", "--client", "cursor"),
        ("tokenpak-repair", "--client", "cursor", "--confirm", "PREVIEW_ID"),
        ("tokenpak-history", "--store", "canonical"),
        (
            "tokenpak-history",
            "--store",
            "canonical",
            "--record",
            "PENDING_ID",
            "--confirm",
            "PREVIEW_ID",
        ),
    }
    allowed = {command for command in allowed if command[0] in tools}
    found = set()
    commands = []
    issues = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        candidates = (
            [line]
            if line.startswith("tokenpak-")
            else re.findall(r"\x60(tokenpak-[^\x60]+)\x60", line)
        )
        for example in candidates:
            try:
                command = tuple(shlex.split(example))
            except ValueError:
                command = ()
            if command not in allowed:
                issues.append(f"docs/offline-repair.md:{number} review offline example")
            else:
                found.add(command)
                commands.append((f"docs/offline-repair.md:{number}", command[0], list(command[1:])))
    if any(item not in found for item in allowed if len(item) > 1):
        issues.append("docs/offline-repair.md missing preview or confirmation")
    return commands, issues


VERSION = r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}"
SHA = r"[a-f0-9]{40}"


def _require(ok, detail):
    if not ok:
        raise ValueError(detail)


def _git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], timeout=60)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _pin(path, expected):
    _require(re.fullmatch(r"[a-f0-9]{64}", expected), f"invalid pin for {path.name}")
    _require(_digest(path.read_bytes()) == expected, f"SHA-256 mismatch for {path.name}")
    return {"filename": path.name, "sha256": expected}


def _metadata(data, version, requires_python=None):
    msg = BytesParser().parsebytes(data)
    _require(
        msg.get_all("Name") == ["tokenpak"] and msg.get_all("Version") == [version],
        "incorrect package or version metadata",
    )
    if requires_python is not None:
        _require(
            msg.get_all("Requires-Python") == [requires_python],
            "review Python support",
        )
    return msg


def _glob_to_regex(pattern):
    """Compile a segment-aware POSIX path glob supporting `*`, `?`, and `**`."""
    parts = pattern.split("/")
    out = []
    for idx, seg in enumerate(parts):
        if seg == "**":
            out.append(".*" if idx == len(parts) - 1 else "(?:.*/)?")
            continue
        buf = []
        for ch in seg:
            if ch == "*":
                buf.append("[^/]*")
            elif ch == "?":
                buf.append("[^/]")
            else:
                buf.append(re.escape(ch))
        out.append("".join(buf))
        if idx < len(parts) - 1:
            out.append("/")
    return re.compile("^" + "".join(out) + "$")


def _required_payload(tracked, pyproject):
    """Derive the authoritative distributable files under tokenpak/ from Git + pyproject.toml."""
    setuptools_cfg = pyproject.get("tool", {}).get("setuptools", {})
    find_cfg = setuptools_cfg.get("packages", {}).get("find", {})
    includes = find_cfg.get("include")
    excludes = find_cfg.get("exclude", [])
    pkg_data_raw = setuptools_cfg.get("package-data", {}).get("tokenpak")
    _require(
        isinstance(includes, list)
        and bool(includes)
        and isinstance(excludes, list)
        and isinstance(pkg_data_raw, list)
        and bool(pkg_data_raw),
        "pyproject.toml missing setuptools package discovery or package-data configuration",
    )
    pkg_data = [_glob_to_regex(pat) for pat in pkg_data_raw]

    def _excluded(pkg_dir):
        parts = pkg_dir.replace("/", ".").split(".")
        return any(
            fnmatch.fnmatchcase(".".join(parts[:i]), pat)
            for i in range(1, len(parts) + 1)
            for pat in excludes
        )

    def _included(pkg_dir):
        dotted = pkg_dir.replace("/", ".")
        return any(fnmatch.fnmatchcase(dotted, pat) for pat in includes)

    required = {"tokenpak/__init__.py", "tokenpak/version.json"}
    for filename in tracked:
        if not filename.startswith("tokenpak/"):
            continue
        parent = PurePosixPath(filename).parent.as_posix()
        if _excluded(parent):
            continue
        if filename.endswith(".py"):
            if _included(parent):
                required.add(filename)
        elif any(rx.match(filename[len("tokenpak/") :]) for rx in pkg_data):
            required.add(filename)
    return required


def _published(path):
    match = re.fullmatch(rf"tokenpak-({VERSION})-py3-none-any\.whl", path.name)
    _require(match, "invalid baseline wheel name")
    version = match[1]
    with zipfile.ZipFile(path) as archive:
        header = f"tokenpak-{version}.dist-info/METADATA"
        _require(archive.namelist().count(header) == 1, "invalid baseline metadata")
        _metadata(archive.read(header), version)
    return version


def _source(revision, filename, data, tracked):
    if filename == "tokenpak/telemetry/data/pricing_catalog.json":
        # setup.py materializes this one Git symlink from its canonical target.
        _require(
            _git("show", f"{revision}:{filename}") == b"../../models/data/seed_catalog.json",
            "pricing catalog alias changed",
        )
        filename = "tokenpak/models/data/seed_catalog.json"
    git_blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    _require(tracked.get(filename) == git_blob, f"source mismatch for {filename}")


def _archives(wheel, sdist, revision, release, pyproject, requires_python):
    version = release["tokenpak_version"]
    base = f"tokenpak-{version}"
    _require(
        wheel.name == f"{base}-py3-none-any.whl" and sdist.name == f"{base}.tar.gz",
        "artifact names differ from source version",
    )
    tracked = {}
    for record in _git("ls-tree", "-rz", revision).split(b"\0"):
        if record:
            header, filename = record.decode().split("\t", 1)
            tracked[filename] = header.split()[2]
    required = _required_payload(tracked, pyproject)
    payload = {}
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        _require(len(set(names)) == len(names), "duplicate wheel member")
        meta = f"{base}.dist-info/"
        _metadata(archive.read(meta + "METADATA"), version, requires_python)
        entries = configparser.ConfigParser(interpolation=None)
        entries.read_string(archive.read(meta + "entry_points.txt").decode())
        _require(
            dict(entries["console_scripts"]) == _expected_scripts(tracked),
            "console names or aliases changed",
        )
        for name in names:
            _require(
                name.startswith(("tokenpak/", meta))
                and ".." not in name.split("/")
                and "\\" not in name,
                f"unexpected wheel member {name}",
            )
            if name.startswith("tokenpak/") and not name.endswith("/"):
                data = archive.read(name)
                _source(revision, name, data, tracked)
                payload[name] = _digest(data)
        _require(
            json.loads(archive.read("tokenpak/version.json")) == release
            and "tokenpak/__init__.py" in payload,
            "wheel version receipt differs from source",
        )
        missing = sorted(required - set(payload))
        _require(not missing, f"missing required package files: {', '.join(missing[:5])}")

    seen = set()
    with tarfile.open(sdist, "r|gz") as archive:
        for item in archive:
            if item.isdir():
                continue
            root, _, name = item.name.partition("/")
            _require(
                item.isfile()
                and root == base
                and name
                and name not in seen
                and ".." not in name.split("/")
                and "\\" not in name
                and not name.startswith("/"),
                f"unexpected source archive member {item.name}",
            )
            seen.add(name)
            if name == "PKG-INFO":
                _metadata(archive.extractfile(item).read(), version, requires_python)
            elif name.startswith("tokenpak/"):
                _require(
                    _digest(archive.extractfile(item).read()) == payload.get(name),
                    f"source archive differs from wheel for {name}",
                )
            elif name in {"pyproject.toml", "setup.py", "README.md"}:
                _source(revision, name, archive.extractfile(item).read(), tracked)
    _require(
        set(payload) | {"PKG-INFO", "pyproject.toml", "setup.py", "README.md"} <= seen,
        "incomplete source archive",
    )
    _require(
        _expected_scripts(payload) == _expected_scripts(tracked),
        "missing recovery entry point payload",
    )
    return payload


# What can stand before a command: a prompt, sudo, env and variables, also of PowerShell.
_VALUE = r"""(?:"[^"\x60]*"|'[^'\x60]*'|[^\s;&|"'\x60]*)"""
_LEAD = (
    r"(?:\$\s+|sudo\s+|env\s+|uv\s+run\s+(?=tokenpak)|ExecStart=(?=/)"
    rf"|[A-Za-z_]\w*={_VALUE}\s+|\$env:\w+\s*=\s*{_VALUE}\s*;\s*)*"
)
# A list for Compose or Docker: ["CMD", "tokenpak", "status"].
_LIST = re.compile(r'\[\s*(?:"CMD"\s*,\s*)?"tokenpak"\s*,[^\]]*\]?')
_FOLDER = r"(?:[\w.~/-]*/)?"
_PYTHON = (
    rf"(?:{_FOLDER}python(?:3(?:\.\d+)?)?|py)(?:\s+-(?!m\b)[\w.]+)*"
    r"\s+-m\s+(?=(?:pip|tokenpak)\s)"
)
_COMMAND = rf"(?:{_PYTHON})?{_FOLDER}(?:pip[3x]?|uv|npm|tokenpak(?:-main)?)\s+"
# The command and a word after it, or a module of the package. Not an import, a folder
# in the home, or the name of a service or container.
_LOOKS = re.compile(
    r"(?<![\w.@:=-])(?<!from )(?<!~/)(?<!-u )(?<!name )"
    r"tokenpak(?:-main)?(?:\.exe)?[\"']?[ \t]+[a-z-]|-m\s+tokenpak\.\w"
)


def _examples(path, text, adapters, unchecked=None):
    """Extract command lines and inline examples. Never evaluate Markdown.

    ``unchecked`` gets each line with something else that looks like a TokenPak command.
    """
    examples, errors = [], []
    cleaned = removal = fenced = False
    pending = ""
    lines = text.splitlines()
    for number, original in enumerate(lines, 1):
        if not pending:
            location = f"{path}:{number}"
        line = pending + original.strip()
        pending = ""
        if line.endswith("\\"):
            pending = line[:-1] + " "
            continue
        if line.startswith(("~~~", "\x60\x60\x60")):
            cleaned = False
            fenced = not fenced
        elif not fenced and line.count("\x60") % 2 and "".join(lines[number : number + 1]).strip():
            pending = line + " "  # Inline code can go over the end of a line.
            continue
        direct = re.sub("^" + _LEAD, "", line)
        if re.match(_COMMAND, direct):
            commands, rest = [direct], ""
        else:
            inline = rf"\x60{_LEAD}({_COMMAND}[^\x60]+)\x60"
            commands, rest = re.findall(inline, line), re.sub(inline, "", line)
        for found in _LIST.findall(line):
            try:
                words = [word for word in json.loads(found) if word != "CMD"]
                commands.append(shlex.join(words))
            except (TypeError, ValueError):
                rest += " tokenpak list"  # Report it.
        # `uv run` with options: this check does not know where its command starts.
        rest += "".join(c for c in commands if re.match(r"uv\s+run\s", c))
        if unchecked is not None and _LOOKS.search(rest):
            unchecked.append(f"{location} {line}")
        for command in commands:
            try:
                words = shlex.split(re.sub("^" + _PYTHON, "", command), comments=True)
            except ValueError:
                errors.append(f"{location} malformed command")
                continue
            if words[:2] == ["uv", "pip"]:
                words = words[1:]
            tool, args = words[0].rsplit("/", 1)[-1], words[1:]
            if tool in SCRIPTS and args:
                if args[-1] == "2>&1":
                    args = args[:-1]
                if any(re.search(r"[;|&]", arg) for arg in args):
                    errors.append(f"{location} compound example needs review")
                    continue
                # A plain trailing redirection is a shell operation, not a CLI argument.
                if len(args) >= 3 and args[-2] in {">", ">>"} and not args[-1].startswith("-"):
                    args = args[:-2]
                examples.append((location, args))
                if command == direct and args == ["uninstall", "--soft"]:
                    cleaned = True
            elif tool in {"pip", "pip3", "pipx", "uv", "npm"}:
                if "uninstall" in args and "tokenpak" in args:
                    removal = True
                    if not cleaned:
                        errors.append(f"{location} undo routing before package removal")
                    cleaned = False
                if "install" in args:
                    packages = {"tokenpak"} if tool == "npm" else set(adapters)
                    if any(re.split(r"[@=<>\[]", arg)[0] in packages for arg in args):
                        errors.append(f"{location} installation claims an unpublished package")
        if not cleaned and re.search(r"\bsystemctl\s+stop\s+tokenpak\b", direct):
            errors.append(f"{location} undo routing before stopping the proxy")
    if pending:
        errors.append(f"{path} unfinished continuation")
    if path == "docs/DEPLOYMENT.md" and not removal:
        errors.append(f"{path} no package removal example to verify")
    if not examples:
        errors.append(f"{path} no CLI examples checked")
    return examples, errors


def _name_lists(value):
    """Whether this is a filled object of filled lists of different names in plain text."""
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(names, list)
            and bool(names)
            and all(isinstance(name, str) and name.isascii() and name.strip() for name in names)
            and len(set(names)) == len(names)
            for names in value.values()
        )
    )


def _probe(python, artifact, pin, version, requires_python, payload, examples, offline_examples=()):
    helper = Path(__file__).resolve().with_name("_installed_claims.py")
    with tempfile.TemporaryDirectory(prefix="tp-qualify-") as directory:
        env = {
            key: directory
            for key in (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
                "TMPDIR",
                "XDG_DATA_HOME",
                "XDG_CONFIG_HOME",
                "XDG_CACHE_HOME",
            )
        }
        if "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        env["PATH"] = str(python.absolute().parent)
        request = {
            "artifact": str(artifact.resolve()),
            "sha256": pin["sha256"],
            "version": version,
            "requires_python": requires_python,
            "payload": payload,
            "scripts": _expected_scripts(payload),
            "examples": [args for _, args in examples],
            "offline_examples": [[tool, *args] for _, tool, args in offline_examples],
        }
        raw = subprocess.check_output(
            [str(python.absolute()), "-I", "-B", str(helper)],
            env=env,
            cwd=directory,
            input=json.dumps(request).encode(),
            timeout=180,
        )
    report = json.loads(raw)
    _require(isinstance(report, dict), "missing installed report")
    _require(
        _name_lists(report["setting_precedence"]) and _name_lists(report["supported_combinations"]),
        "invalid installed probe response",
    )
    prefix = Path(report.pop("prefix")).resolve()
    unsupported = report.pop("unsupported")
    count = report["examples_checked"]
    expected_count = len(examples) + len(offline_examples)
    python_version = report["python"]
    _require(
        prefix == python.absolute().parent.parent.resolve()
        and isinstance(python_version, str)
        and re.fullmatch(r"3\.1[1-3]\.[0-9]+", python_version)
        and isinstance(report["system"], str)
        and report["system"].isascii()
        and report["system"]
        and report["guard_flat_low_to_high"]
        in (
            ["spend_guard", "tip_spend_guard"],
            ["spend_guard", "tip_spend_guard", "tokenpak_guard"],
        )
        and type(count) is int
        and count == expected_count
        and isinstance(unsupported, list)
        and all(type(i) is int and 0 <= i < expected_count for i in unsupported)
        and isinstance(report["errors"], list),
        "invalid installed probe response",
    )
    return report, unsupported


def verify(args):
    revision = args.revision
    _require(re.fullmatch(SHA, revision), "requires a full source commit")
    _require(
        _git("rev-parse", f"{revision}^{{commit}}").decode().strip() == revision, "invalid commit"
    )
    pins = {
        role: _pin(getattr(args, role), getattr(args, role + "_sha256"))
        for role in ("wheel", "sdist", "published_wheel")
    }
    published = _published(args.published_wheel)
    line = published.rsplit(".", 1)[0] + ".x"
    _require(
        args.wheel_python.absolute().parent.parent.resolve()
        != args.sdist_python.absolute().parent.parent.resolve(),
        "install the archives in separate environments",
    )
    hashes = {}

    def read(path):
        data = _git("show", f"{revision}:{path}")
        hashes[path] = _digest(data)
        return data.decode()

    release = json.loads(read("version.json"))
    version = release["tokenpak_version"]
    _require(isinstance(version, str) and re.fullmatch(VERSION, version), "invalid source version")
    docs = release["pinned_docs_revision"]
    _require(
        isinstance(docs, str) and re.fullmatch(rf"v{VERSION}-docs@{SHA}", docs),
        "invalid pinned docs revision",
    )
    tag = "v" + version
    local = _git("tag", "--list", tag).decode().strip()
    tagged = _git("rev-parse", f"refs/tags/{tag}^{{commit}}").decode().strip() if local else None
    errors = (
        [] if tagged == revision else [f"{tag} missing locally or points to a different commit"]
    )
    pyproject = tomllib.loads(read("pyproject.toml"))
    requires_python = pyproject.get("project", {}).get("requires-python")
    _require(requires_python == ">=3.11", "review Python support")
    payload = _archives(args.wheel, args.sdist, revision, release, pyproject, requires_python)
    workflow = read(".github/workflows/release.yml")
    matrix = re.search(r"(?m)^\s*python-version:\s*(\[.*\])", workflow)
    _require(
        matrix
        and json.loads(matrix[1]) == ["3.11", "3.12", "3.13"]
        and re.search(r"(?m)^\s*shape:\s*\[slim, dev, full\]\s*$", workflow),
        "review test matrix",
    )
    _adapter_table(read("packages/README.md"))
    for name in UNPUBLISHED:
        path = f"packages/{name}/README.md"
        for found in _installs_unpublished(read(path)):
            errors.append(f"{path} installs the unpublished name {found}")
    npm = {}
    for location in ("sdk", "packages/tokenpak-js"):
        package = json.loads(read(location + "/package.json"))
        _require(package["name"] == "tokenpak" and package["private"] is True, "review npm scope")
        npm[location] = package["name"]
    security = read("SECURITY.md")
    minor = published.rsplit(".", 1)[0]
    supported = re.findall(r"(?m)^\|\s*([\d.]+x)\b[^|]*\|\s*✅", security)
    unsupported_rows = re.findall(r"(?m)^\|\s*<\s*([\d.]+)\b[^|]*\|\s*❌", security)
    # The commit of a minor release already names its own line, before it is public.
    if not any(
        supported == [f"{own}.x"] and unsupported_rows in ([], [own])
        for own in (minor, version.rsplit(".", 1)[0])
    ):
        errors.append(f"SECURITY.md expected only {line} per supplied public wheel")
    roadmap = read("docs/roadmap.md")
    roadmap_versions = re.findall(rf"(?m)^##\s+Latest published release:\s+v({VERSION})\b", roadmap)
    if roadmap_versions != [published]:
        errors.append(
            f"docs/roadmap.md expected latest published release v{published} per supplied public wheel"
        )
    examples, unchecked = [], []
    for path in GUIDES:
        parsed, issues = _examples(path, read(path), UNPUBLISHED, unchecked)
        examples.extend(parsed)
        errors.extend(issues)
    offline_commands = []
    if _expected_scripts(payload) != SCRIPTS:
        offline_commands, offline_issues = _offline_guide(
            read("docs/offline-repair.md"), _expected_scripts(payload)
        )
        errors.extend(offline_issues)
    all_examples = [(loc, "tokenpak", argv) for loc, argv in examples] + list(offline_commands)
    installations = {}
    for role in ("wheel", "sdist"):
        report, unsupported = _probe(
            getattr(args, role + "_python"),
            getattr(args, role),
            pins[role],
            version,
            requires_python,
            payload,
            examples,
            offline_commands,
        )
        installations[role] = report
        report["unsupported_examples"] = [
            f"{all_examples[i][0]} {all_examples[i][1]}"
            + (f" {shlex.join(all_examples[i][2])}" if all_examples[i][2] else "")
            for i in unsupported
        ]
        if report["errors"] or unsupported:
            errors.append(f"{role} failed installed checks or documentation examples")
    return {
        "schema": 1,
        "scope": "local only, no publication or promotion evidence",
        "tag": tag,
        "local_tag_revision": tagged,
        "revision": revision,
        "version": version,
        "artifacts": pins,
        "caller_supplied_public_version": published,
        "supported_minor": line,
        "release_python_matrix": json.loads(matrix[1]),
        "release_install_shapes": ["slim", "dev", "full"],
        "requires_python": requires_python,
        "installed": installations,
        "distribution": "tokenpak",
        "scripts": _expected_scripts(payload),
        "source_only": {"python": list(SOURCE_ONLY), "npm": npm},
        "archived": {"python": list(ARCHIVED_ADAPTERS)},
        "general_home_precedence": ["TOKENPAK_HOME", "populated ~/.tpk", "populated ~/.tokenpak"],
        "general_read_fallback": ["existing ~/.tpk", "existing ~/.tokenpak", "~/.tpk"],
        "synthetic_cases": [
            "home precedence",
            "migration preview and apply",
            "Claude routing preview and soft removal",
            *(f"{name} preview" for name in OFFLINE_SCRIPTS if name in _expected_scripts(payload)),
        ],
        "new_install": "~/.tpk",
        "docs_revision": docs,
        "source_sha256": hashes,
        "examples_checked_per_install": len(all_examples),
        "unchecked_examples": unchecked,
        "errors": errors,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--revision", required=True)
    for role in ("published-wheel", "wheel", "sdist"):
        parser.add_argument("--" + role, type=Path, required=True)
        parser.add_argument("--" + role + "-sha256", required=True)
    for role in ("wheel", "sdist"):
        parser.add_argument("--" + role + "-python", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = verify(args)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, sort_keys=True, indent=2)
            stream.write("\n")
        for example in report["unchecked_examples"]:
            print(f"looks like a command and is not checked: {example}", file=sys.stderr)
        print(*report["errors"], sep="\n", file=sys.stderr)
        return 1 if report["errors"] else 0
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.SubprocessError,
        tarfile.TarError,
        zipfile.BadZipFile,
        configparser.Error,
    ) as exc:
        print(f"artifact qualification unavailable: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
