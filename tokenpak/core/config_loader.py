"""
TokenPak Config Loader

Single source of truth: ``config.yaml`` in the TokenPak home.
Env vars override config file values.

A ``config.yml`` or ``config.json`` of an older version is in effect while there
is no ``config.yaml``. To read never changes a file. The first command that
writes a setting moves the older file to ``config.yaml``.
"""

__all__ = (
    "config_load_error",
    "config_read_path",
    "config_write_path",
    "generate_default_yaml",
    "get",
    "get_all",
    "load_config",
)

import json as _json
import locale
import logging
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, TypeVar, cast, overload

from tokenpak.core._dlp_mode import DEFAULT_DLP_MODE
from tokenpak.core.validation_gate import _configured_validation_gate_cap

ConfigDict = dict[str, object]
ValueCaster = Callable[..., object]
_T = TypeVar("_T")


def _content(path: Path) -> bytes:
    """The bytes of the file. On Windows it can be locked for a moment while it is replaced."""
    for _ in range(5 if os.name == "nt" else 0):
        try:
            return path.read_bytes()
        except PermissionError:
            time.sleep(0.01)
    return path.read_bytes()


def _decoded(raw: bytes) -> str:
    """The text of a configuration file: UTF-8, or the older encoding of this computer."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode(locale.getpreferredencoding(False))


try:
    import yaml as _yaml

    def _parse(text: str) -> object:
        try:
            return cast(object, _yaml.safe_load(text))
        except _yaml.MarkedYAMLError as exc:
            mark = exc.problem_mark or exc.context_mark
            place = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
            raise ConfigFileError(f"{_problem(exc)}{place}") from None
        except _yaml.YAMLError as exc:
            raise ConfigFileError(str(exc)) from None
        except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
            # From the parser of one value, with the value in the text.
            raise ConfigFileError(
                "A value does not fit its type, for example a date that does not exist."
            ) from None

    def _problem(exc: Any) -> str:
        """What is wrong. Not ``str(exc)``: it shows a part of the file, which can be a key."""
        problem = str(exc.problem or "This is not YAML")
        if isinstance(exc, (_yaml.constructor.ConstructorError, _yaml.composer.ComposerError)):
            return re.split("['\"]", problem, maxsplit=1)[0].strip()
        return re.sub(
            r"'([^']*)'",
            lambda quoted: (
                quoted[0] if len(quoted[1]) < 4 or quoted[1][0] == "<" else "(not shown)"
            ),
            problem,
        )

except ImportError:

    def _parse(text: str) -> object:
        return cast(object, _json.loads(text))


class ConfigFileError(ValueError):
    """The configuration file is damaged, or it cannot take a change."""


def _settings(path: Path, text: str) -> ConfigDict:
    data: object = None
    try:
        try:
            # JSON with tabs is not YAML.
            data = _json.loads(text) if path.suffix == ".json" else _parse(text)
        except _json.JSONDecodeError:
            data = _parse(text)
    except RecursionError:
        raise ConfigFileError("The settings are nested too deep.") from None
    if data is not None and not (
        isinstance(data, dict) and all(isinstance(key, str) for key in data)
    ):
        raise ConfigFileError("The file holds no settings (`name: value`).")
    return cast(ConfigDict, data or {})


def read_file(path: Path) -> ConfigDict:
    """The settings in a configuration file of any supported name.

    Raises ``OSError`` for a file that cannot be opened and ``ConfigFileError``
    for a file that holds no settings. An empty file is no error.
    """
    return _settings(path, _decoded(_content(path)))


#: Legacy TokenPakGuard config sections (flat keys across both, then nested rolling_caps).
_LEGACY_GUARD_SECTIONS = ("spend_guard", "tip_spend_guard")
#: Canonical TokenPakGuard config section (layered after legacy sections).
_CANONICAL_GUARD_SECTIONS = ("tokenpak_guard",)
#: TokenPakGuard config sections ordered lowest to highest precedence.
GUARD_SECTIONS = (*_LEGACY_GUARD_SECTIONS, *_CANONICAL_GUARD_SECTIONS)


def plain_number(value: object, kind: type) -> int | float | None:
    """*value*, or its text, as a finite number of this *kind*. ``None`` if it is none.

    True and false are no numbers, and 0.5 is no whole number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(value) if kind is int else float(value)
        whole = isinstance(value, str) or number == value
        return number if whole and math.isfinite(number) else None
    except (OverflowError, ValueError):
        return None


def limit_number(name: str, value: object) -> int | float | None:
    """*value* as the guard uses it for this limit. ``None`` if it cannot be one.

    The check of the configuration, the merge of the sources and the guard all ask
    this function. A value that it refuses replaces no other value.
    """
    number = plain_number(value, float if name.endswith("_usd") else int)
    return number if number is not None and number >= 0 else None


#: The built-in hard stop in tokens.
HARD_BLOCK_TOKENS = 1_000_000
#: The built-in window of the session and of the rolling limits.
WINDOW_SECONDS = 3600


def is_empty(value: object) -> bool:
    """Whether a setting has no value, and so sets nothing."""
    return value is None or not str(value).strip()


