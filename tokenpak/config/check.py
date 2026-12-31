# SPDX-License-Identifier: Apache-2.0
"""One check of the configuration file, for every command and for the start.

A problem is an *error* when a value is wrong: the proxy then refuses to start,
refuses requests, or uses another value. It is a warning when the setting has no
effect: no part of TokenPak reads the name, or no part uses the value.

``check_variables`` finds the same two faults in the ``TOKENPAK_*`` variables.
"""

from __future__ import annotations

__all__: list[str] = []

import difflib
import importlib.util
import os
import re
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from functools import lru_cache
from itertools import islice
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

from tokenpak.core._dlp_mode import _DLP_MODES
from tokenpak.core._handoff_mode import HANDOFF_MODES, HANDOFF_VARIABLE, resolve_handoff_mode
from tokenpak.core._reroute_mode import (
    REROUTE_VARIABLE,
    SUBAGENT_VARIABLE,
    resolve_reroute_mode,
    resolve_subagent_mode,
)
from tokenpak.core.config_loader import GUARD_SECTIONS, _deep_get, limit_number, plain_number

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
    "estimate_pairs.enabled": False,
    "failover.chain": [],
    "failover.enabled": False,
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
    "reroute.handoff_mode": None,
    "reroute.horizon_turns": 6,
    "reroute.max_handoff_tokens": 2500,
    "reroute.min_handoff_tokens": 400,
    "reroute.min_history_tokens": 12000,
    "reroute.min_savings_pct": 15.0,
    "reroute.min_savings_usd": 0.02,
    "reroute.mode": "advise",
    "reroute.pivot_handoff_tokens": 250,
    "reroute.subagents": "enforce",
    "reroute.write_handoff_pak": True,
    "sdk.cache_markers": False,
    "sdk.policy_version": 2,
    "sdk.tool_ordering": False,
    "status.session_economics.enabled": True,
    "time_forecast_bands.enabled": False,
}

_LATER = "not active yet"
_HELPER = "only for programs that call compact_request_body"
#: Settings whose value no part of TokenPak uses, and what to say about them.
#: ``tests/config/test_unused_settings.py`` compares this list with the code.
UNUSED: dict[str, str] = {
    "budget.total_tokens": "",
    "budget_total_tokens": "",
    "budget.validation_gate_cap": "",
    "capsule.hot_window": "use features.capsule_hot_window",
    "capsule.min_chars": "use features.capsule_min_chars",
    "compression.cache_size": _HELPER,
    "compression.enabled": _LATER,
    "compression.max_chars": _HELPER,
    "compression.max_time_ms": _LATER,
    "compression.max_tokens": _HELPER,
    "compression.threshold_tokens": _HELPER,
    "db": "use the variable TOKENPAK_DB with the path of a ledger",
    "failover.enabled": _LATER,
    "features.budget_controller": "",
    "features.cache_registry": "",
    "features.chat_footer": "",
    "features.compression_dict": _LATER,
    "features.error_normalizer": "",
    "features.failure_memory": "",
    "features.fidelity_tiers": "",
    "features.http100_keepalive": "",
    "features.precondition_gates": "",
    "features.prefix_registry": "",
    "features.query_rewriter": "",
    "features.request_logger": "",
    "features.retrieval_watchdog": "",
    "features.router": "",
    "features.salience_router": "",
    "features.semantic_cache": _LATER,
    "features.session_capsules": "",
    "features.shadow_reader": _HELPER,
    "features.skeleton": _LATER,
    "features.stability_scorer": "",
    "features.strict_mode": "",
    "features.trace": "",
    "features.validation_gate": "",
    "features.validation_gate_soft": "",
    "logging.include_request_body": "the log has only the size",
    "logging.include_response_body": "the log has only the size",
    "plugins.enabled": "the proxy loads plugins, but never runs them",
    "plugins.registry_path": "",
    "rate_limit_rpm": "TokenPak does not limit the requests per minute",
    "spend_guard.audit_min_cost_usd": "",
    "spend_guard.default_basis": "",
    "spend_guard.default_dollar_cap": "use spend_guard.block_cost_usd",
    "spend_guard.dollar_cap_enabled_by_default": "a limit that you set is always on",
    "term_resolver.max_bytes": "use features.term_resolver_max_bytes",
    "term_resolver.top_k": "use features.term_resolver_top_k",
    "upstream.ollama_timeout": "",
    "upstream.timeout": "use TOKENPAK_POOL_READ_TIMEOUT",
    "validation.strict": "use validation.mode: strict",
    "vault.inject_min_prompt": "",
    "vault.inject_skip_models": "",
}

