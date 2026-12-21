# SPDX-License-Identifier: Apache-2.0
"""Pluggable adapter system for prove runs.

NOTE — Privacy scope: this module is the proving/benchmarking harness
(invoked via ``tokenpak test``). It is NOT imported by production proxy
or services code. When ``log_path`` is supplied, this module writes
transcripts (including raw user prompts) to the user-specified log
file — this is opt-in developer-tool behavior, not a production
persistence path. Production raw-text persistence is governed by
tokenpak's documented persistence and telemetry policies.

An adapter encodes how to execute a turn against a specific
(platform, provider, model) combination and extract metrics from it.

Three axes, all user-extensible:

  **Provider format** — how to build the HTTP request body and parse
  the streaming response for a given LLM provider's API shape:
    - ``anthropic``:  /v1/messages, SSE with message_start/delta
    - ``openai``:     /v1/chat/completions, SSE with choices[].delta
                      (also covers xAI/Grok, Together, Fireworks, etc.)
    - ``google``:     /v1beta/models/…:streamGenerateContent

  **Platform** — how the request reaches the provider:
    - ``api``:   direct HTTPS to provider
    - ``proxy``: HTTPS through the tokenpak proxy
    - ``cli``:   subprocess (``claude -p`` or ``codex exec``, also with ``tokenpak`` before)

  **Model + pricing** — selected from the built-in table or user config,
  with seed catalog rates for built-in models when available.

Users register custom providers in ``~/.tokenpak/prove/providers.yaml``::

    providers:
      grok:
        format: openai            # reuse OpenAI-compatible format
        base_url: https://api.x.ai/v1
        api_key_env: XAI_API_KEY
        models:
          grok-3:       { input: 3.0, output: 15.0, cached: 0.30 }
          grok-3-mini:  { input: 0.30, output: 0.50, cached: 0.03 }
      google:
        format: google
        base_url: https://generativelanguage.googleapis.com/v1beta
        api_key_env: GOOGLE_API_KEY
        models:
          gemini-4-carbon:  { input: 4.0, output: 20.0, cached: 0.20 }
          gemini-3.8-flash: { input: 1.50, output: 7.50, cached: 0.15 }
"""

from __future__ import annotations

__all__ = (
    "ArmConfig",
    "ArmResult",
    "TurnResult",
    "estimate_cost",
    "list_providers",
    "run_arm",
)

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, TextIO, TypedDict, cast
from urllib.parse import quote, urlsplit

import httpx
import yaml

from tokenpak import _paths
from tokenpak._proxy_url import proxy_base_url
from tokenpak.core._usage_facts import count as _count
from tokenpak.core._usage_facts import measurement as _measurement
from tokenpak.models import ModelInfo
from tokenpak.models import get_registry as _get_registry
from tokenpak.models._cache_pricing import RequestRates, model_rates
from tokenpak.prove._comparison import problem, turn_summary
from tokenpak.prove.scenario import read_text

# ── Data classes ────────────────────────────────────────────────────────


class _ProviderConfig(TypedDict, total=False):
    format: str
    base_url: str
    api_key_env: str
    cli_command: str
    models: dict[str, dict[str, float]]


class _ScenarioTurn(Protocol):
    number: int
    label: str
    prompt: str


@dataclass
class TurnResult:
    """Metrics from one turn of the conversation."""

    turn_number: int = 0
    label: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    latency_s: float = 0.0
    cost_usd: float = 0.0
    response_text: str = ""
    error: str = ""
    cache_creation_1h_tokens: int = 0  # A part of cache_creation_tokens.
    usage_known: bool = True  # False: the provider did not send the token counts.
    cost_known: bool = True  # False: cost_usd is no measurement.
    stop_reason: str = ""  # In the words of the provider.


@dataclass
class ArmConfig:
    """Configuration for one arm of a prove run."""

    name: str
    platform: str  # api | proxy | cli
    provider: str  # anthropic | openai | google | grok | …
    model: str  # claude-sonnet-4-6 | gpt-4o | …
    via_tokenpak: bool = False  # shorthand: True sets platform=proxy

    # Overrides (optional — resolved from registry if blank)
    base_url: str = ""
    api_key_env: str = ""
    format: str = ""  # anthropic | openai | google (auto-detected)
    cli_command: str = ""  # for platform=cli, e.g. "claude -p" or "codex exec"

    # The conversation of a command, for its next turn.
    _session_id: str = field(default="", init=False, repr=False, compare=False)
    _counted: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)

    def resolve(self) -> "ArmConfig":
        """Fill in blanks from the provider registry."""
        if self.via_tokenpak and self.platform == "api":
            self.platform = "proxy"

        reg = _get_provider(self.provider)

        if not self.format:
            self.format = reg.get("format", self.provider)
        if not self.base_url:
            if self.platform == "proxy":
                self.base_url = proxy_base_url()
            else:
                self.base_url = reg.get("base_url", "")
        if not self.api_key_env:
            self.api_key_env = reg.get("api_key_env", "")
        if not self.cli_command and self.platform == "cli":
            self.cli_command = reg.get("cli_command", "")

        return self