def strictest(name: str, values: Iterable[object]) -> object:
    """The one of the earlier *values* that counts instead of a damaged one, or ``None``.

    The longest window, which is not less than the built-in one, or the lowest limit. A 0
    switches a limit off, but a hold of 0 tokens holds each request, and a hard stop of 0
    tokens counts as the built-in one here. Without a valid value, a rolling one with
    which durable reservations refuse each request.
    """
    values = list(values)
    usable = [number for one in values if (number := limit_number(name, one)) is not None]
    if usable and name.endswith("window_seconds"):
        return max(*usable, WINDOW_SECONDS)
    if name == "hard_block_tokens":
        usable = [number or HARD_BLOCK_TOKENS for number in usable]
    if usable:
        return min(usable if name == "block_tokens" else filter(None, usable), default=0)
    kind: Callable[[Any], float] = float if name.endswith("_usd") else int
    for value in values if name.startswith("rolling_caps_") else ():
        with suppress(OverflowError, TypeError, ValueError):
            if not 0 <= kind(value) < math.inf:
                return value
    return None


REPORTED_LIMITS: set[tuple[str, str]] = set()


def report_ignored(
    name: str, value: object, effect: str, reported: set[tuple[str, str]] = REPORTED_LIMITS
) -> bool:
    """Say once in the log that a value is no limit. False for an empty value, which sets none."""
    if is_empty(value):
        return False
    shown = repr(value)[:40]
    if (name, shown) not in reported:
        reported.add((name, shown))
        logging.getLogger(__name__).warning(
            "spend_guard: %s is not a valid number (%s) and sets no limit. %s", name, shown, effect
        )
    return True


def _rolling_caps(block: Mapping[str, object]) -> Iterator[tuple[str, object]]:
    """``rolling_caps: {per_fleet: {…}}`` as ``rolling_caps_per_fleet_…``.

    A name that the guard does not know stays, because the guard refuses it.
    """
    for name, value in block.items():
        if name in ("enabled", "window_seconds"):
            yield f"rolling_caps_{name}", value
        elif name not in ("per_agent", "per_fleet"):
            yield f"rolling_caps.{name}", value
        elif isinstance(value, dict):
            yield from ((f"rolling_caps_{name}_{inner}", limit) for inner, limit in value.items())


_SWITCH_AND_WINDOW = ("rolling_caps_enabled", "rolling_caps_window_seconds")
#: The token and dollar limits of a request or a session, and the window of the session.
FIXED_LIMITS = (
    "block_tokens",
    "hard_block_tokens",
    "block_cost_usd",
    "hard_block_cost_usd",
    "session_block_cost_usd",
    "session_window_seconds",
)
_LIMITS = (
    "rolling_caps_per_agent_",
    "rolling_caps_per_fleet_",
    "rolling_caps_window_seconds",
    *FIXED_LIMITS,
)


def guard_settings(*sources: Mapping[str, object]) -> ConfigDict:
    """The guard settings of several configurations as one section; a later one wins.

    Each setting has its flat name here, so one spelling cannot hide a limit in
    another one. In one configuration the nested names win, as for the guard.
    A name without a value replaces nothing. Instead of a damaged limit the
    ``strictest`` earlier one counts. Without one the damaged value stays, so that
    the guard can tell it from a limit that is not set.
    """
    return _merge(sources)[0]


def damaged_limits(*sources: Mapping[str, object]) -> set[str]:
    """The limits whose last value in these configurations is not valid."""
    return _merge(sources)[1]


def _merge(sources: Iterable[Mapping[str, object]]) -> tuple[ConfigDict, set[str]]:
    merged: ConfigDict = {}
    limits: dict[str, list[object]] = {}
    unused_windows: list[object] = []

    def add(name: str, value: object) -> None:
        if name.startswith(_LIMITS) and not is_empty(value):
            limits.setdefault(name, []).append(value)
        if name not in merged or value is not None:
            merged[name] = value

    for source in sources:
        all_sections = [
            section for name in GUARD_SECTIONS if isinstance((section := source.get(name)), dict)
        ]
        blocks = [section["rolling_caps"] for section in all_sections if "rolling_caps" in section]
        last_block = blocks[-1] if blocks else None
        for tier in (_LEGACY_GUARD_SECTIONS, _CANONICAL_GUARD_SECTIONS):
            tier_sections = [
                section for name in tier if isinstance((section := source.get(name)), dict)
            ]
            for section in tier_sections:
                for name, value in section.items():
                    if name != "rolling_caps":
                        add(name, value)
            for section in tier_sections:
                if "rolling_caps" in section:
                    block = section["rolling_caps"]
                    for name, value in _rolling_caps(block) if isinstance(block, dict) else ():
                        # The guard would use the last block alone, also an empty one. The
                        # limits of the first one stay, but not its switch and its window.
                        # A wrong name stays, because the guard refuses it.
                        if block is last_block or name not in _SWITCH_AND_WINDOW:
                            add(name, value)
                        elif name == "rolling_caps_window_seconds":
                            unused_windows.append(value)
    damaged = set()
    for name, (*earlier, last) in limits.items():
        merged[name] = last
        if limit_number(name, last) is None:
            damaged.add(name)
            if name == "rolling_caps_window_seconds":
                earlier += (one for one in unused_windows if limit_number(name, one) is not None)
            found = strictest(name, earlier)
            if found is not None:
                merged[name] = found
                report_ignored(name, last, "An earlier value counts.")
    return merged, damaged