#: The variables of TokenPakGuard for settings in this list.
_GUARD_VARIABLES = {
    "spend_guard.default_basis": "TOKENPAK_SPEND_GUARD_DEFAULT_BASIS",
    "spend_guard.dollar_cap_enabled_by_default": "TOKENPAK_SPEND_GUARD_DOLLAR_CAP_ENABLED",
    "tokenpak_guard.default_basis": "TOKENPAK_GUARD_DEFAULT_BASIS",
    "tokenpak_guard.dollar_cap_enabled_by_default": "TOKENPAK_GUARD_DOLLAR_CAP_ENABLED",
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
    "reroute.handoff_mode": HANDOFF_MODES,
    "security.dlp_mode": _DLP_MODES,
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
    """The names of the profiles, and the module with the rules of TokenPakGuard.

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
            from tokenpak.proxy.tokenpak_guard import policy

            return tuple(_PROFILE_PRESETS), policy
    except ValueError as exc:  # A variable. Its value can be a key in the wrong place.
        text = str(exc)
        wrong = [
            name
            for name, value in os.environ.items()
            if name.startswith("TOKENPAK_") and repr(value) in text
        ]
        text = f"{' or '.join(wrong)} has a wrong value" if wrong else text.partition(":")[0]
        raise ValueError(text) from None
    finally:
        for name in [name for name in sys.modules if name not in before]:
            parent, _, child = name.rpartition(".")
            if parent.startswith("tokenpak"):
                module = sys.modules.pop(name)
                holder = sys.modules.get(parent)
                if getattr(holder, child, None) is module:
                    delattr(holder, child)


def _guard_limits() -> Any:
    """The settings of the guard, for a command that deletes what its limits count.

    In place of a wrong value, the proxy takes the built-in one, which can look back
    for a shorter time. So a wrong setting raises ``ValueError`` here.
    """
    from tokenpak.core.config_loader import config_load_error, config_read_path, load_config

    limits = _profiles_and_policy()[1].load_config()
    damaged = config_load_error()  # Without a file, the defaults count.
    if damaged:
        raise ValueError(f"{damaged[0]}: {damaged[1]}")
    for name, variable in (
        ("session_window_seconds", "SESSION_WINDOW_SECONDS"),
        ("rolling_caps_window_seconds", "ROLLING_WINDOW_SECONDS"),
    ):
        if getattr(limits, name) < 0:  # The check of the variables allows it.
            raise ValueError(f"{name} (TOKENPAK_SPEND_GUARD_{variable}) must be 0 or more")
    path = config_read_path()
    # Without the file, the guard still reads the settings of an older config.json.
    problems = check_file(path) if path.exists() else check_settings(load_config())
    problems += check_variables(os.environ, names=False)
    for problem in problems:
        of_the_guard = problem.name.startswith(
            (*GUARD_SECTIONS, "TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_")
        )
        if problem.error and (of_the_guard or not problem.name):
            raise ValueError(str(problem))
    return limits


def _guard_settings() -> Iterator[tuple[str, object]]:
    """Each setting of TokenPakGuard, with its default value."""
    policy = _profiles_and_policy()[1]
    defaults = asdict(policy.TokenPakGuardConfig())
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


def _is(value: object, default: object) -> bool:
    """Whether *value*, perhaps the text of a variable, is the *default*."""
    if isinstance(default, bool):
        return (str(value).strip().lower() in ("1", "true", "yes", "on")) == default
    if isinstance(default, (int, float)):
        try:
            return float(str(value)) == default
        except ValueError:
            return False
    return str(value) == str(default)


def _not_used(names: Iterable[str], of: Mapping[str, str]) -> list[Problem]:
    """One warning for all *names* that change nothing."""
    texts = [f"{name} ({of[name]})" if of[name] else name for name in sorted(names)]
    text = f"This version does not use: {', '.join(texts)}."
    return [Problem(False, "", text)] if texts else []


@lru_cache(maxsize=1)
def variables_in_the_code() -> frozenset[str]:
    """Each ``TOKENPAK_*`` name in the code of TokenPak and TokenPak Pro."""
    names: set[bytes] = set()
    for package in ("tokenpak", "tokenpak_paid"):
        spec = importlib.util.find_spec(package)
        for root in map(Path, (spec and spec.submodule_search_locations) or ()):
            for file in root.rglob("*"):
                if file.suffix in (".py", ".sh", ".ps1", ".cmd"):
                    if "tests" not in file.relative_to(root).parts:
                        with suppress(OSError):  # For example a folder with this name.
                            text = file.read_bytes()
                            names.update(re.findall(rb"""["'$%{:](TOKENPAK_\w+)""", text))
    return frozenset(name.decode("ascii", "ignore") for name in names)


