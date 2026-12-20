# SPDX-License-Identifier: Apache-2.0
"""One check of the configuration file, for every command and for the start.

A problem is an *error* when a value is wrong: the proxy then refuses to start,
refuses requests, or uses another value. It is a warning when the file has a
name that no part of TokenPak reads, so that the setting has no effect.
"""

from __future__ import annotations

import difflib
import math
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict
from functools import lru_cache
from itertools import islice
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

from tokenpak.core.config_loader import GUARD_SECTIONS, _deep_get

#: Settings that a running proxy reads again for each use.
LIVE_SWITCHES = (
    "stats_footer",
    "debug",
    "metrics.enabled",
    "session_forecast_injection.enabled",
)

#: Settings that are neither in the default file nor in ``default_settings``.
_MORE: dict[str, object] = {
    "budget_total_tokens": 100_000,
    "capsule_builder.enabled": False,
    "features.capsule_hot_window": 12,
    "features.capsule_min_chars": 400,
    "features.term_resolver_max_bytes": 512,
    "features.term_resolver_top_k": 3,
    "profile": "balanced",
    "reroute.cache_ttl_seconds": 300,
    "reroute.drift_threshold": 0.72,
    "reroute.enabled": True,
    "reroute.handoff_compression_ratio": 0.08,
    "reroute.handoff_dir": "",
    "reroute.horizon_turns": 6,
    "reroute.max_handoff_tokens": 2500,
    "reroute.min_handoff_tokens": 400,
    "reroute.min_history_tokens": 12000,
    "reroute.min_savings_pct": 15.0,
    "reroute.min_savings_usd": 0.02,
    "reroute.mode": "advise",
    "reroute.pivot_handoff_tokens": 250,
    "reroute.write_handoff_pak": True,
    "status.session_economics.enabled": True,
    "time_forecast_bands.enabled": False,
}

#: Sections with names of their own: providers, channels, keys, rules.
_OPEN_SECTIONS = (
    "alerts",
    "api_keys",
    "channels",
    "models",
    "multipak",
    "pak_recall",
    "pro",
    "providers",
    "retry",
)

#: What older versions of TokenPak wrote, and no version reads now.
_OLD_NAMES = (
    "api_key_source",
    "compress",
    "meta",
    "modules",
    "schema_version",
    "vault_path",
    "version",
)
#: The settings that also work as one name with a dot in it.
_FLAT_NAMES = LIVE_SWITCHES
#: Aliases in YAML can make a small file endless.
_MOST_NAMES = 5000
_MOST_LEVELS = 8

#: Fields that ``ConfigValidator`` checks itself.
_CHECKED_FIELDS = (
    "cache_dir",
    "cache_ttl",
    "log_dir",
    "provider_urls",
    "rate_limit_requests",
    "rate_limit_window",
)

#: The words that a setting can have. YAML reads `off` without quotes as false.
_WORDS = {
    "mode": ("strict", "safe", "hybrid", "aggressive", "transparent"),
    "reroute.mode": ("off", "false", "advise", "enforce"),
    "validation.mode": ("off", "false", "warn", "strict"),
    "vault.retrieval_backend": ("json_blocks", "sqlite"),
}
_ADDRESS = "the file does not set the address. Use the variable TOKENPAK_BIND_ADDRESS."


class Problem(NamedTuple):
    """One problem of a configuration file. *name* is empty for the whole file."""

    error: bool
    name: str
    text: str

    def __str__(self) -> str:
        return f"{self.name}: {self.text}" if self.name else self.text


def count(problems: Sequence[Problem]) -> str:
    """For example ``1 error, 2 warnings``."""
    errors = sum(problem.error for problem in problems)
    parts = ((errors, "error"), (len(problems) - errors, "warning"))
    return ", ".join(f"{n} {word}{'s' * (n != 1)}" for n, word in parts if n)


def _leaves(
    data: Mapping[str, Any], known: Mapping[str, object] = {}, at: str = "", level: int = 1
) -> Iterator[tuple[str, object]]:
    """Each setting with its full name. A mapping at a *known* name is its value."""
    for key, value in data.items():
        name = f"{at}{key}"
        if isinstance(value, dict) and name not in known and level < _MOST_LEVELS:
            yield from _leaves(value, known, f"{name}.", level + 1)
        else:
            yield name, value


def nested(name: str) -> str:
    """The other spelling of a flat rolling limit, ``rolling_caps.per_agent.…``."""
    name = name.replace("rolling_caps_", "rolling_caps.", 1)
    return name.replace(".per_agent_", ".per_agent.").replace(".per_fleet_", ".per_fleet.")