def with_guard_settings(data: ConfigDict, *older: Mapping[str, object]) -> ConfigDict:
    """*data* with the guard settings that only *older* configurations have."""
    for source in (data, *older):
        for name in GUARD_SECTIONS:
            if not isinstance(source.get(name) or {}, dict):
                return {**data, name: source[name]}  # The guard refuses this section.
    # The guard itself would let the `rolling_caps` of one section replace another's.
    if not guard_settings(*older) and sum(bool(data.get(name)) for name in GUARD_SECTIONS) < 2:
        return data
    rest = {name: value for name, value in data.items() if name not in GUARD_SECTIONS}
    return {**rest, GUARD_SECTIONS[0]: guard_settings(*older, data)}


def read_current() -> ConfigDict:
    """The settings in effect, read from the file now.

    The limits of an older ``config.json`` stay in effect beside a
    ``config.yaml`` that does not set them.
    """
    return with_guard_settings(*read_files())


def read_files() -> tuple[ConfigDict, ConfigDict]:
    """The settings of the selected file and of an older ``config.json``, read now."""
    from tokenpak.core.config import _config_json_path, _read

    try:
        data = read_file(config_read_path())
    except FileNotFoundError:
        data = {}
    return data, _read(_config_json_path())


def config_read_path() -> Path:
    """The configuration file in effect, or where a new one would be.

    ``TOKENPAK_CONFIG`` wins outright. Otherwise the canonical home is
    preferred and the legacy home is accepted, so an install that predates
    the canonical home keeps working. A home without a ``config.yaml`` can
    have the ``config.yml`` or ``config.json`` of an older version.

    This was a module-level constant bound to ``~/.tokenpak/config.yaml`` at
    import. ``setup`` writes ``~/.tpk/config.yaml``, so after a successful
    setup this loader read a file that did not exist and returned ``{}`` —
    the profile the user chose was never loaded, and ``TOKENPAK_HOME`` had no
    effect on the proxy at all.
    """
    from tokenpak import _paths

    return _paths.config_read_path() or _paths.config_write_path()


def config_write_path() -> Path:
    """Resolve the config to WRITE. Never the legacy home."""
    from tokenpak import _paths

    return _paths.config_write_path()


def __getattr__(name: str) -> object:
    """Keep ``CONFIG_PATH`` working for existing callers, but resolved late.

    PEP 562 module ``__getattr__``: the name still reads like a constant at
    each callsite while actually being evaluated when it is used, so an
    import that happens before ``TOKENPAK_HOME`` is set cannot freeze the
    answer.
    """
    if name == "CONFIG_PATH":
        return config_read_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Cached config
_config: ConfigDict | None = None


def _deep_get(d: Mapping[str, object], keys: str, default: object = None) -> object:
    """Get nested dict value by dot-path. e.g. 'compression.threshold_tokens'"""
    current: object = d
    parts = keys.split(".")
    for part in parts:
        if not isinstance(current, dict):
            return default
        mapping = cast(dict[str, object], current)
        current = mapping.get(part, default)
        if current is default and part != parts[-1]:
            return default
    return current


def _bool_env(val: str) -> bool:
    """Parse env var as boolean."""
    return val.strip().lower() in ("1", "true", "yes", "on")


#: Why the last load produced an empty config, when the reason was not
#: "there is no config". ``None`` means the last load was clean.
_load_error: tuple[Path, str] | None = None


def config_load_error() -> tuple[Path, str] | None:
    """The unreadable config path and parse error, or ``None``.

    ``load_config`` returns ``{}`` for both "no config exists" and "the config
    exists but could not be parsed", and callers could not tell them apart. So
    ``tokenpak start`` on a config with a YAML syntax error ran validation
    against an empty dict and told the user their **API key** was missing —
    a confidently wrong diagnosis pointing at the wrong file — then exited 3
    ("not configured") for a config that very much existed.
    """
    return _load_error


def load_config(path: str | None = None) -> ConfigDict:
    """Load the configuration file. Returns empty dict if file missing.

    An empty return is ambiguous by design (callers rely on it); consult
    ``config_load_error()`` to distinguish absent from unreadable.
    """
    global _config, _load_error
    if _config is not None and path is None:
        return _config

    config_path = Path(path) if path else config_read_path()
    _load_error = None
    try:
        _config = read_file(config_path) if path else read_current()
    except FileNotFoundError:
        _config = {}
    except Exception as exc:
        _load_error = (config_path, str(exc))
        _config = {}

    return _config


def _converted(name: str, value: object, cast: ValueCaster) -> object:
    """*value* as the type of the setting; the error names the setting."""
    try:
        return cast(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} has a wrong value: {exc}") from None


@overload
def get(
    key: str,
    default: object,
    env_var: str | None,
    cast: Callable[..., _T],
) -> _T: ...


@overload
def get(
    key: str,
    default: _T | None = None,
    env_var: str | None = None,
    cast: None = None,
) -> _T | str | None: ...