#: ``int(os.environ.get("TOKENPAK_…"``, ``int(env["TOKENPAK_…"]`` and
#: ``get("name", 1, "TOKENPAK_…", int)``.
_NUMBER_VARIABLE = re.compile(
    rb"""\b(int|float)\(\s*(?:(?:os\.)?environ\.get\(|\w+\[)\s*"(TOKENPAK_\w+)"(.*)"""
    rb"""|"(TOKENPAK_\w+)",\s*(?:"\w+",\s*)?(int|float)\b"""
)


#: ``proxy/memory_guard.py`` reads these in a loop, and refuses an empty one.
_MEMORY_NUMBERS = {
    "TOKENPAK_MEMORY_TARGET_MB": int,
    "TOKENPAK_MEMORY_CEILING_MB": int,
    "TOKENPAK_MEMORY_CHECK_SECS": float,
    "TOKENPAK_MEMORY_COOLDOWN_SECS": float,
}


@lru_cache(maxsize=1)
def number_variables() -> dict[str, tuple[type, bool]]:
    """Each variable that the proxy reads as a number, its type, and if it can be empty."""
    from tokenpak.core.config_loader import setting_variables

    spec = importlib.util.find_spec("tokenpak")
    found: dict[str, tuple[type, bool]] = {
        name: (_MEMORY_NUMBERS[name], False) for name in _MEMORY_NUMBERS
    }
    for root in map(Path, (spec and spec.submodule_search_locations) or ()):
        others = (root / "core/config_loader.py", root / "vault/retrieval/vault_index.py")
        for file in (*(root / "proxy").rglob("*.py"), *others):
            for kind, name, rest, other, cast in _NUMBER_VARIABLE.findall(file.read_bytes()):
                type_ = int if (kind or cast) == b"int" else float
                # get() and TokenPakGuard take an empty variable for a missing one.
                can_be_empty = bool(other) or b" or " in rest
                variable = (name or other).decode()
                found[variable] = (type_, can_be_empty and found.get(variable, (type_, True))[1])
    # Only ProxyServer() without a port refuses an empty one. Each command gives it a port.
    found["TOKENPAK_PORT"] = (int, True)
    settings = setting_variables()
    for name in UNUSED.keys() & settings.keys():  # These have a message of their own.
        found.pop(settings[name], None)
    return found


def _wrong_numbers(environ: Mapping[str, str]) -> list[Problem]:
    """An error for each variable that must be a number and is none."""
    if not any(name.startswith("TOKENPAK_") for name in environ):
        return []
    problems = []
    for name, (type_, can_be_empty) in sorted(number_variables().items()):
        value = environ.get(name)
        if value is None or (can_be_empty and not value.strip()):
            continue
        kind = "a whole number" if type_ is int else "a number"
        try:
            type_(value)
        except ValueError:
            problems.append(Problem(True, name, f"must be {kind}."))
            continue
        if name.startswith(("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_")):
            number = plain_number(value, type_)
            if number is None or number < 0:
                problems.append(Problem(True, name, f"must be {kind}, 0 or more."))
    return problems