@dataclass
class ArmResult:
    """Aggregate results from one arm."""

    arm_name: str
    platform: str = ""
    provider: str = ""
    model: str = ""
    via_tokenpak: bool = False
    turns: list[TurnResult] = field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_cost_usd: float = 0.0
    total_latency_s: float = 0.0
    error: str = ""
    format: str = ""
    expected_turns: int = 0  # 0: unknown

    def finalize(self) -> None:
        self.total_input_tokens = sum(t.input_tokens for t in self.turns)
        self.total_output_tokens = sum(t.output_tokens for t in self.turns)
        self.total_cache_read_tokens = sum(t.cache_read_tokens for t in self.turns)
        self.total_cost_usd = sum(t.cost_usd for t in self.turns)
        self.total_latency_s = sum(t.latency_s for t in self.turns)


# ═══════════════════════════════════════════════════════════════════════
# Provider registry
# ═══════════════════════════════════════════════════════════════════════

_BUILTIN_PROVIDERS: dict[str, _ProviderConfig] = {
    "anthropic": {
        "format": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key_env": "ANTHROPIC_API_KEY",
        "cli_command": "claude -p",
        "models": {
            "claude-opus-4-6": {"input": 15.0, "output": 75.0, "cached": 1.50},
            "claude-opus-4-5": {"input": 15.0, "output": 75.0, "cached": 1.50},
            "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "cached": 0.30},
            "claude-sonnet-4-5": {"input": 3.0, "output": 15.0, "cached": 0.30},
            "claude-haiku-4-5": {"input": 0.80, "output": 4.0, "cached": 0.08},
        },
    },
    "openai": {
        "format": "openai",
        "base_url": "https://api.openai.com",
        "api_key_env": "OPENAI_API_KEY",
        "cli_command": "codex exec",
        "models": {
            "gpt-4o": {"input": 2.50, "output": 10.0, "cached": 1.25},
            "gpt-4o-mini": {"input": 0.15, "output": 0.60, "cached": 0.075},
            "o3": {"input": 10.0, "output": 40.0, "cached": 5.0},
            "o3-mini": {"input": 1.10, "output": 4.40, "cached": 0.55},
            "o4-mini": {"input": 1.10, "output": 4.40, "cached": 0.55},
            "o1": {"input": 15.0, "output": 60.0, "cached": 7.50},
            "gpt-4.1": {"input": 2.0, "output": 8.0, "cached": 0.50},
            "gpt-4.1-mini": {"input": 0.40, "output": 1.60, "cached": 0.10},
            "gpt-4.1-nano": {"input": 0.10, "output": 0.40, "cached": 0.025},
        },
    },
    "google": {
        "format": "google",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key_env": "GOOGLE_API_KEY",
        "models": {
            "gemini-4-carbon": {"input": 4.0, "output": 20.0, "cached": 0.20},
            "gemini-4-neon": {"input": 3.0, "output": 15.0, "cached": 0.15},
            "gemini-3.8-flash": {"input": 1.50, "output": 7.50, "cached": 0.15},
            "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50, "cached": 0.03},
            "gemini-2.5-pro": {"input": 1.50, "output": 7.50, "cached": 0.15},
            "gemini-2.5-flash": {"input": 0.30, "output": 2.50, "cached": 0.03},
            "gemini-2.0-flash": {"input": 0.075, "output": 0.30, "cached": 0.01875},
        },
    },
    "xai": {
        "format": "openai",
        "base_url": "https://api.x.ai/v1",
        "api_key_env": "XAI_API_KEY",
        "models": {
            "grok-3": {"input": 3.0, "output": 15.0, "cached": 0.30},
            "grok-3-mini": {"input": 0.30, "output": 0.50, "cached": 0.03},
        },
    },
}

_USER_CONFIG_PATH = _paths.write_home() / "prove" / "providers.yaml"
_user_providers: dict[str, _ProviderConfig] | None = None


def _load_user_providers() -> dict[str, _ProviderConfig]:
    global _user_providers
    if _user_providers is not None:
        return _user_providers
    _user_providers = {}
    if _USER_CONFIG_PATH.exists():
        try:
            data = cast(dict[str, object], yaml.safe_load(read_text(_USER_CONFIG_PATH)) or {})
            _user_providers = cast(dict[str, _ProviderConfig], data.get("providers", {}))
        except Exception:
            pass
    return _user_providers


