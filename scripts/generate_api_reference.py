#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Generate docs/API_REFERENCE.md from the two supported Python import surfaces.

Edit scripts/sdk_reference_intro.md for the runnable examples. Run
python scripts/generate_api_reference.py --check to detect stale output.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import re
import sys
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT_FILE = ROOT / "docs" / "API_REFERENCE.md"
INTRO = Path(__file__).with_name("sdk_reference_intro.md")
PACKAGES = ("tokenpak", "tokenpak.sdk")

# These are navigation groups only. The packages decide which names exist.
_GROUPS = {
    "Prompts and compilation": "pack_prompt count_tokens ContextPack PackBlock CompiledResult CompileReport Decision Action",
    "Clients and decisions": "TokenPakClient AsyncTokenPakClient DEFAULT_PROXY_URL parse_control_plane_error parse_reroute_headers RerouteHeaderSummary SpendGuardBlockedError SessionRerouteError tpk_directive prepend_tpk_directive evaluate_reroute RerouteDecision",
    "Provider adapters": "wrap_anthropic wrap_openai TokenPakAdapter AnthropicAdapter OpenAIAdapter LangChainAdapter LiteLLMAdapter TokenPakAdapterError TokenPakConfigError TokenPakAuthError TokenPakTimeoutError",
    "Handoffs and portable context": "TokenPak HandoffBlock HandoffWire Handoff HandoffManager HandoffStatus ContextRef Pak PakSubtype",
    "Storage and budgeting": "Block BlockRegistry CacheManager TelemetryCollector CompletionTracker Budgeter BudgetBlock",
    "Engines and entry point": "CompressionEngine HeuristicEngine get_engine main",
}

_DESCRIPTIONS = {
    "pack_prompt": "Compile instructions, documents and conversation history into plain text.",
    "ContextPack": "Compile named blocks in priority order within a token budget.",
    "count_tokens": "Count text locally using the configured tokenizer or the fallback estimator.",
    "PackBlock": "One named input to a context pack. Keep its ID stable across compilations.",
    "CompiledResult": "The compiled text and the report that explains how the budget was used.",
    "TokenPak": "A container of named handoff blocks. For prompt budgets use `ContextPack`.",
    "HandoffWire": "A serializable handoff with a sender, a recipient and a `TokenPak` of context.",
    "Action": "The outcome of a block decision during compilation.",
    "HandoffStatus": "State of a handoff as it moves between participants.",
    "main": "Run the command-line interface using the current process arguments.",
    "TokenPakClient": "Synchronously inspect the local proxy and request projections.",
    "AsyncTokenPakClient": "Await the same proxy operations inside an async context manager.",
    "DEFAULT_PROXY_URL": "The fallback loopback address when no proxy URL or port is supplied.",
    "TokenPakAdapter": "Base class for provider adapters. Instantiate a concrete adapter for your provider.",
    "CompressionEngine": "Base interface for compaction. Use `get_engine()` to choose an implementation.",
    "wrap_openai": "Configure an existing OpenAI client in place for the TokenPak proxy.",
    "wrap_anthropic": "Configure an existing Anthropic client in place for the TokenPak proxy.",
    "AnthropicAdapter": "Prepare and send Messages requests to a proxy using a provider key.",
    "OpenAIAdapter": "Prepare and send Chat Completions and Responses requests to a proxy using a provider key.",
    "tpk_directive": "Build a leading TokenPak directive. With a cost ceiling and a token ceiling, only the cost ceiling is sent. It is the same function under each name, and writes the earlier form of the prefix, which each proxy version reads. The clients have a `tpk_directive()` that asks the proxy.",
    "parse_reroute_headers": "Read a recommendation from response headers. Returns `None` when the action is absent.",
    "parse_control_plane_error": "Translate the HTTP 402 or 503 body of a refusal by TokenPak. Returns `None` for other responses.",
    "RerouteHeaderSummary": "Session routing advice and any measurements supplied by the proxy.",
    "RerouteDecision": "The result of evaluating whether to continue a session or start a new one.",
    "Block": "An indexed content record. Use `PackBlock` for prompt compilation.",
    "Pak": "A portable knowledge bundle with scope, provenance and retention information.",
}
_CLIENT_METHODS = {
    "health": "Check whether the proxy is responding.",
    "status": "Read the current proxy status.",
    "stats": "Fetch live proxy counters.",
    "savings": "Read savings over the requested interval.",
    "tpk_directive": "Build a directive from the options of the function `tpk_directive()`. It asks the proxy for its version and writes `[TPK: ...]` if the proxy reads that, else the earlier form.",
    "forecast": "Project input and output usage, cost and timing for a request.",
    "count_tokens": "Count input at the proxy without requesting a completion.",
    "reroute": "Evaluate session options. Disable `include_handoff` to skip handoff generation.",
    "session_economics": "Read the recorded cost, burn rate and guard state for a session.",
    "cache_audit": "Inspect the selected cache history. Use `hours=None` for all recorded hours.",
    "list_handoffs": "List saved handoff files, optionally filtering by session.",
    "handoffs": "Alias for `list_handoffs()`.",
    "close": "Close the HTTP client if TokenPak created it.",
    "aclose": "Close the async HTTP client if TokenPak created it.",
}