def get(
    key: str,
    default: object = None,
    env_var: str | None = None,
    cast: ValueCaster | None = None,
) -> object:
    """
    Get config value. Priority: env var > config file > default.

    Args:
        key: Dot-path into config YAML (e.g. 'compression.threshold_tokens')
        default: Default value if not found
        env_var: Override env var name (auto-derived if None)
        cast: Type cast function (int, float, bool, str)
    """
    cfg = load_config()

    # Check env var first
    if env_var:
        env_val = os.environ.get(env_var)
        if env_val is not None and (
            env_val.strip() or cast not in (int, float) or key == "security.dlp_mode"
        ):
            if key == "security.dlp_mode":
                from tokenpak.core._dlp_mode import normalize_dlp_mode

                return normalize_dlp_mode(env_val, source=env_var)
            if cast is bool:
                return _bool_env(env_val)
            return _converted(env_var, env_val, cast) if cast else env_val

    # Check config file
    file_val = _deep_get(cfg, key)
    if key == "port" and file_val is None:
        # setup stores the proxy settings together. Existing top-level
        # port overrides continue to win when both formats are present.
        file_val = _nested_proxy_port(cfg)
    if key == "security.dlp_mode" and _deep_get(cfg, key, "") is None:
        file_val = ""  # The name without a value is an empty mode, not the default.
    if file_val is not None:
        if key == "security.dlp_mode":
            from tokenpak.core._dlp_mode import normalize_dlp_mode

            return normalize_dlp_mode(file_val, source=key)
        if cast is bool and isinstance(file_val, str):
            return _bool_env(file_val)
        if cast is not None and isinstance(cast, type) and not isinstance(file_val, cast):
            return _converted(key, file_val, cast)
        return file_val

    if key == "security.dlp_mode" and default is not None:
        from tokenpak.core._dlp_mode import normalize_dlp_mode

        return normalize_dlp_mode(default, source=key)

    return default


_warned_nested_ports: set[str] = set()


def _nested_proxy_port(cfg: ConfigDict) -> int | None:
    """``proxy.port`` when it is a port; otherwise ``None`` and one warning.

    Readers fall back to their default for a malformed value, as they did
    before ``proxy.port`` was read; only the launch commands refuse it.
    """
    value = _deep_get(cfg, "proxy.port")
    if value is None:
        return None
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        try:
            port = int(value)
        except ValueError:
            pass
        else:
            if 1 <= port <= 65535:
                return port
    shown = repr(value)[:40]
    if shown not in _warned_nested_ports:
        _warned_nested_ports.add(shown)
        print(
            f"tokenpak: ignoring proxy.port {shown} in the configuration: "
            "it is not a port from 1 to 65535",
            file=sys.stderr,
        )
    return None


def may_write(path: Path) -> bool:
    """Whether a command may change the file.

    ``TOKENPAK_HOME`` is a sandbox. The readers also find the configuration of
    the real home from there, but no command may write to it.
    """
    from tokenpak import _paths

    if (
        os.environ.get(_paths.CONFIG_FILE_ENV, "").strip()
        or not os.environ.get(_paths.ENV_VAR, "").strip()
    ):
        return True
    try:
        return path.resolve().is_relative_to(_paths.write_home().resolve())
    except (OSError, RuntimeError):  # A loop of links.
        return False


def edit_path() -> Path:
    """The configuration file that a command writes."""
    from tokenpak import _paths

    path = _paths.config_read_path()
    if path is None or not may_write(path):
        return config_write_path()
    if path.name in _paths.CONFIG_COMPAT and not os.environ.get(_paths.CONFIG_FILE_ENV, "").strip():
        return path.with_name(_paths.CONFIG_CANONICAL)
    return path


@contextmanager
def _one_writer() -> Iterator[None]:
    """Let only one command at a time change the configuration file."""
    from tokenpak import _paths

    path = edit_path()
    if not may_write(path):
        raise ConfigFileError(f"{path} is not in TOKENPAK_HOME.")
    if not os.environ.get(_paths.CONFIG_FILE_ENV, "").strip():
        _paths.ensure_home()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(f".{path.name}.lock")
    for attempt in range(3000, -1, -1):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            break
        except (FileExistsError, PermissionError) as exc:
            # On Windows also "permission denied", while the last owner removes it.
            if isinstance(exc, PermissionError) and (os.name != "nt" or attempt < 2900):
                raise ConfigFileError(f"No file can be written in {path.parent}.") from None
            if not attempt:
                raise ConfigFileError(f"Another command holds {lock}.") from None
        with suppress(OSError):
            if time.time() - lock.stat().st_mtime > 10:
                lock.unlink()  # Its command was stopped. A write needs about a second.
        time.sleep(0.01)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _write(path: Path, text: str, unchanged: Callable[[], bool] = lambda: True) -> bool:
    """Replace the file in one step, so that no reader sees a part of it.

    Does nothing and returns false if *unchanged* is false just before that.
    """
    global _config
    from tokenpak import _paths

    target = path.resolve()  # A linked file stays a link.
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".config-", dir=target.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(text.encode("utf-8"))
        _paths.secure_file(Path(name))
        if not unchanged():
            return False
        for attempt in range(50, -1, -1):
            try:
                os.replace(name, target)
                break
            except PermissionError:
                # On Windows, while another program reads the file.
                if os.name != "nt" or not attempt:
                    raise ConfigFileError(f"{target} cannot be replaced.") from None
                time.sleep(0.02)
    finally:
        Path(name).unlink(missing_ok=True)
    _config = None
    return True


def kept_name(path: Path, ending: str) -> Path:
    """A name for the old file that no earlier copy has."""
    name = path.with_name(f"{path.name}.{ending}")
    number = 2
    while name.exists():
        name = path.with_name(f"{path.name}.{ending}{number}")
        number += 1
    return name


def _put_away(move: Callable[[], object]) -> bool:
    """Try to move an older file. If it stays, the new file beside it still wins."""
    try:
        move()
    except OSError:
        return False
    return True


@contextmanager
def _removed_on_error(copies: Sequence[Path]) -> Iterator[None]:
    """A write that fails leaves no copy: the file itself is still there."""
    try:
        yield
    except BaseException:
        for copy in copies:
            copy.unlink(missing_ok=True)
        raise