def _get_provider(name: str) -> _ProviderConfig:
    """Look up provider config by name (user overrides built-in)."""
    user = _load_user_providers()
    if name in user:
        merged = cast(
            _ProviderConfig,
            {**_BUILTIN_PROVIDERS.get(name, {}), **user[name]},
        )
        if "models" in user[name] and name in _BUILTIN_PROVIDERS:
            merged["models"] = {
                **_BUILTIN_PROVIDERS[name].get("models", {}),
                **user[name]["models"],
            }
        return merged
    if name in _BUILTIN_PROVIDERS:
        return _BUILTIN_PROVIDERS[name]
    return {}


_Rates = dict[str, float]


def _listed_rates(provider: str, name: str) -> _Rates | None:
    """The prices of a row in the list or in the user's file, or None if it has none."""
    row: object = _get_provider(provider).get("models", {}).get(name)
    if not isinstance(row, dict):
        return None
    prices = {key: _measurement(row.get(key)) for key in ("input", "output", "cached")}
    if prices["input"] is None or prices["output"] is None:
        return None
    if prices["cached"] is None:
        prices["cached"] = prices["input"]
    return cast(_Rates, prices)


def _price_source(provider: str, model: str) -> tuple[ModelInfo | None, _Rates | None]:
    """The row of the catalog and the row of the list for a model. Two Nones: no price.

    The row of the catalog counts, except when the user's file or a longer name in
    the built-in list is closer to the model. Then only the list row is in the answer.
    """
    models = _get_provider(provider).get("models") or {}
    key = max((key for key in models if model.startswith(str(key))), key=len, default="")
    listed = _listed_rates(provider, key) if key else None
    if key in (_load_user_providers().get(provider, {}).get("models") or {}):
        return None, listed

    info = _get_registry().resolve(model)
    if key and (info.source != "seed" or len(info.model_id) <= len(key)):
        info = _get_registry().resolve(key)
        if key not in (info.model_id, *info.aliases):
            return None, listed
    if info.source != "seed" or (not key and info.provider != provider):
        return None, listed
    return info, listed


def _get_model_rates(provider: str, model: str, input_tokens: int | None = None) -> _Rates:
    """Get pricing rates for a model and a prompt size, with a guess for an unknown one."""
    info, listed = _price_source(provider, model)
    if info is None:
        return listed or {"input": 3.0, "output": 15.0, "cached": 0.30}
    info = info.for_prompt(input_tokens)
    cache_read = info.cache_read_per_mtok
    if cache_read is None:
        cache_read = listed["cached"] if listed else info.input_per_mtok
    return {"input": info.input_per_mtok, "output": info.output_per_mtok, "cached": cache_read}


def _request_rates(provider: str, model: str, prompt_tokens: int | None) -> RequestRates:
    """The same rates, with the prices of cache writes."""
    rates = _get_model_rates(provider, model, prompt_tokens)
    info, _ = _price_source(provider, model)
    if info is not None:
        return model_rates(info, prompt_tokens or 0)._replace(read=rates["cached"])
    short, long = 1.0, 1.0
    if _get_provider(provider).get("format", provider) == "anthropic":
        short, long = 1.25, 2.0  # Anthropic asks this for five minutes and for one hour.
    price = rates["input"]
    return RequestRates(
        price, rates["output"], rates["cached"], price * short, price * short, price * long
    )


def list_providers() -> list[dict[str, object]]:
    """List all available providers with their models."""
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for source, providers in [("user", _load_user_providers()), ("built-in", _BUILTIN_PROVIDERS)]:
        for name, cfg in providers.items():
            if name in seen:
                continue
            seen.add(name)
            merged = _get_provider(name)
            result.append(
                {
                    "name": name,
                    "format": merged.get("format", name),
                    "base_url": merged.get("base_url", ""),
                    "models": list(merged.get("models", {}).keys()),
                    "source": source,
                }
            )
    return result


# ═══════════════════════════════════════════════════════════════════════
# Cost estimation
# ═══════════════════════════════════════════════════════════════════════


def estimate_cost(
    provider: str,
    model: str,
    input_tok: int,
    output_tok: int,
    cache_read_tok: int = 0,
    cache_write_tok: int = 0,
) -> float:
    """The cost of one request in USD, with guessed prices for an unknown model.

    The cache writes of a provider that counts them inside the input tokens have the
    price of input tokens.
    """
    prompt, written = input_tok, 0
    if _get_provider(provider).get("format", provider) == "anthropic":
        # Anthropic reports the cached tokens outside the input tokens.
        prompt, written = input_tok + cache_read_tok + cache_write_tok, cache_write_tok
    rates = _request_rates(provider, model, prompt)
    fresh = max(0, prompt - cache_read_tok - written)
    return rates.cost(fresh, cache_read_tok, written, output_tok) / 1_000_000