def check_variables(environ: Mapping[str, str], *, names: bool = True) -> list[Problem]:
    """A warning for each variable that changes nothing, and an error for a wrong value.

    Without *names* only the known ones: the search for names that nothing reads
    goes through the complete code (about 0.2 s).
    """
    from tokenpak.core.config_loader import setting_variables

    problems = _wrong_numbers(environ)
    if "TOKENPAK_DLP_MODE" in environ:
        from tokenpak.security.dlp import InvalidDLPModeError, normalize_dlp_mode

        try:
            normalize_dlp_mode(environ["TOKENPAK_DLP_MODE"], source="TOKENPAK_DLP_MODE")
        except InvalidDLPModeError:
            problems.append(
                Problem(
                    True,
                    "TOKENPAK_DLP_MODE",
                    f"must be one of: {', '.join(_DLP_MODES)}. An empty value is not valid.",
                )
            )
    if not resolve_handoff_mode({}, environ).valid:
        words = ", ".join(HANDOFF_MODES)
        problems.append(Problem(True, HANDOFF_VARIABLE, f"must be one of: {words}."))
    for variable, resolve in (
        (REROUTE_VARIABLE, resolve_reroute_mode),
        (SUBAGENT_VARIABLE, resolve_subagent_mode),
    ):
        _, name, wrong_mode = resolve(None, environ)
        if variable in environ and wrong_mode:
            problems.append(Problem(True, name, wrong_mode))
    settings = setting_variables() | _GUARD_VARIABLES
    try:
        known = known_settings()
    except ValueError as exc:
        return problems or [Problem(True, "", f"The variables were not checked. {exc}.")]
    used = {variable for name, variable in settings.items() if _flat(name) not in UNUSED}
    found = {
        variable: UNUSED[_flat(name)].replace(
            "use validation.mode: ", "use TOKENPAK_REQUEST_VALIDATION="
        )
        for name, variable in settings.items()
        if _flat(name) in UNUSED
        and variable not in used
        and not UNUSED[_flat(name)].startswith(("use features.", "use the variable"))
        and not _is(environ.get(variable) or known[name], known[name])
    }
    problems += _not_used(found, found)
    if names:
        read = variables_in_the_code() | set(settings.values())
        starts = tuple(name for name in read if name.endswith("_"))
        for name in sorted(environ):
            if name.startswith("TOKENPAK_") and name not in read and not name.startswith(starts):
                text = f"no part of TokenPak reads this variable.{similar(name, read)}"
                problems.append(Problem(False, name, text))
    return problems


def similar(name: str, known: Iterable[str]) -> str:
    """`` Similar: a, b.`` or nothing."""
    close = difflib.get_close_matches(name, sorted(known), 3)
    return f" Similar: {', '.join(close)}." if close else ""


def _wrong_sdk_policy_version(value: object) -> str:
    """Validate ``features.sdk_policy_version`` / ``sdk.policy_version`` strictly aligned with runtime.

    Accepts strictly positive whole integers (>= 1) or bounded ASCII decimal
    strings (no sign prefix like ``+2``, no float/decimal like ``2.0``, no bool,
    no ``null``, no ``0``/negative).
    """
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        return "must be a whole number, 1 or more."
    if isinstance(value, int):
        return "" if value >= 1 else "must be a whole number, 1 or more."
    if isinstance(value, str):
        text = value.strip()
        if text and len(text) <= 16 and text.isascii() and text.isdecimal():
            try:
                if int(text) >= 1:
                    return ""
            except ValueError:
                pass
    return "must be a whole number, 1 or more."


