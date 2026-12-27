# SPDX-License-Identifier: Apache-2.0
"""Standalone provider identity and wire-format fixture suite.

Qualifies two independent ``config.yaml`` custom provider configurations using
only the shipping proxy, router, adapter registry, receipts, and ledger:
- Lifecycle: alone, together, removed, and restored in one ``TOKENPAK_HOME``
  with zero stale circuit-breaker, rate-limit, concurrency, or routing leakage.
- Addressing: relative and absolute URLs, custom base paths and fixed query
  parameters, shared bare host vs distinct ports, and scheme disambiguation.
- Precedence & fallback: built-in aliases vs custom names, case-distinct custom
  names, duplicate endpoints, unsupported formats, and no silent failover.
- Mid-request config mutation: pinned per-request selection and startup pin.
- Usage & attribution consistency: routing, vault adapter, wire format, route
  execution receipt, and ledger attribution agree on one provider per request
  while keeping endpoint identity separate from delegated wire format and
  preserving explicit transform grants.
- Negative / ambiguous routing and credential selection failing closed before
  any upstream send.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import tokenpak
from tokenpak.cli.cli_validate_config import ConfigValidator
from tokenpak.core.provider_contracts import (
    BUILTIN_PROVIDER_SPECS,
    ProviderRegistry,
    builtin_provider_urls,
)
from tokenpak.core.route_plan import (
    BYTE_EXACT_TRANSFORMS,
    NORMALIZED_ROUTE_TRANSFORMS,
    Transform,
)
from tokenpak.proxy.adapters import build_default_registry
from tokenpak.proxy.custom_providers import (
    CustomProvider,
    build_custom_adapters,
    build_provider_registry,
    load_custom_providers,
)
from tokenpak.proxy.router import PROVIDER_URLS, ProviderRouter

CHILD = Path(__file__).with_name("_provider_identity_child.py")
pytestmark = pytest.mark.timeout(120)

ENTRIES = {
    "alpha": (
        "  mod14_openai:\n"
        "    endpoint: http://127.0.0.1:{A}/v1\n"
        "    format: openai\n"
        "    api_key_env: MOD14_ALPHA_KEY\n"
    ),
    "beta": (
        "  mod14_anthropic:\n"
        "    endpoint: http://127.0.0.1:{B}/v1\n"
        "    format: anthropic\n"
        "    api_key_env: MOD14_BETA_KEY\n"
    ),
}

ALPHA_CRED = "mod14-alpha-fixture-key"
BETA_CRED = "mod14-beta-fixture-key"
OPENAI_CRED = "sk-" + "proj-" + "m" * 24
ANTHROPIC_CRED = "sk-" + "ant-api03-" + "n" * 24
GOOGLE_CRED = "AI" + "za" + "Sy" + "M" * 33
ANTHROPIC_VERSION = {"anthropic-version": "2023-06-01"}

CHAT_BODY = {
    "model": "mod14-chat-model",
    "messages": [{"role": "user", "content": "verify provider identity"}],
}
RESPONSES_BODY = {
    "model": "mod14-responses-model",
    "input": [{"role": "user", "content": "verify responses format"}],
}
MESSAGES_BODY = {
    "model": "mod14-messages-model",
    "max_tokens": 32,
    "messages": [{"role": "user", "content": "verify provider identity"}],
}
GEMINI_BODY = {
    "contents": [{"role": "user", "parts": [{"text": "verify google format"}]}],
}


def _yaml(*names: str) -> str:
    if not names:
        return "providers: {}\n"
    return "providers:\n" + "".join(ENTRIES[name] for name in names)


def _run_proxy(
    home: Path,
    config_text: str,
    requests: list[dict[str, Any]],
    *,
    include_keys: bool = True,
    **extra_env: str,
) -> list[dict[str, Any]]:
    """Run one isolated shipping proxy subprocess against loopback fakes."""
    home.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("TOKENPAK_", "ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_", "MOD14_")
        )
        and not key.lower().endswith("_proxy")
    }
    env.update(
        TOKENPAK_HOME=str(home / "tpk"),
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_VAULT_INJECTION="1",
        TOKENPAK_INJECT_MIN_PROMPT="0",
        PYTHONPATH=str(Path(tokenpak.__file__).parents[1]),
        **extra_env,
    )
    if include_keys:
        env["MOD14_ALPHA_KEY"] = ALPHA_CRED
        env["MOD14_BETA_KEY"] = BETA_CRED
    spec = home / "spec.json"
    out = home / "out.json"
    out.unlink(missing_ok=True)
    spec.write_text(
        json.dumps({"config": config_text, "requests": requests, "out": str(out)}),
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, "-B", str(CHILD), str(spec)],
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=90,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    results = json.loads(out.read_text(encoding="utf-8"))["results"]
    assert [r["blocked"] for r in results] == [[]] * len(results)
    return results


def _matrix_requests() -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    for name, port, path, body, extra in (
        ("alpha", "{A}", "/v1/chat/completions", CHAT_BODY, {}),
        ("beta", "{B}", "/v1/messages", MESSAGES_BODY, ANTHROPIC_VERSION),
    ):
        headers = {"Host": f"127.0.0.1:{port}", **extra}
        reqs.append({"label": f"rel_{name}", "path": path, "body": body, "headers": headers})
        reqs.append(
            {
                "label": f"abs_{name}",
                "path": f"http://127.0.0.1:{port}{path}",
                "body": body,
                "headers": headers,
            }
        )
        named = {"alpha": "mod14_openai", "beta": "mod14_anthropic"}[name]
        reqs.append(
            {
                "label": f"named_{name}",
                "path": f"/p/{named}{path}",
                "body": body,
                "headers": extra,
            }
        )
    reqs.extend(
        [
            {
                "label": "builtin_openai",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Authorization": "Bearer " + OPENAI_CRED},
            },
            {
                "label": "builtin_anthropic",
                "path": "/v1/messages",
                "body": MESSAGES_BODY,
                "headers": {"x-api-key": ANTHROPIC_CRED, **ANTHROPIC_VERSION},
            },
        ]
    )
    reqs.extend(
        {**req, "label": f"named_{provider}", "path": f"/p/{provider}{req['path']}"}
        for req, provider in zip(reqs[-2:], ("openai", "anthropic"))
    )
    return reqs


def _assert_custom_agreement(result: dict[str, Any], which: str) -> None:
    """Routing, credential, vault, receipt, and ledger all agree on one provider."""
    expected_upstream, expected_provider, expected_path, expected_adapter = {
        "alpha": ("alpha", "custom-mod14_openai", "/v1/chat/completions", "openai-chat"),
        "beta": ("beta", "custom-mod14_anthropic", "/v1/messages", "anthropic-messages"),
    }[which]

    assert result["status"] == 200, result["response"]
    (sent,) = result["sent"]
    assert (sent["upstream"], sent["path"]) == (expected_upstream, expected_path)
    assert result["plan_provider"] == expected_provider
    assert result["adapters"] == [expected_adapter]

    row = result["row"]
    assert row is not None
    assert row["provider_usage_provider"] == expected_provider
    assert row["provider_usage_source"] == "unavailable"
    assert row["provider_input_tokens"] is None
    assert row["provider_output_tokens"] is None
    assert row["cost_basis"] == "route_cost_unknown"
    assert row["pricing_source"] == "unknown"

    body = json.loads(sent["body"])
    headers = sent["headers"]
    if which == "alpha":
        assert headers["authorization"] == f"Bearer {ALPHA_CRED}"
        assert "x-api-key" not in headers
        assert "system" not in body
        assert body["messages"][0]["role"] == "system"
        assert "[VAULT-CTX]" in body["messages"][0]["content"]
    else:
        assert headers["x-api-key"] == BETA_CRED
        assert "authorization" not in headers
        assert headers["anthropic-version"] == ANTHROPIC_VERSION["anthropic-version"]
        assert "[VAULT-CTX]" in json.dumps(body["system"])
        assert [m["role"] for m in body["messages"]] == ["user"]


def _assert_builtin_agreement(result: dict[str, Any], provider: str) -> None:
    address, header_name, header_val, exp_in, exp_out = {
        "openai": (
            "https://api.openai.com/v1/chat/completions",
            "authorization",
            "Bearer " + OPENAI_CRED,
            120,
            30,
        ),
        "anthropic": (
            "https://api.anthropic.com/v1/messages",
            "x-api-key",
            ANTHROPIC_CRED,
            200,
            45,
        ),
    }[provider]
    assert result["status"] == 200, result["response"]
    (sent,) = result["sent"]
    assert sent["upstream"] == "builtin"
    assert sent["headers"]["x-fake-original-url"] == address
    assert sent["headers"][header_name] == header_val
    assert ALPHA_CRED not in json.dumps(sent) and BETA_CRED not in json.dumps(sent)
    assert result["plan_provider"] == provider

    row = result["row"]
    assert row is not None
    assert row["provider_usage_provider"] == provider
    assert row["provider_usage_source"] == "provider_usage_object"
    assert row["provider_input_tokens"] == exp_in
    assert row["provider_output_tokens"] == exp_out


# ── 1. Lifecycle: alone, together, removed, restored & zero stale state leak ─


@pytest.mark.parametrize(
    "active",
    [("alpha",), ("beta",), ("alpha", "beta"), ()],
    ids=["alpha-alone", "beta-alone", "both-together", "both-removed"],
)
def test_two_independent_providers_alone_together_and_removed(
    tmp_path: Path, active: tuple[str, ...]
) -> None:
    by_label = {r["label"]: r for r in _run_proxy(tmp_path, _yaml(*active), _matrix_requests())}
    for which in ("alpha", "beta"):
        if which in active:
            _assert_custom_agreement(by_label[f"rel_{which}"], which)
            _assert_custom_agreement(by_label[f"abs_{which}"], which)
            _assert_custom_agreement(by_label[f"named_{which}"], which)
        else:
            named = by_label[f"named_{which}"]
            assert (named["status"], named["sent"]) == (404, [])
            assert (by_label[f"rel_{which}"]["status"], by_label[f"rel_{which}"]["sent"]) == (
                401,
                [],
            )
            assert (by_label[f"abs_{which}"]["status"], by_label[f"abs_{which}"]["sent"]) == (
                403,
                [],
            )
    _assert_builtin_agreement(by_label["builtin_openai"], "openai")
    _assert_builtin_agreement(by_label["builtin_anthropic"], "anthropic")
    _assert_builtin_agreement(by_label["named_openai"], "openai")
    _assert_builtin_agreement(by_label["named_anthropic"], "anthropic")


@pytest.mark.parametrize("active", [("alpha", "beta"), ("beta",)], ids=["listed", "removed"])
def test_the_model_gateway_agrees_with_the_named_provider(
    tmp_path: Path, active: tuple[str, ...]
) -> None:
    """The list comes from ``config.yaml``. A removed provider leaves it at the next start."""
    listed = ("mod14_openai/mod14-chat-model", "mod14_anthropic/any", "openai/mod14-chat-model")
    config = _yaml(*active) + "gateway:\n  models:\n" + "".join(f"    - {m}\n" for m in listed)
    path = "/gateway/v1/chat/completions"
    openai = {"Authorization": "Bearer " + OPENAI_CRED}
    catalog = {"label": "catalog", "method": "GET", "path": "/gateway/v1/models"}
    alpha, beta, builtin, models = _run_proxy(
        tmp_path,
        config,
        [
            {"label": "a", "path": path, "body": {**CHAT_BODY, "model": listed[0]}, "headers": {}},
            {"label": "b", "path": path, "body": {**CHAT_BODY, "model": listed[1]}, "headers": {}},
            {"label": "c", "path": path, "body": {**CHAT_BODY, "model": listed[2]}}
            | {"headers": openai},
            {**catalog, "body": {}, "headers": {}},
        ],
    )
    visible = [model["id"] for model in json.loads(models["response"])["data"]]
    if "alpha" in active:
        _assert_custom_agreement(alpha, "alpha")
        assert json.loads(alpha["sent"][0]["body"])["model"] == CHAT_BODY["model"]
        assert alpha["row"]["model"] == CHAT_BODY["model"]
        assert visible == [listed[0]]
    else:
        assert (alpha["status"], alpha["sent"], visible) == (404, [], [])
    # The Anthropic format is not the one of the gateway.
    assert (beta["status"], beta["sent"]) == (404, [])
    _assert_builtin_agreement(builtin, "openai")


def test_removed_then_restored_has_zero_stale_breaker_limit_or_routing_leak(
    tmp_path: Path,
) -> None:
    """Trip alpha breaker/limit -> remove alpha (fail-closed) -> restore alpha (clean)."""
    to_alpha = {
        "path": "/v1/chat/completions",
        "body": CHAT_BODY,
        "headers": {"Host": "127.0.0.1:{A}"},
    }
    to_beta = {
        "path": "/v1/messages",
        "body": MESSAGES_BODY,
        "headers": {"Host": "127.0.0.1:{B}", **ANTHROPIC_VERSION},
    }

    # Phase 1: Both configured; trip alpha's circuit breaker (5x 500 -> 503) while beta stays 200.
    phase1 = _run_proxy(
        tmp_path,
        _yaml("alpha", "beta"),
        [
            {"label": "alpha_fail", **to_alpha, "failing": {"alpha": 500}},
            {"label": "alpha_fail", **to_alpha, "failing": {"alpha": 500}},
            {"label": "alpha_fail", **to_alpha, "failing": {"alpha": 500}},
            {"label": "alpha_fail", **to_alpha, "failing": {"alpha": 500}},
            {"label": "alpha_fail", **to_alpha, "failing": {"alpha": 500}},
            {"label": "alpha_tripped", **to_alpha},
            {"label": "beta_isolated", **to_beta},
        ],
    )
    assert [r["status"] for r in phase1[:5]] == [500] * 5
    assert phase1[5]["status"] == 503
    tripped_err = json.loads(phase1[5]["response"])["error"]
    assert (tripped_err["type"], tripped_err["provider"]) == (
        "circuit_breaker_open",
        "custom:mod14_openai",
    )
    _assert_custom_agreement(phase1[6], "beta")

    # Phase 2: Remove alpha in the SAME TOKENPAK_HOME. Alpha fails closed locally (401/403,
    # never 503 stale breaker, 0 sends, even with a client key on absolute URL or custom host).
    phase2 = {
        r["label"]: r
        for r in _run_proxy(
            tmp_path,
            _yaml("beta"),
            [
                {"label": "rel_alpha_removed", **to_alpha},
                {
                    "label": "abs_alpha_removed_with_key",
                    "path": "http://127.0.0.1:{A}/v1/chat/completions",
                    "body": CHAT_BODY,
                    "headers": {
                        "Host": "127.0.0.1:{A}",
                        "Authorization": "Bearer " + OPENAI_CRED,
                    },
                },
                {
                    "label": "removed_host_with_key",
                    "path": "/v1/chat/completions",
                    "body": CHAT_BODY,
                    "headers": {
                        "Host": "removed-gateway.example.test",
                        "Authorization": "Bearer " + OPENAI_CRED,
                    },
                },
                {"label": "beta_still_up", **to_beta},
            ],
        )
    }
    assert (phase2["rel_alpha_removed"]["status"], phase2["rel_alpha_removed"]["sent"]) == (
        401,
        [],
    )
    assert (
        phase2["abs_alpha_removed_with_key"]["status"],
        phase2["abs_alpha_removed_with_key"]["sent"],
    ) == (403, [])
    assert (phase2["removed_host_with_key"]["status"], phase2["removed_host_with_key"]["sent"]) == (
        403,
        [],
    )
    _assert_custom_agreement(phase2["beta_still_up"], "beta")

    # Phase 3: Restore both in the SAME TOKENPAK_HOME -> alpha serves 200 with zero stale state.
    phase3 = {
        r["label"]: r
        for r in _run_proxy(
            tmp_path,
            _yaml("alpha", "beta"),
            [
                {"label": "rel_alpha", **to_alpha},
                {"label": "rel_beta", **to_beta},
            ],
        )
    }
    _assert_custom_agreement(phase3["rel_alpha"], "alpha")
    _assert_custom_agreement(phase3["rel_beta"], "beta")
    assert phase3["rel_beta"]["row"]["id"] > phase2["beta_still_up"]["row"]["id"]


def test_rate_limit_and_concurrency_limits_isolate_providers_on_shared_host(
    tmp_path: Path,
) -> None:
    to_alpha = {
        "path": "/v1/chat/completions",
        "body": CHAT_BODY,
        "headers": {"Host": "127.0.0.1:{A}"},
    }
    to_beta = {
        "path": "/v1/messages",
        "body": MESSAGES_BODY,
        "headers": {"Host": "127.0.0.1:{B}", **ANTHROPIC_VERSION},
    }

    # 429 rate-limit circuit on alpha never blocks beta on the same host 127.0.0.1.
    rl_results = _run_proxy(
        tmp_path / "rl",
        _yaml("alpha", "beta"),
        [
            *[{"label": "a429", **to_alpha, "failing": {"alpha": 429}}] * 6,
            {"label": "b", **to_beta},
        ],
    )
    assert [r["status"] for r in rl_results[:6]] == [429] * 5 + [503]
    rl_err = json.loads(rl_results[5]["response"])["error"]
    assert (rl_err["type"], rl_err["provider"]) == (
        "rate_limit_circuit_open",
        "custom:mod14_openai",
    )
    _assert_custom_agreement(rl_results[6], "beta")

    # Concurrency limit 1 held on alpha never blocks beta, while a second alpha gets 503.
    held = ["alpha", to_alpha]
    to_b, to_a = _run_proxy(
        tmp_path / "conc",
        _yaml("alpha", "beta"),
        [
            {"label": "b_while_a_held", **to_beta, "while_held": held},
            {"label": "a_while_a_held", **to_alpha, "while_held": held},
        ],
        TOKENPAK_UPSTREAM_CONCURRENCY="1",
        TOKENPAK_UPSTREAM_ACQUIRE_TIMEOUT="1",
    )
    assert to_b["status"] == 200
    assert [s["upstream"] for s in to_b["sent"]] == ["alpha", "beta"]
    assert to_a["status"] == 503
    assert json.loads(to_a["response"])["error"]["type"] == "upstream_concurrency_exhausted"
    assert [s["upstream"] for s in to_a["sent"]] == ["alpha"]


# ── 2. Shared bare host, distinct ports, base path/query & scheme separation ─


def test_shared_bare_host_and_distinct_port_disambiguation(tmp_path: Path) -> None:
    # Single provider on 127.0.0.1: portless Host selects it unambiguously.
    (solo,) = _run_proxy(
        tmp_path / "solo",
        _yaml("alpha"),
        [
            {
                "label": "bare_solo",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1"},
            }
        ],
    )
    _assert_custom_agreement(solo, "alpha")

    # Two providers sharing 127.0.0.1: portless Host is ambiguous -> refuses without client key,
    # falls back to built-in OpenAI with client key (never leaking custom keys).
    no_key, with_key, explicit_a, explicit_b = _run_proxy(
        tmp_path / "shared",
        _yaml("alpha", "beta"),
        [
            {
                "label": "bare_no_key",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1"},
            },
            {
                "label": "bare_client_key",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1", "Authorization": "Bearer " + OPENAI_CRED},
            },
            {
                "label": "port_a",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
            {
                "label": "port_b",
                "path": "/v1/messages",
                "body": MESSAGES_BODY,
                "headers": {"Host": "127.0.0.1:{B}", **ANTHROPIC_VERSION},
            },
        ],
    )
    assert (no_key["status"], no_key["sent"]) == (401, [])
    _assert_builtin_agreement(with_key, "openai")
    _assert_custom_agreement(explicit_a, "alpha")
    _assert_custom_agreement(explicit_b, "beta")


def test_custom_base_path_fixed_query_precedence_and_scheme_disambiguation(
    tmp_path: Path,
) -> None:
    config = _yaml("alpha").replace(
        "http://127.0.0.1:{A}/v1",
        "http://127.0.0.1:{A}/gw/v1?api-version=2026-08-01",
    )
    rel, abs_req = _run_proxy(
        tmp_path,
        config,
        [
            {
                "label": "rel",
                "path": "/v1/chat/completions?api-version=client&stream=false",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
            {
                "label": "abs",
                "path": "http://127.0.0.1:{A}/gw/v1/chat/completions?api-version=2026-08-01&stream=false",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
        ],
    )
    for res in (rel, abs_req):
        assert res["status"] == 200
        (sent,) = res["sent"]
        assert sent["upstream"] == "alpha"
        assert sent["path"] == "/gw/v1/chat/completions?api-version=2026-08-01&stream=false"
        assert sent["headers"]["authorization"] == f"Bearer {ALPHA_CRED}"
        assert res["plan_provider"] == "custom-mod14_openai"

    # Same host:port across http vs https: Host header cannot guess scheme; absolute URL can.
    p_http = CustomProvider(
        name="plain",
        endpoint="http://dual.example.test:443/v1",
        format="openai-chat",
        api_key_env="PLAIN_KEY",
        hostname="dual.example.test",
    )
    p_https = CustomProvider(
        name="tls",
        endpoint="https://dual.example.test/v1",
        format="openai-chat",
        api_key_env="TLS_KEY",
        hostname="dual.example.test",
    )
    reg = build_default_registry()
    adapters = build_custom_adapters([p_http, p_https], reg)
    assert not any(
        a.detect("/v1/chat/completions", {"Host": "dual.example.test:443"}, None) for a in adapters
    )
    assert adapters[0].detect("http://dual.example.test:443/v1/chat/completions", {}, None)
    assert adapters[1].detect("https://dual.example.test/v1/chat/completions", {}, None)


# ── 3. Alias precedence, case sensitivity, duplicates & fallback ─────────────


def test_alias_precedence_case_preservation_and_registry_parity(tmp_path: Path) -> None:
    # Built-in ProviderRegistry aliases and PROVIDER_URLS stay canonical.
    builtin_reg = ProviderRegistry(BUILTIN_PROVIDER_SPECS)
    assert builtin_reg.provider_urls() == builtin_provider_urls() == PROVIDER_URLS
    assert builtin_reg.get("codex") is builtin_reg.get("openai-codex")
    assert builtin_reg.get("gemini") is builtin_reg.get("google")

    # Custom providers named like built-ins or built-in aliases never overwrite built-ins.
    colliding = [
        CustomProvider(
            name="openai",
            endpoint="http://127.0.0.1:18081/v1",
            format="openai-chat",
            api_key_env="MOD14_ALPHA_KEY",
            hostname="127.0.0.1",
        ),
        CustomProvider(
            name="codex",
            endpoint="http://127.0.0.1:18082/v1",
            format="openai-responses",
            api_key_env="MOD14_BETA_KEY",
            hostname="127.0.0.1",
        ),
    ]
    unified = build_provider_registry(colliding)
    assert unified.get("openai").is_custom is False
    assert unified.get("codex").name == "openai-codex"
    assert unified.get("custom-openai").is_custom is True
    assert unified.get("custom-codex").is_custom is True

    # Live proxy: custom providers literally named openai and anthropic stay distinct from built-ins.
    shadow_cfg = (
        _yaml("alpha", "beta")
        .replace("mod14_openai", "openai")
        .replace("mod14_anthropic", "anthropic")
    )
    results = {
        r["label"]: r for r in _run_proxy(tmp_path / "shadow", shadow_cfg, _matrix_requests())
    }
    _assert_builtin_agreement(results["builtin_openai"], "openai")
    _assert_builtin_agreement(results["builtin_anthropic"], "anthropic")
    for label, upstream, provider in (
        ("rel_alpha", "alpha", "custom-openai"),
        ("abs_alpha", "alpha", "custom-openai"),
        ("rel_beta", "beta", "custom-anthropic"),
        ("abs_beta", "beta", "custom-anthropic"),
    ):
        assert results[label]["status"] == 200
        assert results[label]["sent"][0]["upstream"] == upstream
        assert results[label]["plan_provider"] == provider
        assert results[label]["row"]["provider_usage_provider"] == provider

    # Case-distinct custom names preserve case across receipt and ledger.
    case_cfg = (
        _yaml("alpha", "beta")
        .replace("mod14_openai", "GateOne")
        .replace("mod14_anthropic", "gateone")
    )
    case_results = _run_proxy(
        tmp_path / "case",
        case_cfg,
        [
            {
                "label": "upper",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
            {
                "label": "lower",
                "path": "/v1/messages",
                "body": MESSAGES_BODY,
                "headers": {"Host": "127.0.0.1:{B}", **ANTHROPIC_VERSION},
            },
        ],
    )
    for res, expected in zip(case_results, ("custom-GateOne", "custom-gateone")):
        assert res["status"] == 200
        assert res["plan_provider"] == expected
        assert res["row"]["provider_usage_provider"] == expected


def test_duplicate_endpoint_and_unsupported_format_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = {
        "providers": {
            "first": {"endpoint": "https://dup.example.test/v1", "format": "openai"},
            "second_dup": {"endpoint": "https://DUP.EXAMPLE.TEST:443/alt", "format": "anthropic"},
            "bad_format": {"endpoint": "https://badfmt.example.test/v1", "format": "xml-rpc"},
            "valid_sibling": {"endpoint": "https://ok.example.test/v1", "format": "anthropic"},
        }
    }
    monkeypatch.setattr("tokenpak.core.config_loader.load_config", lambda: cfg)
    loaded = load_custom_providers()
    assert [p.name for p in loaded] == ["first", "valid_sibling"]


# ── 4. Mid-request config mutation (pinned per-request selection) ────────────


@pytest.mark.parametrize("named", [False, True], ids=["host", "named"])
def test_mid_request_config_mutation_pins_in_flight_and_running_proxy(
    tmp_path: Path, named: bool
) -> None:
    to_alpha = {
        "path": "/p/mod14_openai/v1/chat/completions" if named else "/v1/chat/completions",
        "body": CHAT_BODY,
        "headers": {} if named else {"Host": "127.0.0.1:{A}"},
    }
    to_beta = {
        "path": "/p/mod14_anthropic/v1/messages" if named else "/v1/messages",
        "body": MESSAGES_BODY,
        "headers": {**({} if named else {"Host": "127.0.0.1:{B}"}), **ANTHROPIC_VERSION},
    }
    absent = 404 if named else 401

    # Replace config.yaml with beta ONLY between route planning and upstream send.
    in_flight, after_alpha, after_beta = _run_proxy(
        tmp_path,
        _yaml("alpha"),
        [
            {"label": "in_flight", "change_config": _yaml("beta"), **to_alpha},
            {"label": "after_alpha", **to_alpha},
            {"label": "after_beta", **to_beta},
        ],
    )
    _assert_custom_agreement(in_flight, "alpha")
    _assert_custom_agreement(after_alpha, "alpha")
    assert (after_beta["status"], after_beta["sent"]) == (absent, [])
    assert "mod14_anthropic" in (tmp_path / "tpk" / "config.yaml").read_text(encoding="utf-8")

    # Next proxy start in the same home picks up the beta-only configuration cleanly.
    restarted_alpha, restarted_beta = _run_proxy(
        tmp_path,
        _yaml("beta"),
        [{"label": "r_alpha", **to_alpha}, {"label": "r_beta", **to_beta}],
    )
    assert (restarted_alpha["status"], restarted_alpha["sent"]) == (absent, [])
    _assert_custom_agreement(restarted_beta, "beta")


# ── 5. Endpoint identity vs delegated wire format & transform grants ─────────


def test_endpoint_identity_separate_from_delegated_wire_format_and_grants(tmp_path: Path) -> None:
    # No new transform grants permitted by fixture qualification.
    assert BYTE_EXACT_TRANSFORMS == frozenset()
    assert NORMALIZED_ROUTE_TRANSFORMS == frozenset(
        {
            Transform.TPK_DIRECTIVE_STRIP,
            Transform.TOOL_SCHEMA_NORMALIZE,
            Transform.CACHE_MARKERS,
            Transform.CAPSULE,
            Transform.VAULT_INJECT,
            Transform.DLP_REDACT,
        }
    )

    # OpenAI custom endpoint receiving foreign Anthropic headers still injects OpenAI vault shape
    # (system message for chat, instructions for responses) and sends configured Bearer key.
    chat_foreign = {
        "label": "chat_foreign",
        "path": "/v1/chat/completions",
        "body": {**CHAT_BODY, "model": "grok-4"},
        "headers": {"Host": "127.0.0.1:{A}", **ANTHROPIC_VERSION},
    }
    resp_foreign = {
        "label": "resp_foreign",
        "path": "/v1/responses",
        "body": RESPONSES_BODY,
        "headers": {"Host": "127.0.0.1:{A}", "x-api-key": "foreign-gateway-header"},
    }
    chat_res, resp_res = _run_proxy(tmp_path / "oai", _yaml("alpha"), [chat_foreign, resp_foreign])
    assert chat_res["status"] == 200 and resp_res["status"] == 200
    assert chat_res["adapters"] == ["openai-chat"]
    assert resp_res["adapters"] == ["openai-responses"]
    chat_sent = json.loads(chat_res["sent"][0]["body"])
    resp_sent = json.loads(resp_res["sent"][0]["body"])
    assert "system" not in chat_sent and chat_sent["messages"][0]["role"] == "system"
    assert "system" not in resp_sent and "[VAULT-CTX]" in resp_sent["instructions"]
    assert chat_res["sent"][0]["headers"]["authorization"] == f"Bearer {ALPHA_CRED}"
    assert "x-api-key" not in chat_res["sent"][0]["headers"]
    # Client-supplied gateway key is preserved (not overwritten by configured credential).
    assert resp_res["sent"][0]["headers"]["x-api-key"] == "foreign-gateway-header"
    assert "authorization" not in resp_res["sent"][0]["headers"]
    assert (
        chat_res["plan_provider"]
        == chat_res["row"]["provider_usage_provider"]
        == "custom-mod14_openai"
    )
    assert (
        resp_res["plan_provider"]
        == resp_res["row"]["provider_usage_provider"]
        == "custom-mod14_openai"
    )

    # Google-format custom provider injects into systemInstruction and sends x-goog-api-key
    # (preserving a client header when supplied, or injecting api_key_env otherwise).
    google_cfg = _yaml("beta") + ENTRIES["alpha"].replace("format: openai", "format: google")
    goog_client_res, goog_injected_res = _run_proxy(
        tmp_path / "goog",
        google_cfg,
        [
            {
                "label": "goog_client_hdr",
                "path": "http://127.0.0.1:{A}/gateway/gemini-2.5-pro:generateContent",
                "body": GEMINI_BODY,
                "headers": {"Host": "127.0.0.1:{A}", "x-goog-api-key": "custom-goog-hdr"},
            },
            {
                "label": "goog_injected_key",
                "path": "http://127.0.0.1:{A}/v1beta/models/gemini-2.5-pro:generateContent",
                "body": GEMINI_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
        ],
    )
    for goog_res, expected_goog_key in (
        (goog_client_res, "custom-goog-hdr"),
        (goog_injected_res, ALPHA_CRED),
    ):
        assert goog_res["status"] == 200
        goog_sent = json.loads(goog_res["sent"][0]["body"])
        assert "[VAULT-CTX]" in json.dumps(goog_sent["systemInstruction"])
        assert goog_res["sent"][0]["headers"]["x-goog-api-key"] == expected_goog_key
        assert "authorization" not in goog_res["sent"][0]["headers"]
        assert (
            goog_res["plan_provider"]
            == goog_res["row"]["provider_usage_provider"]
            == "custom-mod14_openai"
        )
        assert goog_res["row"]["provider_usage_source"] == "unavailable"


# ── 6. Negative / ambiguous routing & credential selection fail closed ───────


def _jwt_part(obj: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def test_negative_ambiguous_routing_and_credentials_fail_closed_before_send(
    tmp_path: Path,
) -> None:
    codex_jwt = ".".join(
        [
            _jwt_part({"alg": "none", "typ": "JWT"}),
            _jwt_part({"https://api.openai.com/auth": {"chatgpt_account_id": "mod14"}}),
            "sig",
        ]
    )

    # Cross-vendor credential mismatches, duplicate auth headers, and unconfigured hosts MUST
    # fail closed with ZERO upstream sends.
    negative_requests = [
        {
            "label": "google_key_on_openai_chat",
            "path": "/v1/chat/completions",
            "body": CHAT_BODY,
            "headers": {"Authorization": "Bearer " + GOOGLE_CRED},
        },
        {
            "label": "google_key_on_codex",
            "path": "/codex/responses",
            "body": RESPONSES_BODY,
            "headers": {"x-api-key": GOOGLE_CRED, "Authorization": "Bearer " + codex_jwt},
        },
        {
            "label": "google_key_on_anthropic",
            "path": "/v1/messages",
            "body": MESSAGES_BODY,
            "headers": {"x-api-key": GOOGLE_CRED, **ANTHROPIC_VERSION},
        },
        {
            "label": "anthropic_key_on_openai",
            "path": "/v1/chat/completions",
            "body": CHAT_BODY,
            "headers": {"Authorization": "Bearer " + ANTHROPIC_CRED},
        },
        {
            "label": "openai_key_on_anthropic",
            "path": "/v1/messages",
            "body": MESSAGES_BODY,
            "headers": {"x-api-key": OPENAI_CRED, **ANTHROPIC_VERSION},
        },
        {
            "label": "duplicate_conflicting_auth",
            "path": "/v1/messages",
            "body": MESSAGES_BODY,
            "headers": {
                "x-api-key": ANTHROPIC_CRED,
                "Authorization": "Bearer " + OPENAI_CRED,
                **ANTHROPIC_VERSION,
            },
        },
        {
            "label": "unconfigured_absolute_host",
            "path": "https://unconfigured.example.test/v1/chat/completions",
            "body": CHAT_BODY,
            "headers": {
                "Host": "unconfigured.example.test",
                "Authorization": "Bearer " + OPENAI_CRED,
            },
        },
    ]
    results = _run_proxy(tmp_path / "neg", _yaml(), negative_requests)
    assert len(results) == len(negative_requests)
    assert [r["label"] for r in results] == [req["label"] for req in negative_requests]
    for res in results:
        assert res["sent"] == [], f"{res['label']} unexpectedly sent upstream: {res['sent']}"
        assert res["status"] in (0, 400, 401, 403), (res["label"], res["status"], res["response"])

    # Missing api_key_env on a configured custom provider fails closed (401, 0 sends).
    (missing_env_res,) = _run_proxy(
        tmp_path / "missing_env",
        _yaml("alpha"),
        [
            {
                "label": "missing_env_key",
                "path": "/v1/chat/completions",
                "body": CHAT_BODY,
                "headers": {"Host": "127.0.0.1:{A}"},
            }
        ],
        include_keys=False,
    )
    assert (missing_env_res["status"], missing_env_res["sent"]) == (401, [])

    # Router fails closed on fragments and Content-Length mismatches before send.
    router = ProviderRouter(
        custom_urls={"custom-gw": "https://gw.example.test/v1"},
        custom_hosts={"https://gw.example.test/v1": "custom-gw"},
    )
    with pytest.raises(ValueError, match="fragments"):
        router.route("/v1/chat/completions#frag", {"Host": "gw.example.test:443"})
    with pytest.raises(ValueError, match="Content-Length mismatch"):
        router.route(
            "/v1/chat/completions",
            {"Host": "gw.example.test:443", "Content-Length": "999"},
            b"{}",
        )

    # ConfigValidator rejects unsafe custom endpoints (userinfo, fragment, query credential).
    unsafe_userinfo = "https://" + "usr" + ":" + "pwd" + "@bad.example.test/v1"
    validator = ConfigValidator()
    exit_code, errors, _warnings = validator.validate_dict(
        {
            "providers": {
                "bad_userinfo": {"endpoint": unsafe_userinfo},
                "bad_fragment": {"endpoint": "https://frag.example.test/v1#x"},
                "bad_query": {"endpoint": "https://q.example.test/v1?api_key=leak"},
            }
        }
    )
    assert exit_code == 1
    assert len(errors) >= 3