def _flat(name: str) -> str:
    """One name for all spellings of a guard setting."""
    section, _, rest = name.partition(".")
    if section not in GUARD_SECTIONS:
        return name
    return f"{GUARD_SECTIONS[0]}.{rest.replace('.', '_')}"


@lru_cache(maxsize=1)
def _profiles_and_policy() -> tuple[tuple[str, ...], ModuleType]:
    """The names of the profiles, and the module with the rules of the Spend Guard.

    The import of ``tokenpak.proxy`` reads the configuration and keeps its
    values, and a wrong value stops it. So these modules come without the file,
    and Python forgets the new ones afterwards: a later command in the same
    process must read the file itself, and not work with the built-in values.
    """
    from tokenpak.core.config_loader import without_file

    before = set(sys.modules)
    try:
        with without_file():
            from tokenpak.proxy.config import _PROFILE_PRESETS
            from tokenpak.proxy.spend_guard import policy

            return tuple(_PROFILE_PRESETS), policy
    except ValueError as exc:  # A variable. Its value can be a key in the wrong place.
        raise ValueError(str(exc).partition(":")[0]) from None
    finally:
        for name in [name for name in sys.modules if name not in before]:
            parent, _, child = name.rpartition(".")
            if parent.startswith("tokenpak"):
                module = sys.modules.pop(name)
                holder = sys.modules.get(parent)
                if getattr(holder, child, None) is module:
                    delattr(holder, child)


def _guard_settings() -> Iterator[tuple[str, object]]:
    """Each setting of the Spend Guard, with its default value."""
    policy = _profiles_and_policy()[1]
    defaults = asdict(policy.SpendGuardConfig())
    defaults["default_dollar_cap"] = 0.0  # None: no limit.
    for section in GUARD_SECTIONS:
        for name in policy._KNOWN_SPEND_GUARD_KEYS & defaults.keys():
            yield f"{section}.{name}", defaults[name]
            if name.startswith("rolling_caps_"):
                yield f"{section}.{nested(name)}", defaults[name]


def known_settings() -> dict[str, object]:
    """Each setting that TokenPak reads from the file, with its default value."""
    import yaml

    from tokenpak.core.config_loader import default_settings, generate_default_yaml

    known: dict[str, object] = dict.fromkeys(LIVE_SWITCHES, False)
    known.update(_MORE)
    known.update(default_settings())
    known.update(_leaves(yaml.safe_load(generate_default_yaml())))
    known.update(_guard_settings())
    del known["listen_address"]  # See _ADDRESS.
    return known


def similar(name: str, known: Mapping[str, object]) -> str:
    """`` Similar: a, b.`` or nothing."""
    close = difflib.get_close_matches(name, known, 3)
    return f" Similar: {', '.join(close)}." if close else ""


def _wrong(name: str, value: object, default: object) -> str:
    """What is wrong with the type of *value*, or an empty text."""
    simple = isinstance(value, (bool, int, float, str))
    if isinstance(default, bool):
        words = ("1", "true", "yes", "on", "0", "false", "no", "off")
        return "" if simple and str(value).lower() in words else "must be true or false."
    if isinstance(default, (int, float)):
        kind = "a whole number" if isinstance(default, int) else "a number"
        try:
            number = float(value) if isinstance(value, (int, float, str)) else math.nan
            if isinstance(value, bool) or not math.isfinite(number):
                return f"must be {kind}."
            if isinstance(default, int) and int(value) != number:  # type: ignore[call-overload]
                return f"must be {kind}."
        except (OverflowError, ValueError):
            return f"must be {kind}."
        return "must be 0 or more." if name.startswith(GUARD_SECTIONS) and number < 0 else ""
    if isinstance(default, list):
        return "" if isinstance(value, list) else "must be a list."
    return "must be one value." if isinstance(value, (dict, list)) else ""