def _wrong_sdk_bool(value: object) -> str:
    """Validate SDK boolean flags aligned with ``_sdk_transforms._enabled``.

    Rejects raw integers/floats (e.g. ``1``/``0``) because ``_enabled()`` accepts
    only YAML booleans and explicit boolean strings.
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, str) and value.strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    ):
        return ""
    return "must be true or false."


def _wrong(name: str, value: object, default: object) -> str:
    """What is wrong with the type of *value*, or an empty text."""
    if name in ("features.sdk_policy_version", "sdk.policy_version"):
        return _wrong_sdk_policy_version(value)
    if name in (
        "features.sdk_tool_ordering",
        "features.sdk_cache_markers",
        "sdk.tool_ordering",
        "sdk.cache_markers",
    ):
        return _wrong_sdk_bool(value)
    simple = isinstance(value, (bool, int, float, str))
    if isinstance(default, bool):
        words = ("1", "true", "yes", "on", "0", "false", "no", "off")
        return "" if simple and str(value).lower() in words else "must be true or false."
    if isinstance(default, (int, float)):
        kind = "a whole number" if isinstance(default, int) else "a number"
        if plain_number(value, type(default)) is None:
            return f"must be {kind}."
        guard = name.startswith(GUARD_SECTIONS)
        return "must be 0 or more." if guard and limit_number(name, value) is None else ""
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
    without_effect: list[str] = []

    def add(error: bool, name: str, text: str) -> None:
        if text and (name not in found or (error and not found[name].error)):
            found[name] = Problem(error, name, text)  # An error counts before a warning.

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

    cap = _deep_get(data, "budget.validation_gate_cap")
    if cap is not None:
        try:
            _configured_validation_gate_cap(cap)
        except ValueError:
            add(True, "budget.validation_gate_cap", "must be a whole number, 0 or more.")

    # Explicit `null` on SDK policy version keys fails closed at runtime; surface as error.
    for _sec_name, _key_name, _full_name in (
        ("features", "sdk_policy_version", "features.sdk_policy_version"),
        ("sdk", "policy_version", "sdk.policy_version"),
    ):
        _sec = data.get(_sec_name)
        if isinstance(_sec, dict) and _key_name in _sec and _sec[_key_name] is None:
            add(True, _full_name, "must be a whole number, 1 or more.")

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
                usual = f"spend_guard.{name.partition('.')[2]}" if key in GUARD_SECTIONS else name
                if usual in UNUSED and name not in found and not _is(content, known[name]):
                    without_effect.append(usual)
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
    for name, allowed in {**_WORDS, "profile": profiles}.items():
        chosen = _deep_get(data, name)
        if name == "security.dlp_mode" and _deep_get(data, name, "") is None:
            chosen = ""  # The name without a value. The proxy refuses each request.
        if chosen is None or name in found:
            continue
        if not isinstance(chosen, (bool, str)) or str(chosen).strip().lower() not in allowed:
            words = ", ".join(word for word in allowed if word != "false")
            add(True, name, f"must be one of: {words}.")
    reroute = data.get("reroute")
    if isinstance(reroute, dict):
        for name, resolve in (
            ("reroute.mode", resolve_reroute_mode),
            ("reroute.subagents", resolve_subagent_mode),
        ):
            if name not in found:
                add(True, name, resolve(reroute.get(name.partition(".")[2]), {})[2])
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
            for name, text in policy.low_hard_stops(policy.load_config(raw_config=guard)):
                named = (section for section in GUARD_SECTIONS if name in (data.get(section) or {}))
                add(False, f"{next(named, GUARD_SECTIONS[-1])}.{name}", text)
        except (OverflowError, TypeError, ValueError) as exc:
            add(True, "spend_guard", str(exc))
    problems = [*found.values(), *_not_used(without_effect, UNUSED)]
    return sorted(problems, key=lambda problem: not problem.error)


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
        # The guard uses the settings of both files. So a hard stop can be below a hold of
        # the other file, or not be below the one that counts.
        problems = [old for old in problems if "counts as written" not in old.text]
        for problem in check_settings(with_guard_settings(data, _read(older))):
            if (problem.error or "counts as written" in problem.text) and _flat(
                problem.name
            ) not in {_flat(old.name) for old in problems if old.error}:
                problems.insert(0, problem._replace(text=f"{problem.text} See also {older}."))
    return problems