def exports() -> Iterator[tuple[str, str, Any]]:
    """Resolve public imports, including lazy attributes and exported submodules."""
    for namespace in PACKAGES:
        package = importlib.import_module(namespace)
        for name in package.__all__:
            if name.startswith("_"):
                continue
            try:
                value = getattr(package, name)
            except AttributeError:
                # "from package import name" also tries the named submodule.
                value = importlib.import_module(f"{namespace}.{name}")
            yield namespace, name, value


def _hint(annotation: Any) -> str:
    if annotation is inspect.Signature.empty:
        return ""
    if isinstance(annotation, str):
        result = annotation.strip("'\"")
    else:
        result = inspect.formatannotation(annotation)
    return re.sub(r"\b(?:tokenpak(?:\.\w+)*|typing)\.", "", result)


def _default(value: object) -> str:
    text = repr(value)
    if re.search(r" at 0x[0-9A-Fa-f]+>", text):
        raise ValueError("Unstable default. Give this parameter a portable representation.")
    return text


def signature(name: str, obj: Any, *, bound: bool = False) -> str:
    """Keep parameter kinds and defaults. Display the call as the reader writes it."""
    sig = inspect.signature(obj)
    parts = []
    needs_star = True
    positional_only = False
    for index, parameter in enumerate(sig.parameters.values()):
        if bound and index == 0 and parameter.name in {"self", "cls"}:
            continue
        kind = parameter.kind
        if positional_only and kind is not parameter.POSITIONAL_ONLY:
            parts.append("/")
        positional_only = kind is parameter.POSITIONAL_ONLY
        prefix = ""
        if kind is parameter.VAR_POSITIONAL:
            prefix = "*"
            needs_star = False
        elif kind is parameter.VAR_KEYWORD:
            prefix = "**"
        elif kind is parameter.KEYWORD_ONLY and needs_star:
            parts.append("*")
            needs_star = False
        hint = _hint(parameter.annotation)
        default = parameter.default
        piece = prefix + parameter.name
        if hint:
            piece += ": " + hint
        if default is not inspect.Parameter.empty:
            piece += (" = " if hint else "=") + _default(default)
        parts.append(piece)
    if positional_only:
        parts.append("/")
    prefix = "await " if inspect.iscoroutinefunction(obj) else ""
    result = _hint(sig.return_annotation) if not inspect.isclass(obj) else ""
    suffix = " -> " + result if result else ""
    params = ", ".join(parts)
    if len(prefix + name + params + suffix) > 84 and len(parts) > 1:
        params = "\n    " + ",\n    ".join(parts) + ",\n"
    return f"{prefix}{name}({params}){suffix}"


def _summary(obj: Any) -> str:
    doc = inspect.getdoc(obj) or ""
    lines = doc.strip().splitlines()
    if not lines:
        return ""
    first = lines[0].strip()
    if first.startswith(getattr(obj, "__name__", "-") + "(") or first == "An enumeration.":
        return ""
    first = re.sub(r":(?:class|func|meth|attr|mod):", "", first)
    first = first.replace("``", "`").replace(";", ".")
    if not first.endswith((".", "!", "?")):
        stop = re.search(r"\.(?:\s`$)", " ".join(lines[:3]))
        if stop:
            first = " ".join(lines[:3])[: stop.end()].strip()
        else:
            return ""
    return first.replace("``", "`")