def check_settings(data: Mapping[str, Any]) -> list[Problem]:
    """The problems of the settings in *data*, the errors first."""
    from tokenpak.core.config_loader import guard_settings
    from tokenpak.core.config_validator import ConfigValidator
    from tokenpak.core.runtime._proxy_port import SavedPortError, checked_port
    from tokenpak.core.validation_gate import _configured_validation_gate_cap

    try:
        profiles, policy = _profiles_and_policy()
    except ValueError as exc:
        return [Problem(True, "", f"The file was not checked. {exc}.")]
    known = known_settings()

    found: dict[str, Problem] = {}

    def add(error: bool, name: str, text: str) -> None:
        if text:
            found.setdefault(name, Problem(error, name, text))

    for wrong in ConfigValidator().validate(dict(data)):
        add(True, str(wrong.field), f"{wrong.message}. {wrong.suggestion}.")
    proxy = data.get("proxy")
    if isinstance(proxy, dict):
        if proxy.get("port") is not None and data.get("port") is None:
            try:
                checked_port(proxy["port"], "port")
            except SavedPortError:
                add(True, "proxy.port", "must be a whole number from 1 to 65535.")
        if proxy.get("host") not in (None, "127.0.0.1", "localhost", "::1"):
            add(False, "proxy.host", _ADDRESS)

    sections = {name.split(".")[0] for name in known if "." in name}
    for key, value in data.items():
        if key in (*_OPEN_SECTIONS, *_OLD_NAMES, *_CHECKED_FIELDS) or value is None:
            continue
        if key == "listen_address":
            add(False, key, _ADDRESS)
            continue
        if (key in sections or key == "proxy") and not isinstance(value, dict):
            add(True, key, "must hold settings (`name: value`).")
            continue
        names = list(islice(_leaves({key: value}, known), _MOST_NAMES))
        if len(names) == _MOST_NAMES:
            add(False, key, f"has too many names. Only the first {_MOST_NAMES} were checked.")
        for name, content in names:
            if content is None or name in ("proxy.port", "proxy.host", "proxy.provider"):
                continue
            found_by_the_reader = "." not in key and _deep_get(data, name) is not None
            if name in known and (name in _FLAT_NAMES or found_by_the_reader):
                add(True, name, _wrong(name, content, known[name]))
                continue
            if name in known and key not in GUARD_SECTIONS:
                first, _, rest = name.partition(".")
                add(False, name, f"has no effect as one name. Write `{rest}:` below `{first}:`.")
                continue
            last = name.split(".")[-1]
            hint = policy._STALE_KEY_HINTS.get(last, "") if key in GUARD_SECTIONS else ""
            close = similar(name, known) if len(found) < 20 else ""
            # The guard refuses all requests for a name that it does not know.
            add(key in GUARD_SECTIONS, name, f"no setting has this name{hint or '.'}{close}")
    cap = _deep_get(data, "budget.validation_gate_cap")
    if cap is not None:
        try:
            _configured_validation_gate_cap(cap)
        except ValueError:
            add(True, "budget.validation_gate_cap", "must be a whole number, 0 or more.")
    for name, allowed in {**_WORDS, "profile": profiles}.items():
        chosen = _deep_get(data, name)
        if chosen is None or name in found:
            continue
        if not isinstance(chosen, (bool, str)) or str(chosen).strip().lower() not in allowed:
            words = ", ".join(word for word in allowed if word != "false")
            add(True, name, f"must be one of: {words}.")
    if not found.keys() & GUARD_SECTIONS:
        guard: dict[str, Any] = dict(data)
        wrong_names = {_flat(name) for name in found if name.startswith(GUARD_SECTIONS)}
        if wrong_names:  # The guard stops at the first one. The others can be wrong too.
            section = GUARD_SECTIONS[0]
            settings = guard_settings(data).items()
            guard = {
                section: {k: v for k, v in settings if _flat(f"{section}.{k}") not in wrong_names}
            }
        try:
            policy.load_config(raw_config=guard)
        except (OverflowError, TypeError, ValueError) as exc:
            add(True, "spend_guard", str(exc))
    return sorted(found.values(), key=lambda problem: not problem.error)


def check_file(path: Path) -> list[Problem]:
    """The problems of the configuration file *path*.

    Raises ``OSError`` when the file cannot be read, and ``ConfigFileError``
    when it is damaged.
    """
    from tokenpak.core.config import _config_json_path, _read
    from tokenpak.core.config_loader import config_read_path, read_file, with_guard_settings

    data = read_file(path)
    problems = check_settings(data)
    older = _config_json_path()
    path = path.resolve()
    if older.exists() and path != older.resolve() and path == config_read_path().resolve():
        # The guard uses the settings of both files.
        for problem in check_settings(with_guard_settings(data, _read(older))):
            if problem.error and _flat(problem.name) not in {_flat(old.name) for old in problems}:
                problems.insert(0, problem._replace(text=f"{problem.text} See also {older}."))
    return problems
