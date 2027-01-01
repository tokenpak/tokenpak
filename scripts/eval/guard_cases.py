# SPDX-License-Identifier: Apache-2.0
"""Bounded synthetic inputs and count-only observation fixtures for TokenPakGuard projection eval."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from tokenpak.proxy.tokenpak_guard import _context_window, estimator, policy, shadow_projection

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
CATALOG = ROOT / "tokenpak" / "models" / "data" / "seed_catalog.json"
WINDOWS = json.loads(CATALOG.read_bytes())["context_windows"]
DEFAULTS = policy.TokenPakGuardConfig()


def encode(body):
    return shadow_projection.canonical_encode(body)


@dataclass(frozen=True)
class Route:
    name: str
    provider: str
    model: str
    field: str
    # Measure the fixed limits of a model without a window. The cases of these
    # routes were built when the catalog had no window for their models.
    fixed_limits: bool = False
    client: str = ""
    profile: str = ""
    session: str = ""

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
        return None if self.fixed_limits else declared

    @property
    def spec(self) -> shadow_projection.ShadowRouteSpec:
        return shadow_projection.ShadowRouteSpec(
            name=self.name,
            provider=self.provider,
            model=self.model,
            field=self.field,
            window=self.window,
            client=self.client,
            profile=self.profile,
            session=self.session,
        )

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


# Each case is one session of one client. A case that goes on in it says so with
# ``previous_route``; without it, nobody knows whose request came before.
ONE = dict(client="sample-client", profile="sample-profile", session="sample-session")
MESSAGES = Route(
    "anthropic_messages", "anthropic", "claude-3-5-sonnet-20241022", "messages", **ONE
)
CHAT = Route("openai_chat", "openai", "gpt-4o-mini", "messages", **ONE)
GENERATE = Route("google_generate", "google", "gemini-2.0-flash", "contents", **ONE)
CODEX = Route("codex_responses", "openai-codex", "gpt-5.3-codex", "input", **ONE)
RESPONSES = Route("astra_responses", "openai", "gpt-6.3-astra", "input", fixed_limits=True, **ONE)
DOCUMENTS = Route("sonnet_documents", "anthropic", "claude-sonnet-4-5", "messages", **ONE)
ROUTES = (MESSAGES, CHAT, GENERATE, CODEX, RESPONSES, DOCUMENTS)


@dataclass(frozen=True)
class CodexObservation:
    """Count-only held-request observation from live 1.37.0 Codex sessions (21-23 Dec 2026).

    Unavailable usage and held-request ground-truth fields are preserved verbatim
    as ``"unknown"`` and never fabricated (DR-6).
    """

    observation: int
    projected_input: int
    previous_request_input: int
    opaque_chars: int
    proxy_had_prior_anchor: bool | str = "unknown"
    prior_cache_read: str = "unknown"
    prior_output_tokens: str = "unknown"
    actual_held_input: str = "unknown"
    opaque_prefix_unchanged: str = "unknown"
    true_threshold_crossing: str = "unknown"


# Exact counts from docs/spend-guard-rollout.md (SGR-10) and observations.csv.
CODEX_OBSERVATIONS: tuple[CodexObservation, ...] = (
    CodexObservation(1, 497_358, 233_006, 1_042_088, proxy_had_prior_anchor=True),
    CodexObservation(2, 497_642, 225_408, 1_113_064),
    CodexObservation(3, 496_136, 237_550, 966_352),
    CodexObservation(4, 500_846, 221_363, 1_116_200),
    CodexObservation(5, 499_229, 220_337, 1_110_512),
    CodexObservation(6, 496_207, 219_490, 1_103_116),
)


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
    prefix_continuity: str = "unknown"
    observation_meta: dict | None = None


def padding(length):
    if type(length) is not int or not 0 < length <= 8_000_000:
        raise ValueError("Fixture exceeds the replay size limit")
    return "X" * length


def continuation(route, length=4096, *, suffix_text="next" * 32):
    before = {"model": route.model, route.field: [route.turn(padding(length))]}
    after = {**before, route.field: before[route.field] + [route.turn(suffix_text)]}
    return Case(
        route,
        "control",
        "warm",
        encode(after),
        encode(before),
        route.usage(800),
        "warm",
        previous_route=route,
        prefix_continuity="verified",
    )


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


def adversarial_boundaries(route):
    """Extreme suffix densities (1 token/byte ASCII punctuation and multi-byte CJK) at hard limits."""
    output = estimator.estimate(continuation(route).body, route.model).projected_output_tokens
    hard = route.thresholds[1]
    for delta in (-1, 0, 1):
        label = hard + delta - (0 if route.window else output)
        for density, suffix_text, true_suffix in (
            ("ultra_dense", "!" * 128, 128),
            ("cjk_dense", "中" * 40, 120),
        ):
            prior = label - true_suffix
            yield replace(
                continuation(route, 4 * (prior + 80), suffix_text=suffix_text),
                source="adversarial_boundary",
                shape=f"{density}_hard_{delta:+d}",
                usage=route.usage(prior),
                label=label,
            )


def _opaque_prefix_items(route: Route, visible_chars: int, opaque_chars: int) -> list[dict]:
    if route.field == "input":
        return [
            route.turn(padding(visible_chars)),
            {"type": "reasoning", "encrypted_content": "E" * opaque_chars},
        ]
    return [
        route.turn(padding(visible_chars)),
        {
            "role": "assistant",
            "content": [
                {"type": "redacted_thinking", "data": "R" * opaque_chars},
                {"type": "text", "text": "ok"},
            ],
        },
    ]


def _new_opaque_item(route: Route, opaque_chars: int) -> dict:
    if route.field == "input":
        return {"type": "reasoning", "encrypted_content": "N" * opaque_chars}
    return {
        "role": "assistant",
        "content": [{"type": "redacted_thinking", "data": "N" * opaque_chars}],
    }


def opaque_boundaries():
    """Synthetic continuations with verified unchanged prefix opaque items across routes."""
    specs = (
        (CODEX, 1_080_000, 233_006, (("uniform", 32), ("dense", 64), ("ultra_dense", 128))),
        (RESPONSES, 1_300_000, 220_000, (("dense", 64), ("ultra_dense", 128))),
        (MESSAGES, 200_000, 130_000, (("dense", 64), ("ultra_dense", 128))),
    )
    for route, opaque_chars, mid_prior, densities in specs:
        # 1. Mid-window false-hold case (baseline trips soft hold via opaque inflation; true input is clear).
        mid_prefix = {
            "model": route.model,
            route.field: _opaque_prefix_items(route, 4 * mid_prior, opaque_chars),
        }
        mid_after = {
            **mid_prefix,
            route.field: mid_prefix[route.field] + [route.turn("next" * 32)],
        }
        yield Case(
            route,
            "opaque_boundary",
            "mid_window_clear",
            encode(mid_after),
            encode(mid_prefix),
            route.usage(mid_prior),
            "warm",
            label=mid_prior + 32,
            previous_route=route,
            prefix_continuity="verified",
        )

        # 2. Boundary sweeps around soft and hard thresholds with unchanged prefix opaque items.
        output = estimator.estimate(encode(mid_after), route.model).projected_output_tokens
        for name, threshold in zip(("soft", "hard"), route.thresholds):
            for delta in (-1, 0, 1):
                label = threshold + delta - (0 if route.window else output)
                for density, true_suffix in densities:
                    prior = label - true_suffix
                    suffix_text = "!" * 128 if density == "ultra_dense" else "next" * 32
                    visible_chars = max(4096, 4 * prior)
                    before = {
                        "model": route.model,
                        route.field: _opaque_prefix_items(route, visible_chars, opaque_chars),
                    }
                    after = {
                        **before,
                        route.field: before[route.field] + [route.turn(suffix_text)],
                    }
                    yield Case(
                        route,
                        "opaque_boundary",
                        f"{density}_{name}_{delta:+d}",
                        encode(after),
                        encode(before),
                        route.usage(prior),
                        "warm",
                        label=label,
                        previous_route=route,
                        prefix_continuity="verified",
                    )

        # 3. Verified unchanged prefix opaque + small NEW opaque item in suffix (kept bounded).
        small_new_after = {
            **mid_prefix,
            route.field: mid_prefix[route.field]
            + [_new_opaque_item(route, 4_000), route.turn("next" * 32)],
        }
        yield Case(
            route,
            "opaque_boundary",
            "new_opaque_small_clear",
            encode(small_new_after),
            encode(mid_prefix),
            route.usage(mid_prior),
            "warm",
            label=mid_prior + 100,
            previous_route=route,
            prefix_continuity="verified",
        )

    # 4. Multi-item Responses tool-loop continuations with unchanged encrypted reasoning prefix.
    for route, prior in ((CODEX, 220_000), (RESPONSES, 220_000)):
        before = {
            "model": route.model,
            "input": _opaque_prefix_items(route, 4 * 175_000, 1_300_000),
        }
        tool_suffix = [
            route.turn("yes"),
            {"type": "custom_tool_call", "call_id": "1", "name": "read_fixture", "input": "sample"},
            {"type": "custom_tool_call_output", "call_id": "1", "output": "fixture data " * 40},
        ]
        after = {**before, "input": before["input"] + tool_suffix}
        yield Case(
            route,
            "opaque_boundary",
            "tool_loop_clear",
            encode(after),
            encode(before),
            route.usage(prior),
            "warm",
            label=prior + 160,
            previous_route=route,
            prefix_continuity="verified",
        )


def opaque_controls():
    """Safety controls proving opaque prefixes never anchor when continuity or limits fail."""
    prior = 233_006
    prefix = {"model": CODEX.model, "input": _opaque_prefix_items(CODEX, 4 * prior, 1_080_000)}
    base_after = {**prefix, "input": prefix["input"] + [CODEX.turn("next" * 32)]}
    base = Case(
        CODEX,
        "opaque_control",
        "base",
        encode(base_after),
        encode(prefix),
        CODEX.usage(prior),
        "warm",
        previous_route=CODEX,
        prefix_continuity="verified",
    )

    # Huge NEW opaque item in suffix must still trigger a conservative soft hold.
    huge_new = {
        **prefix,
        "input": prefix["input"] + [_new_opaque_item(CODEX, 1_200_000), CODEX.turn("next" * 32)],
    }
    yield replace(base, shape="new_opaque_huge_hold", body=encode(huge_new))

    # Rewritten prefix opaque payload must fall back to baseline.
    rewritten = {
        **prefix,
        "input": [
            CODEX.turn(padding(4 * prior)),
            {"type": "reasoning", "encrypted_content": "Z" * 1_080_000},
            CODEX.turn("next" * 32),
        ],
    }
    yield replace(base, shape="rewritten_opaque", body=encode(rewritten))
    yield replace(base, shape="expired_opaque", cache="expired")
    yield replace(base, shape="missing_usage_opaque", usage=None)
    yield replace(
        base,
        shape="model_change_opaque",
        previous_route=RESPONSES,
        previous=encode({**prefix, "model": RESPONSES.model}),
    )
    unreadable = {
        **prefix,
        "input": prefix["input"] + [CODEX.turn([{"type": "input_file", "file_id": "local_fix"}])],
    }
    yield replace(base, shape="unreadable_file_opaque", body=encode(unreadable))


def build_codex_observation_bodies(
    obs: CodexObservation, *, new_opaque_fraction: float = 0.0
) -> tuple[bytes, bytes]:
    """Build count-matched (previous, current) Responses bodies for a Codex observation.

    Reproduces ``obs.projected_input`` and ``obs.opaque_chars`` exactly without
    fabricating any missing text or unknown held-request token counts.
    """
    if not 0.0 <= new_opaque_fraction <= 1.0:
        raise ValueError("new_opaque_fraction must be in [0, 1]")
    new_opaque_chars = int(round(obs.opaque_chars * new_opaque_fraction))
    prefix_opaque_chars = obs.opaque_chars - new_opaque_chars

    prefix_items: list[dict] = []
    suffix_items: list[dict] = []
    if prefix_opaque_chars > 0:
        prefix_items.append({"type": "reasoning", "encrypted_content": "E" * prefix_opaque_chars})
    if new_opaque_chars > 0:
        suffix_items.append({"type": "reasoning", "encrypted_content": "N" * new_opaque_chars})
    suffix_items.append(CODEX.turn("next" * 32))

    # Compute exact visible character padding so estimator.estimate() hits obs.projected_input.
    probe = {
        "model": CODEX.model,
        "input": [CODEX.turn("X" * 400), *prefix_items, *suffix_items],
    }
    probe_tokens = estimator.estimate(encode(probe), CODEX.model).projected_input_tokens
    needed_delta_tokens = obs.projected_input - probe_tokens
    visible_chars = 400 + 4 * needed_delta_tokens
    if visible_chars <= 0:
        raise ValueError(f"Cannot match observation {obs.observation} projected_input")

    previous_body = encode(
        {"model": CODEX.model, "input": [CODEX.turn("X" * visible_chars), *prefix_items]}
    )
    current_body = encode(
        {
            "model": CODEX.model,
            "input": [CODEX.turn("X" * visible_chars), *prefix_items, *suffix_items],
        }
    )
    measured = estimator.estimate(current_body, CODEX.model).projected_input_tokens
    if measured != obs.projected_input:
        raise ValueError(
            f"Observation {obs.observation} mismatch: measured={measured} != {obs.projected_input}"
        )
    return previous_body, current_body


def codex_observations():
    """Count-only cases for the 6 live Codex holds from observations.csv (DR-6 compliant).

    No cache hit count or output token count is fabricated on observed rows:
    only row 1 carries the observed input_tokens anchor recorded by the proxy
    (with no synthesized cached_tokens or output_tokens), while rows 2-6 carry
    ``usage=None``. The client, profile and session of the earlier request were
    not recorded, so no row names its route. All unavailable fields remain
    explicitly ``"unknown"``.
    """
    for obs in CODEX_OBSERVATIONS:
        previous_body, current_body = build_codex_observation_bodies(obs, new_opaque_fraction=0.0)
        observed_usage = (
            {"input_tokens": obs.previous_request_input}
            if obs.proxy_had_prior_anchor is True
            else None
        )
        yield Case(
            CODEX,
            "codex_observation",
            f"obs_{obs.observation}",
            current_body,
            previous=previous_body,
            usage=observed_usage,
            cache="unknown",
            linked=obs.proxy_had_prior_anchor is True,
            label=None,
            prefix_continuity="unknown",
            observation_meta={
                "observation": obs.observation,
                "observed_projected_input": obs.projected_input,
                "previous_request_input": obs.previous_request_input,
                "opaque_chars": obs.opaque_chars,
                "proxy_had_prior_anchor": obs.proxy_had_prior_anchor,
                "prior_cache_read": obs.prior_cache_read,
                "prior_output_tokens": obs.prior_output_tokens,
                "actual_held_input": obs.actual_held_input,
                "opaque_prefix_unchanged": obs.opaque_prefix_unchanged,
                "true_threshold_crossing": obs.true_threshold_crossing,
            },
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
            previous_route=RESPONSES if previous else None,
            prefix_continuity="verified",
        )
        previous = body