def _members(cls: type[Any]) -> Iterator[tuple[str, Any]]:
    # Include inherited methods defined by TokenPak, not object or Enum internals.
    seen = set()
    for base in cls.__mro__:
        if not base.__module__.startswith("tokenpak."):
            continue
        for name, descriptor in vars(base).items():
            if name.startswith("_") or name in seen:
                continue
            seen.add(name)
            if isinstance(descriptor, property):
                yield name, descriptor
            elif isinstance(descriptor, (classmethod, staticmethod)) or inspect.isfunction(
                descriptor
            ):
                yield name, getattr(cls, name)


def _entry(namespace: str, name: str, obj: Any, aliases: list[str]) -> list[str]:
    result = [f"### `{namespace}.{name}`", ""]
    if aliases:
        result.extend(["Also available as " + ", ".join(f"`{x}`" for x in aliases) + ".", ""])
    summary = _DESCRIPTIONS.get(name) or _summary(obj)
    if summary:
        result.extend([summary, ""])
    if inspect.isclass(obj) and issubclass(obj, Enum):
        result.extend(["| Member | Value |", "| --- | --- |"])
        result.extend(f"| `{name}.{x.name}` | `{x.value!r}` |" for x in obj)
        result.append("")
    elif not callable(obj):
        return [*result, "```text", f"{name} = {obj!r}", "```", ""]
    else:
        result.extend(["```text", signature(name, obj), "```", ""])
    if not inspect.isclass(obj):
        return result
    for method, fn in _members(obj):
        result.extend([f"#### `{name}.{method}`", ""])
        if isinstance(fn, property):
            summary = _summary(fn)
            kind = _hint(inspect.signature(fn.fget).return_annotation) if fn.fget else ""
            result.extend([f"Property of type `{kind}`." if kind else "Property.", ""])
        else:
            summary = _summary(fn)
            if method == "call":
                summary = "Prepare, send and parse a request through this adapter."
            elif name == "ContextPack" and method == "compile":
                summary = (
                    "Compile the prompt and inspect the budget decisions in the returned report."
                )
            elif name == "BlockRegistry" and method == "search":
                summary = "Find indexed content that matches the search terms."
            elif name in ("TokenPakClient", "AsyncTokenPakClient"):
                summary = _CLIENT_METHODS.get(method, summary)
            result.extend(["```text", signature(method, fn, bound=True), "```", ""])
        if summary:
            result.extend([summary, ""])
    return result


def build_markdown() -> str:
    all_exports = list(exports())
    pending = {}
    names: dict[int, list[str]] = {}
    modules = []
    for namespace, name, obj in all_exports:
        path = f"{namespace}.{name}"
        if inspect.ismodule(obj):
            modules.append(path)
            continue
        key = id(obj)
        pending[key] = (namespace, name, obj)
        names.setdefault(key, []).append(path)

    lines = [
        INTRO.read_text(encoding="utf-8").strip(),
        "",
        "<!-- Generated by scripts/generate_api_reference.py. Edit scripts/sdk_reference_intro.md or the public API. -->",
        "",
    ]
    by_name = {name: id(obj) for _, name, obj in all_exports}
    for group, order in [*_GROUPS.items(), ("Additional exports", " ".join(sorted(by_name)))]:
        members = [by_name[n] for n in order.split() if n in by_name]
        if not any(k in pending for k in members):
            continue
        lines.extend([f"## {group}", ""])
        for key in members:
            if key not in pending:
                continue
            namespace, name, obj = pending.pop(key)
            aliases = [v for v in names[key] if v != f"{namespace}.{name}"]
            lines.extend(_entry(namespace, name, obj, aliases))
    if pending:
        raise ValueError("Two different exports use the same name. Add an explicit heading.")
    if modules:
        lines.extend(
            [
                "## Public submodules",
                "",
                "These names export modules. Their integrations may need extra dependencies.",
                "",
            ]
        )
        lines.extend(f"- `{path}`" for path in sorted(modules))
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT_FILE, help="Destination Markdown file")
    parser.add_argument(
        "--check", action="store_true", help="Fail on a stale reference without writing"
    )
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    text = build_markdown()
    if args.check:
        if args.out.is_file() and args.out.read_text(encoding="utf-8") == text:
            print(f"Current: {args.out}")
            return 0
        print(
            f"Stale reference. Run python scripts/generate_api_reference.py --out {args.out}",
            file=sys.stderr,
        )
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
