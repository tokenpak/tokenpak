# SPDX-License-Identifier: Apache-2.0
"""Two custom providers from ``config.yaml``, through the shipping proxy.

``acme_alpha`` speaks OpenAI Chat and ``beta_gate`` speaks Anthropic Messages.
Both are on ``127.0.0.1``, on different ports. Each configuration runs in its
own proxy process (see ``_provider_identity_child.py``), so no test reaches a
provider or reads the user's files.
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

CHILD = Path(__file__).with_name("_provider_identity_child.py")
# Each proxy process takes a few seconds; some tests start four.
pytestmark = pytest.mark.timeout(120)

ENTRIES = {
    "alpha": (
        "  acme_alpha:\n    endpoint: http://127.0.0.1:{A}/v1\n"
        "    format: openai\n    api_key_env: ACME_ALPHA_KEY\n"
    ),
    "beta": (
        "  beta_gate:\n    endpoint: http://127.0.0.1:{B}/v1\n"
        "    format: anthropic\n    api_key_env: BETA_GATE_KEY\n"
    ),
}
ALPHA_KEY = "alpha-key-fixture"
BETA_KEY = "beta-key-fixture"
OPENAI_KEY = "sk-" + "proj-" + "c" * 24
ANTHROPIC_KEY = "sk-" + "ant-api03-" + "d" * 24
VERSION = {"anthropic-version": "2023-06-01"}
CHAT = {"model": "acme-model", "messages": [{"role": "user", "content": "explain tracing"}]}
MESSAGES = {
    "model": "beta-model",
    "max_tokens": 16,
    "messages": [{"role": "user", "content": "explain tracing"}],
}


def _config(*names: str) -> str:
    if not names:
        return "providers: {}\n"
    return "providers:\n" + "".join(ENTRIES[name] for name in names)


def _run(
    home: Path, config: str, requests: list[dict[str, Any]], **settings: str
) -> list[dict[str, Any]]:
    """Start one proxy process on *config* and return what each request did."""
    home.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TOKENPAK_", "ANTHROPIC_", "OPENAI_", "GOOGLE_", "GEMINI_"))
        and not key.lower().endswith("_proxy")
    }
    env.update(
        TOKENPAK_HOME=str(home / "tpk"),
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_VAULT_INJECTION="1",
        TOKENPAK_INJECT_MIN_PROMPT="0",
        ACME_ALPHA_KEY=ALPHA_KEY,
        BETA_GATE_KEY=BETA_KEY,
        PYTHONPATH=str(Path(tokenpak.__file__).parents[1]),
        **settings,
    )
    spec = home / "spec.json"
    out = home / "out.json"
    out.unlink(missing_ok=True)
    spec.write_text(
        json.dumps({"config": config, "requests": requests, "out": str(out)}), encoding="utf-8"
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


def _probes() -> list[dict[str, Any]]:
    """The same requests for every configuration."""
    requests = []
    for name, port, path, body, extra in (
        ("alpha", "{A}", "/v1/chat/completions", CHAT, {}),
        ("beta", "{B}", "/v1/messages", MESSAGES, VERSION),
    ):
        headers = {"Host": f"127.0.0.1:{port}", **extra}
        requests += [
            {"label": f"rel_{name}", "path": path, "body": body, "headers": headers},
            {
                "label": f"abs_{name}",
                "path": f"http://127.0.0.1:{port}{path}",
                "body": body,
                "headers": headers,
            },
        ]
    requests += [
        {
            "label": "client_openai",
            "path": "/v1/chat/completions",
            "body": CHAT,
            "headers": {"Authorization": "Bearer " + OPENAI_KEY},
        },
        {
            "label": "client_anthropic",
            "path": "/v1/messages",
            "body": MESSAGES,
            "headers": {"x-api-key": ANTHROPIC_KEY, **VERSION},
        },
    ]
    return requests


def _assert_custom(result: dict[str, Any], name: str) -> None:
    """One provider got the request, and every record of it says so."""
    upstream, provider, path = {
        "alpha": ("alpha", "custom-acme_alpha", "/v1/chat/completions"),
        "beta": ("beta", "custom-beta_gate", "/v1/messages"),
    }[name]
    assert result["status"] == 200, result["response"]
    (sent,) = result["sent"]
    assert (sent["upstream"], sent["path"]) == (upstream, path)
    assert result["plan_provider"] == provider
    assert result["row"]["provider_usage_provider"] == provider
    body = json.loads(sent["body"])
    headers = sent["headers"]
    if name == "alpha":
        # OpenAI wire format: bearer key, and vault context as a system message.
        assert headers["authorization"] == f"Bearer {ALPHA_KEY}"
        assert "x-api-key" not in headers
        assert "system" not in body
        assert "[VAULT-CTX]" in body["messages"][0]["content"]
        assert body["messages"][0]["role"] == "system"
    else:
        # Anthropic wire format: x-api-key, and vault context in ``system``.
        assert headers["x-api-key"] == BETA_KEY
        assert "authorization" not in headers
        assert headers["anthropic-version"] == VERSION["anthropic-version"]
        assert "[VAULT-CTX]" in json.dumps(body["system"])
        assert [m["role"] for m in body["messages"]] == ["user"]
    assert result["adapters"] == [{"alpha": "openai-chat", "beta": "anthropic-messages"}[name]]


def _assert_builtin(result: dict[str, Any], provider: str) -> None:
    address, header, value = {
        "openai": (
            "https://api.openai.com/v1/chat/completions",
            "authorization",
            "Bearer " + OPENAI_KEY,
        ),
        "anthropic": ("https://api.anthropic.com/v1/messages", "x-api-key", ANTHROPIC_KEY),
    }[provider]
    assert result["status"] == 200, result["response"]
    (sent,) = result["sent"]
    assert sent["upstream"] == "builtin"
    assert sent["headers"]["x-fake-original-url"] == address
    assert sent["headers"][header] == value
    assert ALPHA_KEY not in json.dumps(sent) and BETA_KEY not in json.dumps(sent)
    assert result["plan_provider"] == provider
    assert result["row"]["provider_usage_provider"] == provider


def _assert_state(results: list[dict[str, Any]], configured: tuple[str, ...]) -> None:
    by_label = {r["label"]: r for r in results}
    for name in ("alpha", "beta"):
        relative, absolute = by_label[f"rel_{name}"], by_label[f"abs_{name}"]
        if name in configured:
            _assert_custom(relative, name)
            _assert_custom(absolute, name)
        else:
            # Removed: the configured key is gone and nothing is forwarded.
            assert (relative["status"], relative["sent"]) == (401, [])
            assert (absolute["status"], absolute["sent"]) == (403, [])
    _assert_builtin(by_label["client_openai"], "openai")
    _assert_builtin(by_label["client_anthropic"], "anthropic")


@pytest.mark.parametrize(
    "configured",
    [("alpha",), ("beta",), ("alpha", "beta"), ()],
    ids=["alpha-alone", "beta-alone", "together", "none"],
)
def test_each_configuration(tmp_path: Path, configured: tuple[str, ...]) -> None:
    _assert_state(_run(tmp_path, _config(*configured), _probes()), configured)


def test_remove_and_restore_in_one_home(tmp_path: Path) -> None:
    """Records of an earlier configuration do not steer a later one."""
    for configured in (("alpha", "beta"), ("beta",), (), ("alpha", "beta")):
        _assert_state(_run(tmp_path, _config(*configured), _probes()), configured)


@pytest.mark.parametrize("configured", ["alpha", "beta"])
def test_bare_host_with_one_provider_is_that_provider(tmp_path: Path, configured: str) -> None:
    port_less = {"Host": "127.0.0.1"}
    path, body = {
        "alpha": ("/v1/chat/completions", CHAT),
        "beta": ("/v1/messages", MESSAGES),
    }[configured]
    headers = port_less if configured == "alpha" else {**port_less, **VERSION}
    (result,) = _run(
        tmp_path,
        _config(configured),
        [{"label": "bare", "path": path, "body": body, "headers": headers}],
    )
    _assert_custom(result, configured)


def test_bare_host_shared_by_two_providers_selects_neither(tmp_path: Path) -> None:
    """No port and two owners: no configured key is used."""
    results = _run(
        tmp_path,
        _config("alpha", "beta"),
        [
            {
                "label": "no_key",
                "path": "/v1/chat/completions",
                "body": CHAT,
                "headers": {"Host": "127.0.0.1"},
            },
            {
                "label": "client_key",
                "path": "/v1/chat/completions",
                "body": CHAT,
                "headers": {"Host": "127.0.0.1", "Authorization": "Bearer " + OPENAI_KEY},
            },
        ],
    )
    assert (results[0]["status"], results[0]["sent"]) == (401, [])
    _assert_builtin(results[1], "openai")


def test_provider_named_like_a_builtin_does_not_take_its_traffic(tmp_path: Path) -> None:
    config = _config("alpha", "beta").replace("acme_alpha", "openai")
    config = config.replace("beta_gate", "anthropic")
    results = {r["label"]: r for r in _run(tmp_path, config, _probes())}
    _assert_builtin(results["client_openai"], "openai")
    _assert_builtin(results["client_anthropic"], "anthropic")
    for label, provider, upstream in (
        ("rel_alpha", "custom-openai", "alpha"),
        ("abs_alpha", "custom-openai", "alpha"),
        ("rel_beta", "custom-anthropic", "beta"),
        ("abs_beta", "custom-anthropic", "beta"),
    ):
        result = results[label]
        assert result["sent"][0]["upstream"] == upstream
        assert result["plan_provider"] == provider
        assert result["row"]["provider_usage_provider"] == provider


def test_endpoint_base_path_is_the_same_for_relative_and_absolute_urls(tmp_path: Path) -> None:
    config = _config("alpha").replace("{A}/v1", "{A}/gateway/v1")
    results = _run(
        tmp_path,
        config,
        [
            {
                "label": "rel",
                "path": "/v1/chat/completions",
                "body": CHAT,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
            {
                "label": "abs",
                "path": "http://127.0.0.1:{A}/gateway/v1/chat/completions",
                "body": CHAT,
                "headers": {"Host": "127.0.0.1:{A}"},
            },
        ],
    )
    for result in results:
        (sent,) = result["sent"]
        assert (sent["upstream"], sent["path"]) == ("alpha", "/gateway/v1/chat/completions")
        assert sent["headers"]["authorization"] == f"Bearer {ALPHA_KEY}"
        assert result["plan_provider"] == "custom-acme_alpha"


def test_config_edit_during_a_request_applies_at_the_next_start(tmp_path: Path) -> None:
    """``config.yaml`` is replaced after routing and before forwarding."""
    alpha = {
        "path": "/v1/chat/completions",
        "body": CHAT,
        "headers": {"Host": "127.0.0.1:{A}"},
    }
    beta = {
        "path": "/v1/messages",
        "body": MESSAGES,
        "headers": {"Host": "127.0.0.1:{B}", **VERSION},
    }
    during, next_alpha, next_beta = _run(
        tmp_path,
        _config("alpha"),
        [
            {"label": "during", "change_config": _config("beta"), **alpha},
            {"label": "next_alpha", **alpha},
            {"label": "next_beta", **beta},
        ],
    )
    _assert_custom(during, "alpha")
    _assert_custom(next_alpha, "alpha")
    assert (next_beta["status"], next_beta["sent"]) == (401, [])
    assert "beta_gate" in (tmp_path / "tpk" / "config.yaml").read_text(encoding="utf-8")


def test_ledger_row_of_a_custom_provider_today(tmp_path: Path) -> None:
    """What the ledger has now, so that a change of it is seen.

    The fakes report 120/30 and 200/45 tokens. The input is not read from that
    report: the row has the estimate of the proxy and says so.
    """
    results = {r["label"]: r for r in _run(tmp_path, _config("alpha", "beta"), _probes())}
    for label, name, output in (
        ("rel_alpha", "custom-acme_alpha", 30),
        ("rel_beta", "custom-beta_gate", 45),
    ):
        row = results[label]["row"]
        assert row["provider_usage_provider"] == name
        assert row["provider_usage_source"] == "unavailable"
        assert row["provider_input_tokens"] is None
        assert row["provider_output_tokens"] is None
        assert (row["input_tokens"], row["output_tokens"]) == (10, output)
        assert row["cost_basis"] == "route_cost_unknown"


def test_a_second_process_in_one_home_reports_its_own_rows(tmp_path: Path) -> None:
    ask = {
        "label": "alpha",
        "path": "/v1/chat/completions",
        "body": CHAT,
        "headers": {"Host": "127.0.0.1:{A}"},
    }
    rows = [_run(tmp_path, _config("alpha"), [ask])[0]["row"] for _ in range(2)]
    assert rows[0]["id"] < rows[1]["id"]


def _part(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def test_google_key_never_reaches_codex_openai_or_anthropic(tmp_path: Path) -> None:
    key = "AI" + "za" + "Sy" + "F" * 33
    token = ".".join(
        [
            _part({"alg": "none", "typ": "JWT"}),
            _part({"https://api.openai.com/auth": {"chatgpt_account_id": "fixture"}}),
            "sig",
        ]
    )
    reply = {"model": "gpt-5", "input": "hi"}
    targets = [
        ("/v1/chat/completions", CHAT, {}),
        ("/v1/responses", reply, {}),
        ("/v1/responses", reply, {"Authorization": "Bearer " + token}),
        ("https://api.openai.com/v1/chat/completions", CHAT, {}),
        ("/codex/responses", reply, {}),
        ("https://chatgpt.com/backend-api/codex/responses", reply, {}),
        ("/v1/messages", MESSAGES, VERSION),
        ("https://api.anthropic.com/v1/messages", MESSAGES, VERSION),
        ("/v1/messages/count_tokens", MESSAGES, VERSION),
        ("/v1/messages/batches", MESSAGES, VERSION),
        ("/v1/models", None, {}),
    ]
    requests = []
    for index, (path, body, extra) in enumerate(targets):
        for carrier in ("x-goog-api-key", "Authorization", "x-api-key", "api-key", "query"):
            if carrier in extra:
                continue
            headers = dict(extra)
            url = path
            if carrier == "query":
                url = f"{path}?key={key}"
            else:
                headers[carrier] = "Bearer " + key if carrier == "Authorization" else key
            item: dict[str, Any] = {"label": f"{index}:{path}:{carrier}", "headers": headers}
            item["path"] = url
            if body is None:
                item["method"] = "GET"
            else:
                item["body"] = body
            requests.append(item)

    leaked = []
    for result in _run(tmp_path, _config(), requests):
        for sent in result["sent"]:
            address = sent["headers"].get("x-fake-original-url", "")
            if key in json.dumps(sent) and not address.startswith(
                "https://generativelanguage.googleapis.com/"
            ):
                leaked.append(result["label"])
    assert leaked == []


TO_ALPHA = {
    "path": "/v1/chat/completions",
    "body": CHAT,
    "headers": {"Host": "127.0.0.1:{A}"},
}
TO_BETA = {
    "path": "/v1/messages",
    "body": MESSAGES,
    "headers": {"Host": "127.0.0.1:{B}", **VERSION},
}


@pytest.mark.parametrize(
    ("status", "error"), [(500, "circuit_breaker_open"), (429, "rate_limit_circuit_open")]
)
def test_failures_of_one_provider_do_not_stop_another_on_the_same_host(
    tmp_path: Path, status: int, error: str
) -> None:
    failing = {"label": "alpha", **TO_ALPHA, "failing": {"alpha": status}}
    results = _run(
        tmp_path,
        _config("alpha", "beta"),
        [{"label": "before", **TO_BETA}, *[failing] * 6, {"label": "after", **TO_BETA}],
    )
    assert [r["status"] for r in results[1:-1]] == [status] * 5 + [503]
    _assert_custom(results[0], "beta")
    _assert_custom(results[-1], "beta")
    refused = json.loads(results[-2]["response"])["error"]
    # A colon, so that no hostname of a built-in provider can be the same.
    assert (refused["type"], refused["provider"]) == (error, "custom:acme_alpha")


def test_a_full_provider_does_not_stop_another_on_the_same_host(tmp_path: Path) -> None:
    """``alpha`` holds its only slot of the session while the other request runs."""
    held = ["alpha", TO_ALPHA]
    to_beta, to_alpha = _run(
        tmp_path,
        _config("alpha", "beta"),
        [
            {"label": "to_beta", **TO_BETA, "while_held": held},
            {"label": "to_alpha", **TO_ALPHA, "while_held": held},
        ],
        TOKENPAK_UPSTREAM_CONCURRENCY="1",
        TOKENPAK_UPSTREAM_ACQUIRE_TIMEOUT="1",
    )
    assert to_beta["status"] == 200, to_beta["response"]
    assert [s["upstream"] for s in to_beta["sent"]] == ["alpha", "beta"]
    # The slot of ``alpha`` was taken: a second request to it gets no place.
    assert to_alpha["status"] == 503
    assert json.loads(to_alpha["response"])["error"]["type"] == "upstream_concurrency_exhausted"
    assert [s["upstream"] for s in to_alpha["sent"]] == ["alpha"]


@pytest.mark.parametrize(
    "extra",
    [{"x-api-key": "gate-token-fixture"}, VERSION],
    ids=["x-api-key", "anthropic-version"],
)
def test_client_header_does_not_change_the_body_format(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    """A gateway token can be in any header. The path says which API is called."""
    chat = {**TO_ALPHA, "headers": {**TO_ALPHA["headers"], **extra}}
    reply = {
        **chat,
        "path": "/v1/responses",
        "body": {"model": "acme-model", "input": [{"role": "user", "content": "explain tracing"}]},
    }
    results = _run(
        tmp_path, _config("alpha"), [{"label": "chat", **chat}, {"label": "reply", **reply}]
    )
    for result, adapter in zip(results, ("openai-chat", "openai-responses")):
        assert result["status"] == 200, result["response"]
        assert result["adapters"] == [adapter]
        body = json.loads(result["sent"][0]["body"])
        assert "system" not in body
        assert "[VAULT-CTX]" in json.dumps(body)
    assert "[VAULT-CTX]" in json.loads(results[1]["sent"][0]["body"])["instructions"]


def test_model_name_and_query_do_not_change_the_body_format(tmp_path: Path) -> None:
    grok = {**CHAT, "model": "grok-4"}
    path = "/gateway/chat/completions?routing_key=blue"
    (result,) = _run(
        tmp_path,
        _config("alpha"),
        [
            {
                "label": "chat",
                "path": "http://127.0.0.1:{A}" + path,
                "body": grok,
                "headers": {"Host": "127.0.0.1:{A}", **VERSION},
            }
        ],
    )
    (sent,) = result["sent"]
    assert sent["path"] == path
    assert result["adapters"] == ["openai-chat"]
    body = json.loads(sent["body"])
    assert "system" not in body
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_other_paths_of_a_custom_provider_keep_their_vault_format(tmp_path: Path) -> None:
    """The results of v1.37.0: headers and body take part in the detection."""
    config = _config("beta") + ENTRIES["alpha"].replace("format: openai", "format: google")
    contents = {"contents": [{"role": "user", "parts": [{"text": "explain tracing"}]}]}
    note = {"role": "user", "content": "explain tracing"}
    google = {"x-goog-api-key": "gate-token-fixture"}
    cases = [
        ("{B}", "/gateway/messages", MESSAGES, VERSION, "system"),
        ("{B}", "/gateway/messages?routing_key=blue", MESSAGES, VERSION, "system"),
        ("{B}", "/gateway/messages", {**MESSAGES, "model": "grok-4"}, VERSION, "system"),
        ("{A}", "/gateway/gemini-2.5-pro:generateContent", contents, google, "systemInstruction"),
        (
            "{A}",
            "/gateway/models/m:streamGenerateContent/?alt=sse",
            contents,
            google,
            "systemInstruction",
        ),
        ("{B}", "/gateway/messages", MESSAGES, {}, None),
        ("{B}", "/v1/threads/t1/messages", note, {}, None),
    ]
    results = _run(
        tmp_path,
        config,
        [
            {
                "label": path,
                "path": f"http://127.0.0.1:{port}{path}",
                "body": body,
                "headers": {"Host": f"127.0.0.1:{port}", **headers},
            }
            for port, path, body, headers, _field in cases
        ],
    )
    for result, (_port, path, body, _headers, field) in zip(results, cases):
        assert result["status"] == 200, (path, result["response"])
        sent = json.loads(result["sent"][0]["body"])
        with_context = [name for name in sent if "[VAULT-CTX]" in json.dumps(sent[name])]
        assert with_context == ([field] if field else []), path
        for name in ("messages", "contents"):
            assert [m["role"] for m in sent.get(name, [])] == [
                m["role"] for m in body.get(name, [])
            ]


def test_names_that_differ_only_in_case_stay_apart_in_receipt_and_ledger(tmp_path: Path) -> None:
    config = _config("alpha", "beta").replace("acme_alpha", "Acme").replace("beta_gate", "acme")
    results = _run(tmp_path, config, [{"label": "A", **TO_ALPHA}, {"label": "B", **TO_BETA}])
    for result, upstream, name in zip(results, ("alpha", "beta"), ("custom-Acme", "custom-acme")):
        assert result["sent"][0]["upstream"] == upstream
        assert result["plan_provider"] == name
        assert result["row"]["provider_usage_provider"] == name