def _keep(path: Path) -> Path:
    """Copy the file to a new name beside it."""
    from tokenpak import _paths

    copy = kept_name(path, "bak")
    copy.write_bytes(path.read_bytes())
    _paths.secure_file(copy)
    return copy


#: The mark of a new setup: each command that makes the first configuration file writes it.
_NEW_SETUP = (("reroute", "handoff_mode"), "confirm")


def replace_file(text: str) -> tuple[Path, Path | None]:
    """Write *text* as the whole configuration, with the mark of a new setup if it is one.

    Returns its path and the path of the copy of the file that was in effect.
    """
    with _one_writer():
        return _replace_file(text)


def _replace_file(text: str) -> tuple[Path, Path | None]:
    old, path = config_read_path(), edit_path()
    copy: Path | None = None
    copies: list[Path] = []
    for file in dict.fromkeys((path, old)):
        if file.exists() and may_write(file):
            copy = _keep(file)
            copies.append(copy)
    if copy is None:
        text = _text_with_value(text, *_NEW_SETUP)
    with _removed_on_error(copies):
        _write(path, text)
    if old != path and old.exists() and may_write(old):
        _put_away(old.unlink)
    return path, copy


def write_default_config(*, force: bool = False) -> tuple[Path, bool]:
    """Write the documented default file. Return the file in effect and whether it is new."""

    def present() -> Path | None:
        files = () if force else (config_read_path(), edit_path())
        return next((file for file in files if file.exists() and may_write(file)), None)

    old = present()
    if old is None:
        with _one_writer():
            old = present()  # Another command can be faster.
            if old is None:
                return _replace_file(generate_default_yaml())[0], True
    return old, False