def _turn_cost(cfg: ArmConfig, turn: TurnResult) -> float | None:
    """The cost of a measured turn, or None without token counts or without a price."""
    if turn.error or not turn.usage_known or _price_source(cfg.provider, cfg.model) == (None, None):
        return None
    cached = turn.cache_read_tokens + turn.cache_creation_tokens
    prompt = turn.input_tokens
    if cfg.format == "anthropic":
        prompt += cached
    # A turn of a command can be many requests, and the size of each one is unknown.
    size = None if cfg.platform == "cli" else prompt
    return (
        _request_rates(cfg.provider, cfg.model, size).cost(
            max(0, prompt - cached),
            turn.cache_read_tokens,
            turn.cache_creation_tokens,
            turn.output_tokens,
            written_1h=turn.cache_creation_1h_tokens,
        )
        / 1_000_000
    )


# ═══════════════════════════════════════════════════════════════════════
# Provider formats — request building + response parsing
# ═══════════════════════════════════════════════════════════════════════

_MAX_RETRIES = 3
_RETRY_BACKOFF = [10, 30, 60]  # seconds between retries for 429/529
_TIMEOUT_S = 180.0

_Event = Mapping[str, object]


def _part(value: object, *names: str) -> _Event:
    """The object at this path, or an empty one."""
    for name in names:
        value = value.get(name) if isinstance(value, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _items(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class _Answer:
    """What one attempt received until now."""

    def __init__(self, log_file: TextIO | None) -> None:
        self.parts: list[str] = []
        self.counts: dict[str, int] = {}
        self.stop_reason = ""
        self.ended = False  # The provider said that the answer is complete.
        self.error = ""
        self._log_file = log_file

    def say(self, text: object) -> None:
        if isinstance(text, str) and text:
            self.parts.append(text)
            if self._log_file:
                self._log_file.write(text)
                self._log_file.flush()

    def count(self, usage: _Event, **names: str) -> None:
        """Take the counts that *usage* has. The last one of each kind is right."""
        for kind, name in names.items():
            value = _count(usage.get(name))
            if value is not None:
                self.counts[kind] = value

    def stop(self, reason: object) -> None:
        if _text(reason):
            self.stop_reason, self.ended = _text(reason), True

    def turn(self, seconds: float) -> TurnResult:
        if not (self.error or self.ended):
            self.error = "The answer ended before it was complete"
        counts = self.counts
        return TurnResult(
            input_tokens=counts.get("input", 0),
            output_tokens=counts.get("output", 0),
            cache_read_tokens=counts.get("read", 0),
            cache_creation_tokens=counts.get("written", 0),
            cache_creation_1h_tokens=counts.get("written_1h", 0),
            latency_s=seconds,
            response_text="".join(self.parts),
            error=self.error,
            usage_known="input" in counts and "output" in counts,
            stop_reason=self.stop_reason,
        )


def _error_text(event: _Event) -> str:
    """The text of an error that comes in place of an event."""
    error = event.get("error")
    if not error:
        return ""
    return _text(_part(error).get("message")) or _text(error) or json.dumps(error)


def _stream_turn(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    body: dict[str, object],
    read_event: Callable[[_Answer, _Event], None],
    log_file: TextIO | None,
) -> TurnResult:
    """Send one turn and read the events of its answer.

    It tries again only when the provider did no work: a full rate limit, or no
    connection. The time is the one of the last attempt, without the waits.
    """
    attempt = 0
    while True:
        answer, t0, wait = _Answer(log_file), time.perf_counter(), 0.0
        try:
            with client.stream("POST", url, headers=headers, json=body, timeout=_TIMEOUT_S) as resp:
                if resp.status_code != 200:
                    text = resp.read().decode(errors="replace")
                    answer.error = f"HTTP {resp.status_code}: {text[:200]}"
                    if resp.status_code in (429, 529):
                        wait = _RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF) - 1)]
                else:
                    _read_stream(answer, resp, read_event)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            answer.error = f"No connection: {exc}"
            wait = 1.0
        except httpx.TimeoutException:
            answer.error = "Request timed out"
        except Exception as exc:
            answer.error = str(exc) or type(exc).__name__
        if not wait or attempt >= _MAX_RETRIES:
            return answer.turn(time.perf_counter() - t0)
        attempt += 1
        print(f"      {answer.error[:80]}: next attempt in {wait:g}s...", file=sys.stderr)
        time.sleep(wait)


