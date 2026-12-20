# SPDX-License-Identifier: Apache-2.0
"""How TokenPak was installed here, and the command that updates or removes it.

An update changes ``tokenpak`` in its environment, and a dependency only if the new
version needs that. ``uv tool upgrade`` does more: it makes the environment the same
as uv's own record. So it can put an older version back, and it removes or replaces
packages that the user added, such as TokenPak Pro.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from tokenpak._python_spawn import python_module_command

_PACKAGE = "tokenpak"
_PRO = "tokenpak-paid"

_TEMPORARY = "This is a temporary environment of uvx."

#: A word that cmd and PowerShell take as it is.
_PLAIN = re.compile(r"[\w:\\/.=@~+-]+")


@dataclass(frozen=True)
class PackageCommand:
    """The command for the package, and why TokenPak must not run it itself.

    A problem without a command means that no command helps now.
    """

    manager: str  # "uv tool", "uvx", "pipx", "uv pip" or "pip"
    command: tuple[str, ...]
    problem: str = ""
    #: Variables that name the folder with this installation. There can be others.
    variables: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """The command as the user can type it."""
        if os.name != "nt":
            return shlex.join(self.command)
        words = [word if _PLAIN.fullmatch(word) else f'"{word}"' for word in self.command]
        return ("& " if self._needs_powershell else "") + " ".join(words)

    @property
    def advice(self) -> str:
        """What the user must do. Empty if there is nothing to run."""
        if not self.command:
            return ""
        shell = " in PowerShell" if self._needs_powershell else ""
        return f"{self.first}Run this yourself{shell} when this command has ended: {self.text}"

    @property
    def first(self) -> str:
        """What must come before the command. Mostly empty."""
        return "".join(
            f"Set {name} to {folder}. "
            for name, folder in self.variables.items()
            if not _same_folder(_usual_folder(name), folder)
        )

    @property
    def _needs_powershell(self) -> bool:
        # A first word in quotes is a text there, so it needs "&". For cmd that is an error.
        return os.name == "nt" and not all(_PLAIN.fullmatch(word) for word in self.command[:1])


def manager() -> str:
    """The program that made the environment of this process."""
    environment = Path(sys.prefix)
    temporary = re.fullmatch(r"(archive|builds|environments)-v\d+", environment.parent.name)
    if temporary and (environment.parent.parent / "CACHEDIR.TAG").exists():
        return "uvx"
    # TokenPak can also be a guest in the environment of another tool.
    if environment.name == _PACKAGE:
        if (environment / "uv-receipt.toml").exists():
            return "uv tool"
        in_pipx = environment.parts[-3:-1] == ("pipx", "venvs")
        if in_pipx or (environment / "pipx_metadata.json").exists():
            return "pipx"
    # uv makes environments without pip.
    if importlib.util.find_spec("pip") is None and shutil.which("uv"):
        return "uv pip"
    return "pip"


def update_command(target: str | None) -> PackageCommand:
    """How to install version *target*. None means that nobody knows the new version."""
    name = manager()
    if name == "uvx":
        again = ("uvx", f"{_PACKAGE}@latest")
        return PackageCommand(name, again, _TEMPORARY)
    if _is_checkout():
        return PackageCommand(
            name, (), "TokenPak runs from a source folder (pip install -e). Update this folder."
        )
    if pro := _pro():
        version, needs = pro
        if target is None:
            return PackageCommand(
                name,
                (),
                f"PyPI did not answer, so TokenPak cannot tell if the new version works with "
                f"TokenPak Pro {version}. Try again later.",
            )
        if not needs.contains(target, prereleases=True):
            return PackageCommand(
                name,
                _install(name, f"=={target}"),
                f"TokenPak Pro {version} needs tokenpak{needs}, so it does not work with {target}. "
                f"Get the TokenPak Pro release for {target} first, and install it directly after "
                "this command, as its README says.",
                _folder(name),
            )
    return PackageCommand(name, _install(name), _running_program("replace", name), _folder(name))


def _install(name: str, version: str = "") -> tuple[str, ...]:
    """The command for the newest version, or for one *version* such as ``==1.2.3``."""
    package = f"{_PACKAGE}{version}"
    if name in ("uv tool", "uv pip"):
        # uv reads `uv.toml` from the current folder, where a project can name its own
        # index. `--upgrade` would also update each dependency, as far as TokenPak allows.
        where = ("--directory", sys.prefix, "--python", sys.executable)
        newest = () if version else ("--upgrade-package", _PACKAGE)
        return ("uv", "pip", "install", *where, *newest, package)
    if name == "pipx":
        if version:
            return ("pipx", "runpip", _PACKAGE, "install", package)
        return ("pipx", "upgrade", _PACKAGE)
    return (*python_module_command("pip"), "install", *(() if version else ("--upgrade",)), package)


def removal_command() -> PackageCommand:
    """How to remove the package."""
    name = manager()
    if name == "uvx":
        return PackageCommand(name, (), f"{_TEMPORARY} uv removes it with its cache.")
    pro = _pro()
    packages = (_PACKAGE, _PRO) if pro else (_PACKAGE,)
    commands = {
        # These two remove the whole environment of the tool.
        "uv tool": ("uv", "tool", "uninstall", _PACKAGE),
        "pipx": ("pipx", "uninstall", _PACKAGE),
        "uv pip": ("uv", "pip", "uninstall", "--python", sys.executable, *packages),
    }
    command = commands.get(name) or (*python_module_command("pip"), "uninstall", "-y", *packages)
    if pro:
        problem = f"TokenPak Pro {pro[0]} is installed too, and this command removes both."
    else:
        problem = _running_program("remove", name)
    variables = _folder(name) or ({"UV_TOOL_DIR": _tools()} if name == "uv tool" else {})
    return PackageCommand(name, command, problem, variables)


def _tools() -> str:
    """The folder in which uv or pipx has this environment."""
    return str(Path(sys.prefix).parent)


def _folder(name: str) -> dict[str, str]:
    """pipx takes the installation in the folder of the shell, which can be another one."""
    return {"PIPX_HOME": str(Path(_tools()).parent)} if name == "pipx" else {}


def _usual_folder(variable: str) -> str:
    """The folder that a new command uses without our help. Empty if we cannot know it."""
    chosen = os.environ.get(variable)
    if chosen or variable != "UV_TOOL_DIR":
        return chosen or ""
    if os.name != "nt":
        data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        return os.path.join(data, "uv", "tools")
    uv = os.path.join(os.environ.get("APPDATA", ""), "uv")
    # uv keeps this older folder if it is there.
    old = os.path.join(uv, "data")
    return os.path.join(old if os.path.isdir(old) else uv, "tools")


def _same_folder(one: str, other: str) -> bool:
    return bool(one) and (
        os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))
    )


def _running_program(verb: str, name: str) -> str:
    """Why this process cannot change its own package. Empty if it can."""
    # Windows locks a program while it runs, and then a manager stops in the middle.
    if sys.platform != "win32":
        return ""
    if verb == "remove" and name == "uv tool":
        # uv removes the folder with the Python that runs this.
        return "Windows cannot remove the Python of this tool while it runs."
    # `python -m tokenpak` does not start `tokenpak.exe`.
    running = "".join(a for a in sys.orig_argv[1:2] if a.lower().endswith(".exe"))
    if not running:
        return ""
    if name == "uv tool":
        # uv started a copy of it, and an update in the environment leaves that alone.
        if not _same_folder(os.path.dirname(running), os.path.dirname(sys.executable)):
            return ""
    return f"Windows cannot {verb} tokenpak.exe while it runs."


def _is_checkout() -> bool:
    """Whether the package is a link to a source folder, which an update would replace."""
    try:
        text = importlib.metadata.distribution(_PACKAGE).read_text("direct_url.json")
        return bool(json.loads(text or "{}").get("dir_info", {}).get("editable"))
    except (importlib.metadata.PackageNotFoundError, ValueError, AttributeError):
        return False


def _pro() -> tuple[str, SpecifierSet] | None:
    """The installed version of TokenPak Pro and the versions of TokenPak that it accepts."""
    try:
        found = importlib.metadata.distribution(_PRO)
    except importlib.metadata.PackageNotFoundError:
        return None
    needs = SpecifierSet()
    for line in found.requires or ():
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            continue
        if canonicalize_name(requirement.name) == _PACKAGE:
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
                needs &= requirement.specifier
    return found.version, needs