def _dump(data: object) -> str:
    return cast(str, _yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def _with_value(data: ConfigDict, parts: Sequence[str], value: object) -> ConfigDict:
    """*data* with *value* at the path *parts*. Does not change *data*."""
    head, *rest = parts
    if not rest:
        return {**data, head: value}
    inner = data.get(head)
    if inner is None:
        inner = {}
    if not isinstance(inner, dict):
        raise ConfigFileError(f"`{head}` in the configuration file holds no settings.")
    return {**data, head: _with_value(cast(ConfigDict, inner), rest, value)}


def _flow(value: object) -> str:
    """*value* as one line of YAML."""
    text = _yaml.safe_dump([value], allow_unicode=True, default_flow_style=True, width=float("inf"))
    return cast(str, text).strip()[1:-1]


def _end(text: str, node: Any) -> int:
    """Where *node* ends in *text*, without the comments after a block."""
    while isinstance(node, _yaml.CollectionNode) and not node.flow_style and node.value:
        node = node.value[-1]
        node = node[1] if isinstance(node, tuple) else node
    start: int = node.start_mark.index
    return start + len(text[start : node.end_mark.index].rstrip())


def _text_with_value(text: str, parts: Sequence[str], value: object) -> str:
    """*text* with the value at *parts* replaced or added. All other bytes stay."""
    newline = "\r\n" if "\r\n" in text else "\n"
    node = _yaml.compose(text, Loader=_yaml.SafeLoader)
    column = 0
    for depth, part in enumerate(parts):
        entries = node.value if isinstance(node, _yaml.MappingNode) else []
        # The last one counts if a name is there two times.
        found = next((item for item in reversed(entries) if item[0].value == part), None)
        if found is None:
            break
        column = found[0].start_mark.column
        node = found[1]
        if depth == len(parts) - 1:
            before = text[: node.start_mark.index]
            gap = "" if before.endswith((" ", "\t")) else " "
            return before + gap + _flow(value) + text[_end(text, node) :]

    content: object = value
    for part in reversed(parts[depth:]):
        content = {part: content}
    if not depth:
        block = _dump(content).replace("\n", newline)
        return text + ("" if not text or text.endswith("\n") else newline) + block
    if entries:
        # Before the first entry that exists.
        first = entries[0][0].start_mark
        if node.flow_style:
            return f"{text[: first.index]}{_flow(content)[1:-1]}, {text[first.index :]}"
        line = first.index - first.column
        indent = text[line : first.index]
        block = "".join(indent + row + newline for row in _dump(content).splitlines())
        return text[:line] + block + text[line:]
    # Below a name without settings: `name:` or `name: {}`.
    start, end = node.start_mark.index, _end(text, node)
    line = len(text[:end]) + len(re.split(r"\r?\n", text[end:], maxsplit=1)[0])
    block = "".join(newline + " " * (column + 2) + row for row in _dump(content).splitlines())
    return text[:start].rstrip(" ") + text[end:line] + block + text[line:]


def save_settings(
    changes: Sequence[tuple[Sequence[str], object]],
    check: Callable[[ConfigDict], object] | None = None,
) -> Path:
    """Write some settings to the configuration file and return its path.

    Comments and layout stay. The new text must parse to the old settings plus
    the new ones. If an edit of the text does not give this, for example for a
    setting in an alias, the whole file is written again without comments, and
    the earlier file stays as a copy.
    *check* gets the new settings before the write and can refuse them.

    An older ``config.yml`` or ``config.json`` moves to ``config.yaml``.
    """
    with _one_writer():
        for _ in range(100):  # An editor has no lock.
            path = _save_settings(changes, check)
            if path is not None:
                return path
    raise ConfigFileError("Another program writes to the configuration file all the time.")


def _save_settings(
    changes: Sequence[tuple[Sequence[str], object]],
    check: Callable[[ConfigDict], object] | None,
) -> Path | None:
    """One try of :func:`save_settings`; ``None`` if another program was faster."""

    def content() -> bytes | None:
        try:
            return _content(old)
        except FileNotFoundError:
            return None

    old, path = config_read_path(), edit_path()
    try:
        raw = content()
        text = _decoded(raw or b"")
        data = _settings(old, text)
    except (OSError, ValueError) as exc:
        raise ConfigFileError(f"{old} cannot be read: {exc}") from None
    if old.suffix == ".json" and path.suffix != ".json":
        text = _dump(data) if data else ""
    comments = path.suffix != ".json" and "#" in text
    effective_changes = list(changes)
    if raw is None:
        # Brand-new configuration created from scratch (e.g. `tokenpak config set
        # profile balanced` on an empty home) initializes versioned SDK defaults
        # (sdk_policy_version: 2) unless the caller explicitly set a policy version.
        sets_policy_ver = any(
            tuple(parts) in (("features", "sdk_policy_version"), ("sdk", "policy_version"))
            for parts, _ in effective_changes
        )
        if not sets_policy_ver:
            effective_changes.insert(0, (("features", "sdk_policy_version"), 2))
        effective_changes.insert(0, _NEW_SETUP)
    lost = False
    for parts, value in effective_changes:
        data = _with_value(data, parts, value)
        if path.suffix == ".json":
            text = _json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
            continue
        try:
            new = _text_with_value(text, parts, value)
            kept = _yaml.safe_load(new) == data
        except _yaml.YAMLError:
            kept = False
        lost = lost or not kept or new.count("#") < text.count("#")
        text = new if kept else _dump(data)
    if check is not None:
        check(data)
    copy = None
    if path.exists() and may_write(path) and (path != old or (lost and comments)):
        copy = _keep(path)
    copies = [copy] if copy is not None else []
    with _removed_on_error(copies):
        written = _write(path, text, lambda: content() == raw)
    if not written:
        for copy in copies:
            copy.unlink()
        return None
    if old != path and old.exists() and may_write(old):
        moved = kept_name(old, "migrated")
        copy = moved if _put_away(lambda: os.replace(old, moved)) else old
    if lost and comments:
        print(f"tokenpak: comments of {old} are only in {copy or old} now", file=sys.stderr)
    return path


@contextmanager
def without_file() -> Iterator[None]:
    """Use the built-in values: a wrong value in the file must not stop its repair."""
    global _config
    before, _config = _config, {}
    try:
        yield
    finally:
        _config = before


def save_setting(
    key: str, value: object, check: Callable[[ConfigDict], object] | None = None
) -> Path:
    """Write one setting, for example ``compression.enabled``."""
    try:
        known = read_file(config_read_path())
    except (OSError, ValueError):
        known = {}
    # `config.json` had names with a dot in them at the top level.
    return save_settings([([key] if key in known else key.split("."), value)], check)


def get_all() -> ConfigDict:
    """Get full merged config (file + env overrides) as flat dict."""
    return _all_settings(get)


def default_settings() -> ConfigDict:
    """The built-in value of each setting of :func:`get_all`, whatever the file holds."""
    return _all_settings(lambda key, default, env_var=None, cast=None: default)


def setting_variables() -> dict[str, str]:
    """The variable of each setting of :func:`get_all` that has one."""
    names: dict[str, str] = {}

    def note(key: str, default: object, env_var: str | None = None, cast: object = None) -> object:
        if env_var:
            names[key] = env_var
        return default

    _all_settings(note)
    return names


def _all_settings(get: Callable[..., Any]) -> ConfigDict:
    result: ConfigDict = {}

    # Core
    result["port"] = get("port", 8766, "TOKENPAK_PORT", int)
    result["mode"] = get("mode", "hybrid", "TOKENPAK_MODE", str)
    result["db"] = get("db", None, "TOKENPAK_DB", str)
    # Only the variable: no file opens the proxy to other computers.
    result["listen_address"] = os.environ.get("TOKENPAK_BIND_ADDRESS", "127.0.0.1")
    result["dashboard.require_token"] = get(
        "dashboard.require_token", False, "TOKENPAK_DASHBOARD_AUTH", bool
    )

    # Compression
    result["compression.enabled"] = get("compression.enabled", True, "TOKENPAK_COMPACT", bool)
    result["compression.max_chars"] = get(
        "compression.max_chars", 120, "TOKENPAK_COMPACT_MAX_CHARS", int
    )
    result["compression.threshold_tokens"] = get(
        "compression.threshold_tokens", 1500, "TOKENPAK_COMPACT_THRESHOLD_TOKENS", int
    )
    result["compression.cache_size"] = get(
        "compression.cache_size", 2000, "TOKENPAK_COMPACT_CACHE_SIZE", int
    )
    result["compression.max_tokens"] = get(
        "compression.max_tokens", 50000, "TOKENPAK_COMPACT_MAX_TOKENS", int
    )
    result["compression.max_time_ms"] = get(
        "compression.max_time_ms", 5000, "MAX_COMPRESSION_TIME_MS", int
    )

    # Features
    for feat, env_suffix, default in [
        ("skeleton", "SKELETON_ENABLED", True),
        ("shadow_reader", "SHADOW_ENABLED", True),
        ("router", "ROUTER_ENABLED", True),
        ("validation_gate", "VALIDATION_GATE", True),
        ("validation_gate_soft", "VALIDATION_GATE_SOFT", True),
        ("capsule_builder", "CAPSULE_BUILDER", False),
        ("term_resolver", "TERM_RESOLVER_ENABLED", True),
        ("chat_footer", "CHAT_FOOTER", False),
        ("semantic_cache", "SEMANTIC_CACHE", False),
        ("prefix_registry", "PREFIX_REGISTRY", False),
        ("compression_dict", "COMPRESSION_DICT", False),
        ("trace", "TRACE", True),
        ("strict_mode", "STRICT_MODE", False),
        ("error_normalizer", "ERROR_NORMALIZER", False),
        ("budget_controller", "BUDGET_CONTROLLER", True),
        ("request_logger", "REQUEST_LOGGER", False),
        ("salience_router", "SALIENCE_ROUTER", False),
        ("cache_registry", "CACHE_REGISTRY", False),
        ("retrieval_watchdog", "RETRIEVAL_WATCHDOG", False),
        ("failure_memory", "FAILURE_MEMORY", False),
        ("fidelity_tiers", "FIDELITY_TIERS", False),
        ("session_capsules", "SESSION_CAPSULES", False),
        ("precondition_gates", "PRECONDITION_GATES", False),
        ("query_rewriter", "QUERY_REWRITER", False),
        ("stability_scorer", "STABILITY_SCORER", False),
        ("stable_cache_control_auto", "STABLE_CACHE_CONTROL_AUTO", False),
        ("sdk_tool_ordering", "SDK_TOOL_ORDERING", False),
        ("sdk_cache_markers", "SDK_CACHE_MARKERS", False),
        ("query_expansion", "QUERY_EXPANSION_ENABLED", True),
        ("vault_injection", "VAULT_INJECTION", False),
        ("http100_keepalive", "HTTP100_KEEPALIVE", False),
    ]:
        result[f"features.{feat}"] = get(
            f"features.{feat}", default, f"TOKENPAK_{env_suffix}", bool
        )

    # Budget
    result["budget.total_tokens"] = get("budget.total_tokens", 12000, "TOKENPAK_BUDGET_TOTAL", int)
    result["budget.validation_gate_cap"] = _configured_validation_gate_cap(
        get("budget.validation_gate_cap", 120000, "TOKENPAK_VALIDATION_GATE_BUDGET_CAP")
    )

    # Capsule
    result["capsule.min_chars"] = get("capsule.min_chars", 400, "TOKENPAK_CAPSULE_MIN_CHARS", int)
    result["capsule.hot_window"] = get("capsule.hot_window", 2, "TOKENPAK_CAPSULE_HOT_WINDOW", int)

    # Vault / Injection
    result["vault.index_path"] = get(
        "vault.index_path", str(Path.home() / "vault" / ".tokenpak"), "TOKENPAK_VAULT_INDEX", str
    )
    result["vault.inject_budget"] = get("vault.inject_budget", 4000, "TOKENPAK_INJECT_BUDGET", int)
    result["vault.inject_top_k"] = get("vault.inject_top_k", 5, "TOKENPAK_INJECT_TOP_K", int)
    result["vault.inject_min_score"] = get(
        "vault.inject_min_score", 2.0, "TOKENPAK_INJECT_MIN_SCORE", float
    )
    result["vault.inject_skip_models"] = get(
        "vault.inject_skip_models", "haiku", "TOKENPAK_INJECT_SKIP_MODELS", str
    )
    result["vault.inject_min_prompt"] = get(
        "vault.inject_min_prompt", 1000, "TOKENPAK_INJECT_MIN_PROMPT", int
    )
    result["vault.retrieval_backend"] = get(
        "vault.retrieval_backend", "json_blocks", "TOKENPAK_RETRIEVAL_BACKEND", str
    )
    result["vault.source_root"] = get("vault.source_root", "", "TOKENPAK_VAULT_SOURCE_ROOT", str)
    result["vault.auto_reindex_interval"] = get(
        "vault.auto_reindex_interval", 3600, "TOKENPAK_VAULT_AUTO_REINDEX", int
    )
    result["vault.retrieval_timeout_ms"] = get(
        "vault.retrieval_timeout_ms", 2000, "TOKENPAK_RETRIEVAL_TIMEOUT_MS", int
    )
    result["vault.cache_max_bytes"] = get(
        "vault.cache_max_bytes", 268435456, "TOKENPAK_VAULT_MEMORY_MAX", int
    )
    result["vault.cache_preload"] = get(
        "vault.cache_preload", 200, "TOKENPAK_VAULT_CACHE_PRELOAD", int
    )

    # Term resolver
    result["term_resolver.top_k"] = get(
        "term_resolver.top_k", 3, "TOKENPAK_TERM_RESOLVER_TOP_K", int
    )
    result["term_resolver.max_bytes"] = get(
        "term_resolver.max_bytes", 200, "TOKENPAK_TERM_RESOLVER_MAX_BYTES", int
    )

    # Upstream
    result["upstream.timeout"] = get("upstream.timeout", 90, "TOKENPAK_UPSTREAM_TIMEOUT", int)
    result["upstream.ollama"] = get(
        "upstream.ollama", "http://localhost:11434", "TOKENPAK_OLLAMA_UPSTREAM", str
    )
    result["upstream.ollama_timeout"] = get(
        "upstream.ollama_timeout", 20, "TOKENPAK_OLLAMA_TIMEOUT", int
    )

    # Rate limit
    result["rate_limit_rpm"] = get("rate_limit_rpm", 60, "TOKENPAK_RATE_LIMIT_RPM", int)

    # Logging (merged from legacy config.json)
    result["logging.enabled"] = get("logging.enabled", True, "TOKENPAK_LOG_ENABLED", bool)
    result["logging.level"] = get("logging.level", "info", "TOKENPAK_LOG_LEVEL", str)
    result["logging.destination"] = get(
        "logging.destination", "file", "TOKENPAK_LOG_DESTINATION", str
    )
    result["logging.retention_days"] = get(
        "logging.retention_days", 30, "TOKENPAK_LOG_RETENTION_DAYS", int
    )
    result["logging.include_request_body"] = get(
        "logging.include_request_body", False, "TOKENPAK_LOG_REQUEST_BODY", bool
    )
    result["logging.include_response_body"] = get(
        "logging.include_response_body", False, "TOKENPAK_LOG_RESPONSE_BODY", bool
    )

    # Validation (merged from legacy config.json)
    result["validation.mode"] = get("validation.mode", "warn", "TOKENPAK_REQUEST_VALIDATION", str)
    result["validation.strict"] = get(
        "validation.strict", False, "TOKENPAK_VALIDATION_STRICT", bool
    )

    # Security / DLP
    result["security.dlp_mode"] = get(
        "security.dlp_mode", DEFAULT_DLP_MODE, "TOKENPAK_DLP_MODE", str
    )

    # Plugins (merged from legacy config.json)
    result["plugins.enabled"] = get("plugins.enabled", [], None, list)
    result["plugins.registry_path"] = get("plugins.registry_path", None, None, str)

    return result


def generate_default_yaml() -> str:
    """Generate a default config.yaml with all settings documented.

    The SDK choices are explicit so an initialized profile can be distinguished
    from a legacy profile. Optional preset values remain comments.
    """
    return """# TokenPak Configuration
# =====================
# Edit this file, or use: tokenpak config set <name> <value>
# Env vars override these values (TOKENPAK_<SETTING>).
# Restart proxy after changes: tokenpak restart

port: 8766

# A profile is a set of values for `mode` and some `features`. A value that you
# write in this file goes before the profile. `tokenpak explain` shows each profile.
# profile: balanced  # minimal|safe|balanced|aggressive|agentic|transparent
# mode: hybrid  # strict|safe|hybrid|aggressive|transparent

features:
  # Versioned SDK fidelity profile marker (v2: tool ordering & cache markers default off).
  sdk_policy_version: 2
  # SDK requests keep their tool order and cache controls unless enabled here.
  sdk_tool_ordering: false
  sdk_cache_markers: false
  # capsule_builder: false
  # capsule_min_chars: 400
  # capsule_hot_window: 12
  term_resolver: true
  term_resolver_top_k: 3
  term_resolver_max_bytes: 512
  query_expansion: true

vault:
  index_path: ~/vault/.tokenpak
  inject_budget: 4000
  inject_top_k: 5
  inject_min_score: 2.0
  retrieval_backend: json_blocks  # json_blocks|sqlite

upstream:
  ollama: http://localhost:11434

logging:
  enabled: true
  level: info  # debug|info|warn
  destination: file  # file|stdout|syslog
  retention_days: 30

validation:
  mode: warn  # off|warn|strict

# TokenPakGuard (proxy-side pre-send circuit breaker)
# docs/tokenpak-guard.md is the user guide.
# Every key has a TOKENPAK_GUARD_* (or legacy TOKENPAK_SPEND_GUARD_*) env-var counterpart.
spend_guard:
  enabled: true                       # global on/off
  # default_context_window_percent: 90      # holds a request above this part of the window
  # hard_stop_context_window_percent: 100   # refuses it
  # Limits in dollars are off (0.0). Examples:
  # block_cost_usd: 10.0              # holds a request, prompts user
  # hard_block_cost_usd: 50.0         # refuses it
  # session_block_cost_usd: 10.0      # for all requests of a session in the window
  session_window_seconds: 3600        # 1h sliding window
  pending_ttl_seconds: 600            # held requests expire after 10 min

# PakRecall — local-first cross-platform AI context continuity.
# Phase 1 OSS surface: Vault Pak adapter, companion Pak-aware journal,
# tokenpak pak CLI, /pak/v1/* proxy stubs. Pro daemon (closed source)
# ships separately.
# pak_recall.enabled defaults to false (legacy key `multipak.enabled` is still read).
# The OSS surface (read-only Vault Pak inspection,
# /pak/v1/status diagnostic) works regardless of this flag.
pro:
  pak_recall:
    enabled: false                    # opt-in until soak completes

# Custom providers — register any OpenAI/Anthropic/Google-compatible endpoint.
# Each entry becomes a routable provider with full compression/caching pipeline.
# A models list is optional. api_key_env is resolved only for the outbound
# request and never overrides a credential supplied by the client.
# providers:
#   my-local-llm:
#     endpoint: http://localhost:8000/v1
#     format: openai          # openai | anthropic | google
#     api_key_env: MY_LLM_API_KEY   # env var holding the API key
#   deepseek:
#     endpoint: https://api.deepseek.com/v1
#     format: openai
#     api_key_env: DEEPSEEK_API_KEY
"""