def _read_stream(
    answer: _Answer, resp: httpx.Response, read_event: Callable[[_Answer, _Event], None]
) -> None:
    for line in _lines(resp):
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            answer.ended = True
            return
        try:
            event = json.loads(data.decode(errors="replace"))
        except ValueError:
            continue
        answer.error = _error_text(_part(event))
        if not answer.error:
            read_event(answer, _part(event))
        if answer.error:
            return


def _lines(resp: httpx.Response) -> Iterator[bytes]:
    """The lines of a stream. ``iter_lines`` would also cut a JSON string at U+2028."""
    rest: list[bytes] = []
    for data in resp.iter_bytes():
        first, *others = re.split(rb"[\r\n]", data)
        rest.append(first)
        if others:
            yield b"".join(rest)
            yield from others[:-1]
            rest = [others[-1]]
    yield b"".join(rest)


def _v1_url(base_url: str, path: str) -> str:
    """Base URLs come with and without their version."""
    return f"{base_url.rstrip('/').removesuffix('/v1')}/v1/{path}"


def _count_anthropic(answer: _Answer, usage: _Event) -> None:
    answer.count(
        usage,
        input="input_tokens",
        read="cache_read_input_tokens",
        written="cache_creation_input_tokens",
    )
    answer.count(_part(usage, "cache_creation"), written_1h="ephemeral_1h_input_tokens")


def _anthropic_event(answer: _Answer, event: _Event) -> None:
    kind = event.get("type")
    if kind == "message_start":
        _count_anthropic(answer, _part(event, "message", "usage"))
    elif kind == "content_block_delta":
        answer.say(_part(event, "delta").get("text"))
    elif kind == "message_delta":
        usage = _part(event, "usage")
        _count_anthropic(answer, usage)
        answer.count(usage, output="output_tokens")
        answer.stop(_part(event, "delta").get("stop_reason"))


def _run_turn_anthropic(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
) -> TurnResult:
    body: dict[str, object] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
        "stream": True,
    }
    headers = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    url = _v1_url(base_url, "messages")
    return _stream_turn(client, url, headers, body, _anthropic_event, log_file)


def _openai_event(answer: _Answer, event: _Event) -> None:
    for choice in _items(event.get("choices"))[:1]:
        answer.say(_part(choice, "delta").get("content"))
        answer.stop(_part(choice).get("finish_reason"))
    usage = _part(event, "usage")
    answer.count(usage, input="prompt_tokens", output="completion_tokens")
    answer.count(
        _part(usage, "prompt_tokens_details"), read="cached_tokens", written="cache_write_tokens"
    )


def _run_turn_openai(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
) -> TurnResult:
    body: dict[str, object] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}] + messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"content-type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = _v1_url(base_url, "chat/completions")
    return _stream_turn(client, url, headers, body, _openai_event, log_file)


def _google_event(answer: _Answer, event: _Event) -> None:
    for candidate in _items(event.get("candidates"))[:1]:
        for part in _items(_part(candidate, "content").get("parts")):
            if not _part(part).get("thought"):
                answer.say(_part(part).get("text"))
        answer.stop(_part(candidate).get("finishReason"))
    blocked = _text(_part(event, "promptFeedback").get("blockReason"))
    if blocked:
        answer.error = f"The provider blocked the prompt: {blocked}"
    usage = _part(event, "usageMetadata")
    answer.count(usage, input="promptTokenCount", read="cachedContentTokenCount")
    # The tokens of the model's thoughts are not in the count of the answer.
    output = [_count(usage.get(name)) for name in ("candidatesTokenCount", "thoughtsTokenCount")]
    if output != [None, None]:
        answer.counts["output"] = sum(tokens or 0 for tokens in output)


