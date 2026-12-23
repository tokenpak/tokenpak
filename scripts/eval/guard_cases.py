# SPDX-License-Identifier: Apache-2.0
"""Bounded synthetic inputs for the offline TokenPakGuard projection comparison."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from tokenpak.proxy.tokenpak_guard import _context_window, estimator, policy

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
CATALOG = ROOT / "tokenpak" / "models" / "data" / "seed_catalog.json"
WINDOWS = json.loads(CATALOG.read_bytes())["context_windows"]
DEFAULTS = policy.TokenPakGuardConfig()


def encode(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Route:
    name: str
    provider: str
    model: str
    field: str

    @property
    def window(self):
        # The registry also attempts prefix inference. Only use an exact catalog
        # entry or the explicitly dated fixture's base model, with agreement.
        key = self.model.removesuffix("-20241022")
        declared = WINDOWS.get(key)
        if declared is not None and (type(declared) is not int or declared <= 0):
            raise ValueError("Unsupported fixture window")
        if _context_window.get_model_max_context(self.model) != declared:
            raise ValueError("Registry and fixture catalog disagree")
        return declared

    @property
    def thresholds(self):
        window = self.window
        if window is None:
            return DEFAULTS.block_tokens, DEFAULTS.hard_block_tokens
        return (
            window * DEFAULTS.default_context_window_percent // 100,
            window * DEFAULTS.hard_stop_context_window_percent // 100,
        )

    def turn(self, text):
        if self.field == "contents":
            return {"role": "user", "parts": [{"text": text}]}
        return {"role": "user", "content": text}

    def usage(self, total):
        cache = total // 2
        if self.provider == "anthropic":
            return dict(
                input_tokens=total - cache,
                cache_read_input_tokens=cache,
                cache_creation_input_tokens=0,
                output_tokens=7,
            )
        if self.provider == "google":
            return dict(
                promptTokenCount=total, cachedContentTokenCount=cache, candidatesTokenCount=7
            )
        if self.field == "messages":
            return dict(
                prompt_tokens=total,
                prompt_tokens_details={"cached_tokens": cache},
                completion_tokens=7,
            )
        return dict(
            input_tokens=total, input_tokens_details={"cached_tokens": cache}, output_tokens=7
        )


MESSAGES = Route("anthropic_messages", "anthropic", "claude-3-5-sonnet-20241022", "messages")
CHAT = Route("openai_chat", "openai", "gpt-4o-mini", "messages")
GENERATE = Route("google_generate", "google", "gemini-2.0-flash", "contents")
CODEX = Route("codex_responses", "openai-codex", "gpt-5.3-codex", "input")
RESPONSES = Route("astra_responses", "openai", "gpt-6.3-astra", "input")
DOCUMENTS = Route("sonnet_documents", "anthropic", "claude-sonnet-4-5", "messages")
ROUTES = (MESSAGES, CHAT, GENERATE, CODEX, RESPONSES, DOCUMENTS)


@dataclass(frozen=True)
class Case:
    route: Route
    source: str
    shape: str
    body: bytes
    previous: bytes | None = None
    usage: dict | None = None
    cache: str = "unknown"
    linked: bool = True
    label: int | None = None
    previous_route: Route | None = None
    target_cache: int | None = None
    target_output: int | None = None


def padding(length):
    if type(length) is not int or not 0 < length <= 8_000_000:
        raise ValueError("Fixture exceeds the replay size limit")
    return "X" * length


def continuation(route, length=4096):
    before = {"model": route.model, route.field: [route.turn(padding(length))]}
    after = {**before, route.field: before[route.field] + [route.turn("next" * 32)]}
    return Case(route, "control", "warm", encode(after), encode(before), route.usage(800), "warm")


def boundaries(route):
    # The labels are adversarial test inputs, never observed provider usage.
    output = estimator.estimate(continuation(route).body, route.model).projected_output_tokens
    for name, threshold in zip(("soft", "hard"), route.thresholds):
        for delta in (-1, 0, 1):
            label = threshold + delta - (0 if route.window else output)
            for density, suffix in (("uniform", 32), ("dense", 64)):
                prior = label - suffix
                yield replace(
                    continuation(route, 4 * (prior + 80)),
                    source="boundary",
                    shape=f"{density}_{name}_{delta:+d}",
                    usage=route.usage(prior),
                    label=label,
                )


def controls(route):
    case = continuation(route)
    yield case
    yield replace(case, shape="expired", cache="expired")
    yield replace(case, shape="cache_unknown", cache="unknown")
    yield replace(case, shape="missing_usage", usage=None)
    yield replace(case, shape="incomplete", linked=False)
    yield replace(case, shape="conflicting", usage={**case.usage, "total_tokens": 1})
    partial = {
        k: v
        for k, v in case.usage.items()
        if k not in {"output_tokens", "completion_tokens", "candidatesTokenCount"}
    }
    yield replace(case, shape="partial", usage=partial)
    body = json.loads(case.body)
    first, last = body[route.field]
    for name, history in (
        ("rewritten", [route.turn("edited"), last]),
        ("compacted", [route.turn("short summary")]),
        ("over_bound", [first, route.turn("Y" * 129)]),
    ):
        yield replace(case, shape=name, body=encode({**body, route.field: history}))
    if route.field == "input":
        opaque = {"type": "reasoning", "encrypted_content": "Q" * 4096}
        file = route.turn([{"type": "input_file", "file_id": "local_fixture"}])
        for name, item in (("new_opaque", opaque), ("unreadable_file", file)):
            yield replace(case, shape=name, body=encode({**body, "input": [first, item]}))
    if route == CHAT:
        old = json.loads(case.previous)
        tool = json.loads((FIXTURES / "openai_chat_request.json").read_bytes())["tools"][0]
        tools = [tool, {**tool, "function": {**tool["function"], "name": "lookup"}}]
        first_bytes = encode({**old, "tools": tools})
        reordered = [{**t, "function": dict(reversed(list(t["function"].items())))} for t in tools]
        for name, changed in (("tool_reorder", tools[::-1]), ("tool_key_order", reordered)):
            yield replace(
                case, shape=name, previous=first_bytes, body=encode({**body, "tools": changed})
            )
        old_route = replace(route, model="gpt-4o")
        yield replace(
            case,
            shape="model_change",
            previous_route=old_route,
            previous=encode({**old, "model": old_route.model}),
        )
        yield replace(
            case, shape="route_change", previous_route=replace(route, provider="openai-codex")
        )


def documents():
    # Unknown bytes are never fetched. Contrast a known small file and make
    # sure the readable portion alone can still reach a hard stop.
    sources = {
        "inline": {"type": "base64", "media_type": "text/plain", "data": "aGVsbG8gd29ybGQ="},
        "file_id": {"type": "file", "file_id": "fixture"},
        "url": {"type": "url", "url": "https://example.invalid/fixture.pdf"},
    }
    for name in ("inline", "file_id", "url", "hard_with_file"):
        hard = name == "hard_with_file"
        source = sources["file_id" if hard else name]
        text = padding(4 * DOCUMENTS.thresholds[1]) if hard else "Summarize."
        content = [{"type": "text", "text": text}, {"type": "document", "source": source}]
        body = encode(
            {"model": DOCUMENTS.model, "messages": [DOCUMENTS.turn(content)], "max_tokens": 50}
        )
        yield Case(DOCUMENTS, "file", name, body)


def loopback():
    """Reconstruct the two synthetic SGR-03 sends, byte-checked against the original trace."""

    def user(text):
        return {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }

    history = [
        user("Review code"),
        {"role": "assistant", "content": "ledger totals " * 50000},
        {"type": "reasoning", "encrypted_content": "X" * 1300000},
        user("Check the invoice math"),
    ]
    extra = [
        user("yes"),
        {"type": "custom_tool_call", "call_id": "1", "name": "read_fixture", "input": "sample"},
        {"type": "custom_tool_call_output", "call_id": "1", "output": "fixture data " * 40},
    ]
    previous = None
    for shape, items, digest in (
        ("opaque", history, "a50344a89804c053f4ad5df1f44ddb929e4fb218d92d448ce6f6601f1614847d"),
        (
            "opaque_plus_tool",
            history + extra,
            "30391a83429d96afadf20986059d39d07562d02b1eec8be3643e49e37673bbf5",
        ),
    ):
        body = json.dumps({"model": RESPONSES.model, "input": items}).encode()
        if sha256(body).hexdigest() != digest:
            raise ValueError("SGR-03 synthetic fixture changed")
        # Stub usage is a fixed label, never an eligible anchor.
        yield Case(
            RESPONSES,
            "sgr03_stub",
            shape,
            body,
            previous=previous,
            linked=False,
            label=220000,
            target_output=5,
        )
        previous = body