def _run_turn_google(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
) -> TurnResult:
    """Google Gemini generateContent (streaming)."""
    body: dict[str, object] = {
        "contents": [
            {
                "role": "user" if message["role"] == "user" else "model",
                "parts": [{"text": message["content"]}],
            }
            for message in messages
        ],
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    headers = {"content-type": "application/json"}
    if api_key:
        headers["x-goog-api-key"] = api_key
    base_url = base_url.rstrip("/")
    if not urlsplit(base_url).path:  # The address of the proxy has no version.
        base_url += "/v1beta"
    url = f"{base_url}/models/{quote(model, safe='')}:streamGenerateContent?alt=sse"
    return _stream_turn(client, url, headers, body, _google_event, log_file)


_TurnExecutor = Callable[
    [ArmConfig, str, list[dict[str, str]], int, TextIO | None, httpx.Client],
    TurnResult,
]
_FormatExecutor = Callable[
    [httpx.Client, str, str, str, str, list[dict[str, str]], int, TextIO | None],
    TurnResult,
]


_FORMAT_DISPATCH: dict[str, _FormatExecutor] = {
    "anthropic": _run_turn_anthropic,
    "openai": _run_turn_openai,
    "google": _run_turn_google,
}


# ═══════════════════════════════════════════════════════════════════════
# Platform executors
# ═══════════════════════════════════════════════════════════════════════


def _resolve_api_key(provider: str, api_key_env: str) -> str:
    """Resolve API key from env vars, then CLI OAuth tokens as fallback."""
    # 1. Env var
    key = os.environ.get(api_key_env, "").strip()
    if key:
        return key

    # 2. Claude CLI OAuth token (~/.claude/.credentials.json)
    if provider == "anthropic":
        try:
            creds_path = Path.home() / ".claude" / ".credentials.json"
            if creds_path.exists():
                data = json.loads(creds_path.read_text("utf-8"))
                token = data.get("claudeAiOauth", {}).get("accessToken", "")
                if token:
                    return cast(str, token)
        except Exception:
            pass

    # 3. Codex OAuth token (~/.codex/auth.json)
    if provider == "openai":
        try:
            auth_path = Path.home() / ".codex" / "auth.json"
            if auth_path.exists():
                data = json.loads(auth_path.read_text("utf-8"))
                token = data.get("tokens", {}).get("access_token", "")
                if token:
                    return cast(str, token)
        except Exception:
            pass

    return ""


def _execute_turn_api(
    cfg: ArmConfig,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
    client: httpx.Client,
) -> TurnResult:
    """Execute via direct HTTP API call (bypasses proxy)."""
    api_key = _resolve_api_key(cfg.provider, cfg.api_key_env)
    if not api_key:
        return TurnResult(error=f"No API key found for {cfg.provider}")
    return _FORMAT_DISPATCH[cfg.format](
        client, cfg.base_url, api_key, cfg.model, system, messages, max_tokens, log_file
    )


def _execute_turn_proxy(
    cfg: ArmConfig,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
    client: httpx.Client,
) -> TurnResult:
    """Execute via tokenpak proxy — same format, different base URL.

    Without an API key in the environment, the request has none, so that the
    proxy can use the credentials that it is configured with.
    """
    api_key = os.environ.get(cfg.api_key_env, "")
    return _FORMAT_DISPATCH[cfg.format](
        client, cfg.base_url, api_key, cfg.model, system, messages, max_tokens, log_file
    )


def _execute_turn_cli(
    cfg: ArmConfig,
    system: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    log_file: TextIO | None,
    client: httpx.Client,
) -> TurnResult:
    """Execute via ``claude -p`` or ``codex exec``, also behind ``tokenpak``.

    The program keeps the conversation, so each turn sends only the latest prompt. It
    goes through stdin, because a command line has limits that a prompt does not have.
    The counts come from the JSON output of the program, never from the length of a text.
    """
    words = _command_words(cfg.cli_command)
    if _program(words) == "claude":
        command, read_output = _claude_command(cfg, words, len(messages) > 1), _read_claude
    else:
        command, read_output = _codex_command(cfg, words), _read_codex

    answer, t0 = _Answer(log_file), time.perf_counter()
    try:
        proc = subprocess.run(
            [shutil.which(command[0]) or command[0], *command[1:]],
            # Bytes, because Windows changes the line ends of a text.
            input=messages[-1]["content"].encode(errors="replace") if messages else b"",
            capture_output=True,
            timeout=300,
        )
        read_output(cfg, answer, proc.stdout.decode(errors="replace"))
        if proc.returncode and not answer.error:
            said = proc.stderr.decode(errors="replace").strip().replace("\r\n", "\n")
            answer.error = said[-300:] or f"Exit code {proc.returncode}"
    except subprocess.TimeoutExpired:
        answer.error = "CLI command timed out (300s)"
    except FileNotFoundError:
        answer.error = f"Command not found: {command[0]}"
    except Exception as exc:
        answer.error = str(exc) or type(exc).__name__
    return answer.turn(time.perf_counter() - t0)


def _command_words(command: str) -> list[str]:
    """The words of a command. The path of its program can have spaces."""
    words = command.split()
    for end in range(1, len(words) + 1):
        program = " ".join(words[:end])
        if shutil.which(program):
            return [program, *words[end:]]
    return words


def _program(words: list[str]) -> str:
    """Which program a command starts, or nothing for another one."""
    names = [Path(word).stem.lower() for word in words]
    return next((name for name in ("claude", "codex") if any(name in n for n in names)), "")


def _json_lines(output: str) -> list[_Event]:
    """The JSON objects of an output that can have other lines too.

    With its setting ``verbose``, Claude Code puts all objects into one list.
    """
    events: list[_Event] = []
    for line in output.split("\n"):  # splitlines() would also cut a text at U+2028.
        if line.startswith(("{", "[")):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            events += map(_part, value if isinstance(value, list) else [value])
    return events


def _claude_command(cfg: ArmConfig, words: list[str], resumed: bool) -> list[str]:
    command = [*words]
    if not {"-p", "--print"} & set(words):
        command.append("-p")
    if cfg.model:
        command += ["--model", cfg.model]
    return [
        *command,
        "--output-format",
        "json",
        "--resume" if resumed else "--session-id",
        cfg._session_id,
    ]


def _read_claude(cfg: ArmConfig, answer: _Answer, output: str) -> None:
    result = next((e for e in reversed(_json_lines(output)) if e.get("type") == "result"), {})
    if not result:
        return
    text = _text(result.get("result"))
    subtype = _text(result.get("subtype"))
    if result.get("is_error") or subtype not in ("", "success"):
        answer.error = text[:300] or subtype or "Claude Code reported an error"
        return
    cfg._session_id = _text(result.get("session_id")) or cfg._session_id
    answer.say(text)
    answer.ended = True
    answer.stop(result.get("stop_reason"))
    usage = _part(result, "usage")
    _count_anthropic(answer, usage)
    answer.count(usage, output="output_tokens")


def _codex_command(cfg: ArmConfig, words: list[str]) -> list[str]:
    command = [*words, "resume"] if cfg._session_id else [*words]
    command.append("--json")
    if cfg.model:
        command += ["--model", cfg.model]
    if cfg._session_id:
        command.append(cfg._session_id)
    return [*command, "-"]


def _read_codex(cfg: ArmConfig, answer: _Answer, output: str) -> None:
    for event in _json_lines(output):
        kind = event.get("type")
        if kind == "thread.started":
            cfg._session_id = _text(event.get("thread_id"))
        elif kind == "item.completed" and _part(event, "item").get("type") == "agent_message":
            answer.say(_part(event, "item").get("text"))
        elif kind in ("turn.failed", "error"):
            answer.error = _error_text(event) or _text(event.get("message")) or "Codex failed"
        elif kind == "turn.completed":
            answer.error, answer.ended = "", True  # Codex tried again after an error.
            answer.count(
                _part(event, "usage"),
                input="input_tokens",
                output="output_tokens",
                read="cached_input_tokens",
                written="cache_write_input_tokens",
            )
    # Codex counts the whole thread, so this turn is what came after the last one.
    total, answer.counts = answer.counts, {}
    for name, tokens in total.items():
        answer.counts[name] = max(0, tokens - cfg._counted.get(name, 0))
    cfg._counted = total


#: The providers that the proxy finds by the path of a request.
_PROXY_PROVIDERS = ("anthropic", "google", "openai")

_PLATFORM_DISPATCH: dict[str, _TurnExecutor] = {
    "api": _execute_turn_api,
    "proxy": _execute_turn_proxy,
    "cli": _execute_turn_cli,
}


# ═══════════════════════════════════════════════════════════════════════
# Checks before the first request
# ═══════════════════════════════════════════════════════════════════════


class CannotRun(ValueError):
    """Too few arms can run. No request was sent."""


def arm_problem(cfg: ArmConfig) -> str:
    """Why this arm cannot run, as far as that is known without a request."""
    cfg = replace(cfg).resolve()
    if cfg.platform not in _PLATFORM_DISPATCH:
        return f"Unknown platform: {cfg.platform}"
    if cfg.platform == "cli":
        words = _command_words(cfg.cli_command)
        if not words:
            return f"No cli_command configured for provider {cfg.provider}"
        if not _program(words):
            return f"prove can run claude and codex, not {cfg.cli_command!r}"
        return "" if shutil.which(words[0]) else f"Command not found: {words[0]}"
    if cfg.format not in _FORMAT_DISPATCH:
        return f"Unknown format: {cfg.format}"
    if cfg.provider not in _PROXY_PROVIDERS and _place(cfg.base_url) == _place(proxy_base_url()):
        # The request, and its key, would go to the provider of the same format.
        return (
            f"The TokenPak proxy has no route for provider {cfg.provider}. "
            "Use platform: api without the proxy's base_url for this arm."
        )
    return ""


def _missing_key(cfg: ArmConfig) -> str:
    cfg = replace(cfg).resolve()
    if cfg.platform != "api" or _resolve_api_key(cfg.provider, cfg.api_key_env):
        return ""
    return f"No API key found for {cfg.provider}"


def _place(url: str) -> tuple[str, int | None]:
    """The computer and the port of an address. All names of this computer are the same."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:  # No address. The request will say so.
        return url, None
    if host in ("::1", "0.0.0.0", "::") or host.startswith("127.") or host.endswith(".localhost"):
        host = "localhost"
    return host, port or {"http": 80, "https": 443}.get(parts.scheme)


def check_arms(arms: Sequence[ArmConfig]) -> None:
    """Stop before the first paid request, if there will be nothing to compare.

    Raises:
        CannotRun: fewer than two arms can run, or the only one cannot.
    """
    found = [(cfg.name, arm_problem(cfg) or _missing_key(cfg)) for cfg in arms]
    broken = [f"\n    {name}: {reason}" for name, reason in found if reason]
    if broken and len(arms) - len(broken) < min(2, len(arms)):
        raise CannotRun("No request was sent. These arms cannot run:" + "".join(broken))


# ═══════════════════════════════════════════════════════════════════════
# Public API — execute a full arm
# ═══════════════════════════════════════════════════════════════════════


def run_arm(
    cfg: ArmConfig,
    turns: Sequence[_ScenarioTurn],
    system: str,
    max_tokens: int,
    log_path: Path | None = None,
    on_turn_complete: Callable[[int, TurnResult], None] | None = None,
) -> ArmResult:
    """Run all turns through one arm using the adapter system.

    Args:
        cfg: Resolved ArmConfig (platform + provider + model).
        turns: List of Turn objects from the scenario.
        system: System prompt.
        max_tokens: Max output tokens per turn.
        log_path: Live log file for display.
        on_turn_complete: Callback(turn_number, TurnResult).

    Returns:
        ArmResult with per-turn and aggregate metrics.
    """
    cfg = cfg.resolve()
    cfg._session_id, cfg._counted = "", {}
    if cfg.platform == "cli" and _program(_command_words(cfg.cli_command)) == "claude":
        cfg._session_id = str(uuid.uuid4())  # Codex gives its own.

    result = ArmResult(
        arm_name=cfg.name,
        platform=cfg.platform,
        provider=cfg.provider,
        model=cfg.model,
        via_tokenpak=cfg.via_tokenpak,
        format=cfg.format,
        expected_turns=len(turns),
    )

    result.error = arm_problem(cfg)
    if result.error:
        return result
    executor = _PLATFORM_DISPATCH[cfg.platform]

    log_file = None
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "w", encoding="utf-8")

    try:
        if log_file:
            tp_label = " + TokenPak" if cfg.via_tokenpak else ""
            log_file.write(f"\n{'=' * 60}\n")
            log_file.write(
                f"  {cfg.name}  |  {cfg.platform}/{cfg.provider}/{cfg.model}{tp_label}\n"
            )
            log_file.write(f"{'=' * 60}\n\n")
            log_file.flush()

        messages: list[dict[str, str]] = []
        client = httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))

        for turn in turns:
            messages.append({"role": "user", "content": turn.prompt})

            if log_file:
                log_file.write(f"\n{'─' * 60}\n")
                log_file.write(f"  Turn {turn.number}: {turn.label}\n")
                log_file.write(f"{'─' * 60}\n\n[User]\n{turn.prompt}\n\n[Assistant]\n")
                log_file.flush()

            turn_result = executor(cfg, system, messages, max_tokens, log_file, client)
            turn_result.turn_number = turn.number
            turn_result.label = turn.label
            if not turn_result.cost_usd:
                cost = _turn_cost(cfg, turn_result)
                turn_result.cost_usd, turn_result.cost_known = cost or 0.0, cost is not None

            if turn_result.response_text:
                messages.append({"role": "assistant", "content": turn_result.response_text})

            if log_file:
                log_file.write("\n\n")
                if turn_result.error:
                    log_file.write(f"  ERROR: {turn_result.error}\n")
                else:
                    log_file.write(f"  {turn_summary(cfg.format, turn_result)}\n")
                log_file.flush()

            result.turns.append(turn_result)
            if on_turn_complete:
                on_turn_complete(turn.number, turn_result)
            if turn_result.error:
                result.error = f"Turn {turn.number}: {turn_result.error}"
                break

        client.close()

    finally:
        if log_file:
            reason = problem(result)
            outcome = f"NOT COMPLETE: {reason}" if reason else "COMPLETE"
            log_file.write(f"\n{'=' * 60}\n  {outcome}\n{'=' * 60}\n")
            log_file.flush()
            log_file.close()

    result.finalize()
    return result
