# SPDX-License-Identifier: Apache-2.0
"""Direct SDK requests compared with the production HTTP proxy using synthetic transports."""

import argparse
import json
import subprocess
import sys

import httpx
import pytest

from tests.proxy.test_route_plan import _wait_for_receipt
from tokenpak.core import config_loader
from tokenpak.core.route_plan import Transform
from tokenpak.proxy.route_policy import build_route_plan

ANTHROPIC = "https://api.anthropic.com/v1/messages"
OPENAI = "https://api.openai.com/v1/chat/completions"
A = b'{"name":"alpha","input_schema": {"type":"object","properties": {"q":{"type":"string"}}}}'
Z = b'{"name":"zulu", "x-extra":1.00000,"input_schema":{"required":["b","a"],"type":"object"}}'
TOOLS = Z + b",\r\n " + A
ANTHROPIC_BODY = (
    b"""{
  "model":"claude-sonnet-4-5", "max_tokens":100, "stream":false,
  "system":[{"type":"text", "text":"stable context"}],
  "tools":[%s],
  "messages":[
    {"role":"user","content":"use the first tool"},
    {"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"zulu","input":{"b":2,"a":0}}]},
    {"role":"user","content":[
      {"type":"tool_result","tool_use_id":"call_1","content":"synthetic"},
      {"type":"document","source":{"type":"base64","media_type":"text/plain","data":"aGVsbG8="}},
      {"type":"image","source":{"type":"base64","media_type":"image/png","data":"aW1hZ2U="}}
    ]}
  ],
  "x-provider-option":{"amount":1.000000000000000000011,"escaped":"\\u0041"}
}\r\n"""
    % TOOLS
)
FIRST = b'{"type":"function","function":{"name":"z","strict":true,"parameters":{"type":"object"}}}'
SECOND = b'{"type":"function","function":{"name":"a","x-client":42}}'
OPENAI_BODY = b"""{
 "model":"gpt-4o", "messages":[
  {"role":"user","content":"Question"},
  {"role":"assistant","tool_calls":[{"id":"id1","type":"function","function":{"name":"z","arguments":"{}"}}]},
  {"role":"tool","tool_call_id":"id1","content":"result"}
 ], "tools":[%s, %s], "stream":true, "providerExtension":[3.1400, null]
}""" % (FIRST, SECOND)
MARKER = b',"cache_control":{"type":"ephemeral"}'
ANSWER = (
    b'{"id":"msg_test","type":"message","content":[],"usage":{"input_tokens":10,"output_tokens":1}}'
)
STREAM = (
    b'data: {"id":"chatcmpl-1","model":"gpt-4o","choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
    b'data: {"id":"chatcmpl-1","model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for name in (
        "SDK_TOOL_ORDERING",
        "SDK_CACHE_MARKERS",
        "STABLE_CACHE_CONTROL_AUTO",
        "CACHE_TTL",
        "CONFIG",
    ):
        monkeypatch.delenv("TOKENPAK_" + name, raising=False)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    home = tmp_path / "sdk"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    return home / "config.yaml"


def _proxy_roundtrip(proxy, url, original, expected, applied, *, headers=None):
    """A separate direct transport captures the unmodified reference bytes."""
    reference = []

    def respond(req):
        stream = url == OPENAI
        return httpx.Response(
            200,
            stream=httpx.ByteStream(STREAM if stream else ANSWER),
            headers={"Content-Type": "text/event-stream" if stream else "application/json"},
        )

    def direct(request):
        reference.append(request.read())
        return respond(request)

    with httpx.Client(transport=httpx.MockTransport(direct), trust_env=False) as client:
        baseline = client.post(url, content=original)
    proxy._intercept_hosts = {"api.anthropic.com", "api.openai.com"}
    proxy.answer = respond
    auth = (
        {"x-api-key": "synthetic"}
        if url == ANTHROPIC
        else {"Authorization": "Bearer sk-" + "synthetic"}
    )
    response = proxy.send(
        "POST", url, original, {"X-TokenPak-Session": "SDK-test", **auth, **(headers or {})}
    )
    assert response.status == 200
    assert reference == [original]
    assert [request.content for request in proxy.received] == [expected]
    assert response.body == baseline.content
    receipt = _wait_for_receipt(proxy)
    assert receipt.outcome == "forwarded"
    assert receipt.applied_transforms == applied
    assert set(applied) <= receipt.route_plan.allowed_transforms
    return receipt


@pytest.mark.parametrize(
    "tools,cache", [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("url", [ANTHROPIC, OPENAI])
def test_each_opt_in_changes_only_the_documented_fragments(
    recording_proxy, settings, monkeypatch, url, tools, cache
):
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", str(tools))
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", str(cache))
    original = ANTHROPIC_BODY if url == ANTHROPIC else OPENAI_BODY
    expected = original
    applied = []
    if tools:
        expected = (
            original.replace(TOOLS, A + b",\r\n " + Z)
            if url == ANTHROPIC
            else original.replace(FIRST + b", " + SECOND, SECOND + b", " + FIRST)
        )
        applied.append(Transform.TOOL_SCHEMA_NORMALIZE)
    if cache and url == ANTHROPIC:
        last = Z if tools else A
        expected = expected.replace(b'"stable context"}', b'"stable context"' + MARKER + b"}")
        expected = expected.replace(last, last[:-1] + MARKER + b"}")
        applied.append(Transform.CACHE_MARKERS)
    receipt = _proxy_roundtrip(recording_proxy, url, original, expected, tuple(applied))
    assert receipt.route_plan.permits(Transform.TOOL_SCHEMA_NORMALIZE) is tools
    assert receipt.route_plan.permits(Transform.CACHE_MARKERS) is cache
    assert receipt.route_plan.permits(Transform.DLP_REDACT)
    assert receipt.route_plan.permits(Transform.TPK_DIRECTIVE_STRIP)


def test_client_cache_boundaries_pin_tool_order_and_survive_both_opt_ins(
    recording_proxy, settings, monkeypatch
):
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "1")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "1")
    marker = b',"cache_control":{"type":"ephemeral","ttl":"1h"}'
    original = ANTHROPIC_BODY.replace(Z, Z[:-1] + marker + b"}")
    _proxy_roundtrip(recording_proxy, ANTHROPIC, original, original, ())


def test_byte_preserved_route_cannot_be_overridden_by_sdk_flags(
    recording_proxy, settings, monkeypatch
):
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "1")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "1")
    receipt = _proxy_roundtrip(
        recording_proxy,
        ANTHROPIC,
        ANTHROPIC_BODY,
        ANTHROPIC_BODY,
        (),
        headers={"X-Claude-Code-Session-Id": "fixture", "X-TokenPak-Client": "sdk"},
    )
    assert receipt.route_plan.is_byte_exact


def _plan():
    return build_route_plan(
        route="tokenpak", provider="anthropic", target_url=ANTHROPIC, headers={}
    )


@pytest.mark.parametrize("command", ["setup", "init", "defaults"])
def test_first_profile_settings_reach_the_runtime_sdk_route(
    recording_proxy, settings, command, monkeypatch
):
    from tokenpak import _cli_core

    if command == "setup":
        assert (
            _cli_core.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=19097)) == 0
        )
    elif command == "init":
        import click

        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic")
        monkeypatch.setattr(click, "prompt", lambda *a, **kw: kw["default"])
        assert _cli_core.cmd_init(argparse.Namespace()) == 0
    else:
        assert config_loader.write_default_config() == (settings, True)
    # A newly started worker reads this file through the normal loader.
    monkeypatch.setattr(config_loader, "_config", None)
    assert config_loader.config_read_path() == settings
    features = config_loader.load_config()["features"]
    assert features["sdk_tool_ordering"] is features["sdk_cache_markers"] is False
    receipt = _proxy_roundtrip(
        recording_proxy,
        ANTHROPIC,
        ANTHROPIC_BODY,
        ANTHROPIC_BODY,
        (),
        headers={"X-TokenPak-Client": "claude-code"},
    )
    assert receipt.route_plan.allowed_transforms == _plan().allowed_transforms
    assert not receipt.route_plan.permits(Transform.TOOL_SCHEMA_NORMALIZE)
    assert not receipt.route_plan.permits(Transform.CACHE_MARKERS)


@pytest.mark.parametrize(
    "legacy", [None, "profile: balanced\n", "features:\n  stable_cache_control_auto: false\n"]
)
def test_unconfigured_and_existing_legacy_profiles_do_not_get_silently_migrated(settings, legacy):
    if legacy is not None:
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(legacy)
    plan = _plan()
    assert plan.permits(Transform.TOOL_SCHEMA_NORMALIZE)
    assert plan.permits(Transform.CACHE_MARKERS) is (legacy is None or "false" not in legacy)
    if legacy is None:
        assert not settings.exists()
    else:
        assert settings.read_text() == legacy


@pytest.mark.parametrize(
    "stored",
    [
        {},
        {"stable_cache_control_auto": False},
        {"stable_cache_control_auto": True},
        {"sdk_tool_ordering": True, "sdk_cache_markers": False},
        {"sdk_tool_ordering": False, "sdk_cache_markers": True},
    ],
)
def test_reconfigure_retains_sdk_decisions_and_absences(settings, stored):
    from tokenpak import _cli_core

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"profile": "minimal", "features": stored}))
    assert _cli_core.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=19098)) == 0
    assert config_loader.read_file(settings).get("features", {}) == stored


@pytest.mark.parametrize("damaged", [b"features: [", b"- a\n- b\n", b"\xff\xfe\x00"])
def test_setup_replaces_a_damaged_file_and_keeps_a_copy(settings, damaged):
    """Setup is how a user recovers from a settings file that cannot be read."""
    from tokenpak import _cli_core

    settings.parent.mkdir(exist_ok=True)
    settings.write_bytes(damaged)
    assert _cli_core.cmd_setup(argparse.Namespace(profile="balanced", yes=True, port=19098)) == 0
    features = config_loader.read_file(settings)["features"]
    assert features == {
        "sdk_policy_version": 2,
        "sdk_tool_ordering": False,
        "sdk_cache_markers": False,
    }
    copies = [path for path in settings.parent.iterdir() if path != settings and path.is_file()]
    assert damaged in [path.read_bytes() for path in copies]


@pytest.mark.parametrize(
    "body",
    [b"bad", b"{}", b'{"tools":[{"name":"z"},{"name":"a"}],"tools":[]}', b'{"tools":[{},null]}'],
)
def test_tool_ordering_does_not_guess_ambiguous_or_unknown_names(body):
    from tokenpak.proxy import _sdk_transforms

    assert _sdk_transforms.order_tools(body) == body


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("control", ["dlp", "guard"])
def test_mandatory_checks_apply_with_and_without_sdk_transformations(
    recording_proxy, settings, monkeypatch, enabled, control
):
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", str(enabled))
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", str(enabled))
    body = ANTHROPIC_BODY
    if control == "dlp":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        body = body.replace(b"use the first tool", b"AKIA" + b"IOSFODNN7EXAMPLE")
    else:
        monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
        monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.0001")
        monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(settings.parent / "guard.db"))
    recording_proxy._intercept_hosts = {"api.anthropic.com"}
    result = recording_proxy.send(
        "POST", ANTHROPIC, body, {"x-api-key": "synthetic", "X-TokenPak-Session": "control"}
    )
    assert recording_proxy.received == []
    assert result.status == (403 if control == "dlp" else 402)
    assert json.loads(result.body)["error"]["type"] == (
        "dlp_block" if control == "dlp" else "tokenpak_spend_guard_hard_blocked"
    )


def test_cli_opt_in_and_env_override_are_independent(recording_proxy, settings, monkeypatch):
    from tokenpak import _cli_core

    assert config_loader.write_default_config() == (settings, True)
    assert (
        _cli_core.cmd_config_set(argparse.Namespace(key="features.sdk_tool_ordering", value="true"))
        == 0
    )
    monkeypatch.setattr(config_loader, "_config", None)
    assert config_loader.load_config()["features"]["sdk_tool_ordering"] is True
    expected = ANTHROPIC_BODY.replace(TOOLS, A + b",\r\n " + Z)
    _proxy_roundtrip(
        recording_proxy, ANTHROPIC, ANTHROPIC_BODY, expected, (Transform.TOOL_SCHEMA_NORMALIZE,)
    )
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "false")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
    assert not _plan().permits(Transform.TOOL_SCHEMA_NORMALIZE)
    assert _plan().permits(Transform.CACHE_MARKERS)
    assert config_loader.read_file(settings)["features"]["sdk_cache_markers"] is False


def test_published_safe_preset_does_not_opt_new_profiles_in(settings, monkeypatch):
    from tokenpak.proxy import config

    assert config_loader.write_default_config() == (settings, True)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_STABLE_CACHE_CONTROL_AUTO", "true")
    monkeypatch.setattr(config, "_published_settings", {"TOKENPAK_STABLE_CACHE_CONTROL_AUTO"})
    assert not _plan().permits(Transform.CACHE_MARKERS)
    monkeypatch.setattr(config, "_published_settings", set())
    assert _plan().permits(Transform.CACHE_MARKERS)


def test_existing_profile_preserves_legacy_executor_on_the_wire(recording_proxy, settings):
    from tokenpak.proxy.prompt_builder import apply_stable_cache_control
    from tokenpak.proxy.tool_schema_registry import ToolSchemaRegistry

    settings.parent.mkdir(exist_ok=True)
    settings.write_text("profile: balanced\n")
    # The registry leaves a body with a number that it cannot write back.
    body = ANTHROPIC_BODY.replace(b"1.000000000000000000011", b"1.5").replace(b"1.00000", b"1.0")
    normalized, _ = ToolSchemaRegistry().normalize_request(body)
    assert normalized != body
    expected = apply_stable_cache_control(normalized)
    _proxy_roundtrip(
        recording_proxy,
        ANTHROPIC,
        body,
        expected,
        (Transform.TOOL_SCHEMA_NORMALIZE, Transform.CACHE_MARKERS),
    )
    assert settings.read_text() == "profile: balanced\n"


def _with_number(number: bytes) -> bytes:
    return (
        b'{"model":"claude-sonnet-4-5","max_tokens":10,"temperature":%s,'
        b'"system":"stable context","messages":[{"role":"user","content":"hi"}]}' % number
    )


@pytest.mark.parametrize("profile", [None, "profile: balanced\n"])
@pytest.mark.parametrize(
    "number",
    [b"1e400", b"0.12345678901234567890", b"9007199254740993.0", b"1e-400"]
    + [b"1e5", b"1e0", b"0.70", b"1.0E-5", b"1e-7", b"-0", b"NaN"],
)
def test_a_number_that_would_change_stops_the_older_cache_markers(
    recording_proxy, settings, number, profile
):
    if profile:
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(profile)
    body = _with_number(number)
    _proxy_roundtrip(recording_proxy, ANTHROPIC, body, body, ())


@pytest.mark.parametrize("number", [b"0", b"-1", b"1.0", b"0.7", b"-0.0", b"1e-07", b"9" * 30])
def test_a_number_that_stays_the_same_keeps_the_older_cache_markers(
    recording_proxy, settings, number
):
    mark = '"cache_control": {"type": "ephemeral"}'
    expected = (
        '{"model": "claude-sonnet-4-5", "max_tokens": 10, "temperature": %s, '
        '"system": [{"type": "text", "text": "stable context", %s}], "messages": '
        '[{"role": "user", "content": [{"type": "text", "text": "hi", %s}]}]}'
        % (number.decode(), mark, mark)
    ).encode()
    _proxy_roundtrip(
        recording_proxy, ANTHROPIC, _with_number(number), expected, (Transform.CACHE_MARKERS,)
    )


@pytest.mark.parametrize(
    "system,question,tools",
    [
        (r"\ud800", "hi", ""),
        ("stable context", r"hi \udfff", ""),
        (r"\udc00\ud83d", "hi", ""),
        ("stable context", "hi", r'"tools":[{"name":"a","description":"\ud800"}],'),
    ],
)
def test_text_without_a_utf8_form_goes_on_without_cache_markers(
    recording_proxy, settings, monkeypatch, capsys, system, question, tools
):
    """Half of a surrogate pair. What the compression saved stays, and nothing counts as a fault."""
    from tokenpak.proxy import degradation, prompt_builder

    monkeypatch.setattr(degradation, "_tracker", degradation.DegradationTracker())
    stats = prompt_builder.PromptCacheStats()
    monkeypatch.setattr(prompt_builder, "_stats", stats)
    sent = (
        '{"model":"claude-sonnet-4-5","max_tokens":10,"system":"%s",%s'
        '"messages":[{"role":"user","content":"%s"}]}' % (system, tools, question)
    ).encode()
    recording_proxy.request_hook = lambda body, model, trace: (body.replace(b"  ", b""), 5, 9, 0)
    original = sent.replace(b'"max_tokens"', b'  "max_tokens"')
    _proxy_roundtrip(recording_proxy, ANTHROPIC, original, sent, (Transform.CAPSULE,))
    assert "Compression failed" not in capsys.readouterr().out
    assert not degradation.get_degradation_tracker().is_degraded()
    # The body has no marker, so none is counted.
    assert set(stats.breakpoint_applied.values()) == {0}
    assert sum(stats.breakpoint_skipped.values()) >= 4


@pytest.mark.parametrize("enabled", [False, True])
def test_standalone_hooks_honor_the_same_profile(settings, monkeypatch, enabled):
    from tokenpak.proxy import capsule_integration
    from tokenpak.proxy.pipeline import stage_cache_control, stage_ttl_hotfix
    from tokenpak.proxy.request import ROUTE_SDK, ProxyRequest
    from tokenpak.proxy.route_policy import get_policy

    monkeypatch.setattr(capsule_integration, "_CAPSULE_BUILDER_ENABLED", False)
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", str(enabled))
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", str(enabled))
    body, *_ = capsule_integration.capsule_request_hook(ANTHROPIC_BODY, "claude-sonnet-4-5")
    ordered = ANTHROPIC_BODY.replace(TOOLS, A + b",\r\n " + Z)
    assert body == (ordered if enabled else ANTHROPIC_BODY)
    policy = get_policy(ROUTE_SDK)
    req = ProxyRequest(method="POST", url=ANTHROPIC, headers={}, body=body)
    req, details = stage_cache_control(req, policy)
    assert bool(details.details.get("applied")) is enabled
    assert req.body.count(MARKER) == (2 if enabled else 0)
    with_markers = ANTHROPIC_BODY.replace(Z, Z[:-1] + MARKER + b"}").replace(
        A, A[:-1] + b',"cache_control":{"type":"ephemeral","ttl":"1h"}}'
    )
    req.body = with_markers
    req, _ = stage_cache_control(req, policy)
    req, _ = stage_ttl_hotfix(req, policy)
    assert req.body == with_markers


def test_tool_ordering_is_idempotent_and_a_noop_has_no_receipt_entry(
    recording_proxy, settings, monkeypatch
):
    from tokenpak.proxy import _sdk_transforms

    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "yes")
    already = ANTHROPIC_BODY.replace(TOOLS, A + b",\r\n " + Z)

    assert _sdk_transforms.order_tools(already) == already
    receipt = _proxy_roundtrip(recording_proxy, ANTHROPIC, already, already, ())
    assert receipt.route_plan.permits(Transform.TOOL_SCHEMA_NORMALIZE)
    assert not receipt.route_plan.permits(Transform.CACHE_MARKERS)


def test_string_system_marker_preserves_escaping_and_wire_numbers():
    from tokenpak.proxy import _sdk_transforms

    original = rb'{"system":"a\u0042c","messages":[],"custom":[1.0000000000000000001]}'
    expected = rb'{"system":[{"type":"text","text":"a\u0042c","cache_control":{"type":"ephemeral"}}],"messages":[],"custom":[1.0000000000000000001]}'
    assert _sdk_transforms.mark_cache(original) == expected
    assert _sdk_transforms.mark_cache(expected) == expected


def test_unreadable_profile_cannot_enable_sdk_edits(settings):
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("features: [")
    plan = _plan()
    assert not plan.permits(Transform.CACHE_MARKERS)
    assert not plan.permits(Transform.TOOL_SCHEMA_NORMALIZE)
    assert plan.permits(Transform.DLP_REDACT)


@pytest.mark.parametrize(
    "command",
    [
        ("setup", "--profile", "balanced", "--port", "19029", "--yes"),
        ("config", "init"),
        ("home", "init"),
    ],
)
def test_cli_profile_is_read_by_a_separate_worker(settings, command):
    """Read the file after a true process restart, with no config injected in the worker."""
    subprocess.run(
        [sys.executable, "-B", "-m", "tokenpak", *command],
        check=True,
        capture_output=True,
        timeout=30,
    )
    worker = """
import sys
from pathlib import Path
from tokenpak.core.config_loader import config_read_path
from tokenpak.core.route_plan import Transform
from tokenpak.proxy.server import build_route_plan, _classify_route

assert config_read_path().resolve() == Path(sys.argv[1]).resolve()
plan = build_route_plan(route=_classify_route("/v1/messages", {}), provider="anthropic",
                        target_url="https://api.anthropic.com/v1/messages", headers={})
assert not plan.permits(Transform.TOOL_SCHEMA_NORMALIZE)
assert not plan.permits(Transform.CACHE_MARKERS)
assert plan.permits(Transform.DLP_REDACT)
"""
    subprocess.run([sys.executable, "-B", "-c", worker, str(settings)], check=True, timeout=30)


def test_legacy_filename_with_an_explicit_choice_survives_setup(settings):
    from tokenpak import _cli_core

    settings.parent.mkdir(exist_ok=True)
    old = settings.with_suffix(".json")
    old.write_text('{"features":{"stable_cache_control_auto":false}}')
    assert _cli_core.cmd_setup(argparse.Namespace(profile="minimal", yes=True, port=19099)) == 0
    assert config_loader.read_file(settings)["features"] == {"stable_cache_control_auto": False}


@pytest.mark.parametrize("location", ["system", "tool", "message"])
@pytest.mark.parametrize("mode", ["legacy", "legacy_cache_only", "opt_in"])
def test_conflict_safe_marker_rule_never_injects_when_caller_supplies_cache_control(
    recording_proxy, settings, monkeypatch, mode, location
):
    """Never inject cache_control if caller already supplied any cache_control."""
    if mode == "legacy":
        settings.parent.mkdir(exist_ok=True)
        settings.write_text("profile: balanced\n")
        base = ANTHROPIC_BODY
    elif mode == "legacy_cache_only":
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(
            "features:\n  sdk_tool_ordering: false\n  stable_cache_control_auto: true\n"
        )
        base = ANTHROPIC_BODY
    else:
        monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "false")
        monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
        base = ANTHROPIC_BODY

    caller_marker = b',"cache_control":{"type":"ephemeral","ttl":"1h"}'
    if location == "system":
        body = base.replace(b'"stable context"}', b'"stable context"' + caller_marker + b"}")
    elif location == "tool":
        body = base.replace(A, A[:-1] + caller_marker + b"}")
    else:
        body = base.replace(
            b'{"role":"user","content":"use the first tool"}',
            b'{"role":"user","content":[{"type":"text","text":"use the first tool"'
            + caller_marker
            + b"}]}",
        )

    if mode == "legacy":
        recording_proxy._intercept_hosts = {"api.anthropic.com"}
        recording_proxy.answer = lambda _req: httpx.Response(
            200,
            stream=httpx.ByteStream(ANSWER),
            headers={"Content-Type": "application/json"},
        )
        resp = recording_proxy.send(
            "POST",
            ANTHROPIC,
            body,
            {"X-TokenPak-Session": "SDK-test", "x-api-key": "synthetic"},
        )
        assert resp.status == 200
        receipt = _wait_for_receipt(recording_proxy)
        assert Transform.CACHE_MARKERS not in receipt.applied_transforms
        parsed = json.loads(recording_proxy.received[0].content)
        assert json.dumps(parsed).count("cache_control") == 1
        assert '"ttl": "1h"' in json.dumps(parsed)
    else:
        receipt = _proxy_roundtrip(recording_proxy, ANTHROPIC, body, body, ())
        assert Transform.CACHE_MARKERS not in receipt.applied_transforms
        parsed = json.loads(recording_proxy.received[0].content)
        assert json.dumps(parsed).count("cache_control") == 1
        assert '"ttl": "1h"' in json.dumps(parsed)


def test_apply_stable_cache_control_preserves_caller_markers_byte_for_byte():
    from tokenpak.proxy.prompt_builder import apply_stable_cache_control

    body = (
        b'{\n  "model": "claude-sonnet-4-5",\n'
        b'  "system": [{"type": "text", "text": "sys"}],\n'
        b'  "messages": [{"role": "user", "content": '
        b'[{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]\n}'
    )
    assert apply_stable_cache_control(body) == body


def test_versioned_config_marker_and_legacy_profile_notice(settings, monkeypatch):
    from tokenpak.proxy import _sdk_transforms

    # Legacy unmigrated profile -> legacy notice shown, defaults remain legacy (None)
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("profile: balanced\n")
    monkeypatch.setattr(config_loader, "_config", None)
    notice = _sdk_transforms.legacy_profile_notice()
    assert notice is not None
    assert "2027-01-12" in notice
    assert "sdk_tool_ordering" in notice or "sdk.tool_ordering" in notice

    # Versioned config marker alone keeps both SDK transforms off even if individual keys omitted
    settings.write_text("features:\n  sdk_policy_version: 2\n")
    monkeypatch.setattr(config_loader, "_config", None)
    policy = _sdk_transforms.configured("tokenpak")
    assert policy.tool_ordering is False
    assert policy.cache_markers is False
    assert _sdk_transforms.legacy_profile_notice() is None

    # Fresh initialized profile writes versioned config marker
    settings.unlink()
    assert config_loader.write_default_config() == (settings, True)
    monkeypatch.setattr(config_loader, "_config", None)
    loaded = config_loader.read_file(settings)
    assert loaded["features"]["sdk_policy_version"] == _sdk_transforms.SDK_POLICY_VERSION
    assert loaded["features"]["sdk_tool_ordering"] is False
    assert loaded["features"]["sdk_cache_markers"] is False
    assert _sdk_transforms.legacy_profile_notice() is None


def test_nested_sdk_section_controls_are_independent(settings, monkeypatch):
    from tokenpak.proxy import _sdk_transforms

    settings.parent.mkdir(exist_ok=True)
    settings.write_text("sdk:\n  tool_ordering: true\n  cache_markers: false\n")
    monkeypatch.setattr(config_loader, "_config", None)
    policy = _sdk_transforms.configured("tokenpak")
    assert policy.tool_ordering is True
    assert policy.cache_markers is False
    assert _sdk_transforms.legacy_profile_notice() is None


def test_outbound_wire_byte_fidelity_and_receipt_transform_counts_without_payload(
    recording_proxy, settings, monkeypatch
):
    canary = b"RAW_PAYLOAD_CANARY_DO_NOT_LEAK_9481"
    raw_body = ANTHROPIC_BODY.replace(b"use the first tool", canary)

    # Disabled: wire bytes are byte-for-byte identical (whitespace/CRLF/key-order/floats/escapes)
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "false")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "false")
    receipt_off = _proxy_roundtrip(recording_proxy, ANTHROPIC, raw_body, raw_body, ())
    d_off = receipt_off.to_dict()
    assert d_off["applied_transforms"] == []
    assert receipt_off.applied_transform_counts() == {}
    assert len(receipt_off.applied_transforms) == 0
    assert canary.decode() not in json.dumps(d_off)

    # Enabled: transforms recorded by name and count, never raw payload content
    recording_proxy.received.clear()
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "true")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
    expected = raw_body.replace(TOOLS, A + b",\r\n " + Z)
    expected = expected.replace(b'"stable context"}', b'"stable context"' + MARKER + b"}")
    expected = expected.replace(Z, Z[:-1] + MARKER + b"}")
    receipt_on = _proxy_roundtrip(
        recording_proxy,
        ANTHROPIC,
        raw_body,
        expected,
        (Transform.TOOL_SCHEMA_NORMALIZE, Transform.CACHE_MARKERS),
    )
    d_on = receipt_on.to_dict()
    assert d_on["applied_transforms"] == ["tool_schema_normalize", "cache_markers"]
    assert receipt_on.applied_transform_counts() == {
        "tool_schema_normalize": 1,
        "cache_markers": 1,
    }
    assert len(receipt_on.applied_transforms) == 2
    assert canary.decode() not in json.dumps(d_on)


def test_async_and_capsule_paths_respect_route_and_byte_preservation(settings, monkeypatch):
    """DR-2 B1: async pipeline and capsule hook never apply SDK transforms to byte-exact or non-SDK routes."""
    from types import SimpleNamespace

    from tokenpak.proxy import capsule_integration, server_async
    from tokenpak.proxy.passthrough import _classify_route
    from tokenpak.proxy.route_policy import is_byte_exact_request

    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "true")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")

    ps = SimpleNamespace(
        request_hook=capsule_integration.get_capsule_request_hook(),
        compilation_mode="hybrid",
    )

    # 1. Claude Code, Anthropic OAuth subscription, and transparent mode stay byte-identical
    for case_name, headers, comp_mode in (
        ("claude-code", {"X-Claude-Code-Session-Id": "cc-123"}, "hybrid"),
        (
            "anthropic-oauth",
            {"Authorization": "Bearer sk-ant-oat01-subscription-token"},
            "hybrid",
        ),
        ("transparent", {"X-Api-Key": "sk-ant-api03-test"}, "transparent"),
    ):
        route = _classify_route("/v1/messages", headers)
        byte_exact = is_byte_exact_request(
            route=route,
            headers=headers,
            target_url=ANTHROPIC,
            compilation_mode=comp_mode,
            should_intercept_host=True,
        )
        assert byte_exact is True, case_name
        out, *_ = server_async._run_pipeline_sync(
            ps, ANTHROPIC_BODY, "claude-sonnet-4-6", None, ANTHROPIC, route=route, byte_exact=True
        )
        assert out == ANTHROPIC_BODY, case_name

    # 2. Regular SDK route (not byte-exact) DOES apply SDK opt-ins through async path
    out_sdk, *_ = server_async._run_pipeline_sync(
        ps, ANTHROPIC_BODY, "claude-sonnet-4-6", None, ANTHROPIC, route="tokenpak", byte_exact=False
    )
    assert out_sdk != ANTHROPIC_BODY
    assert b'"cache_control":{"type":"ephemeral"}' in out_sdk

    # 3. Capsule hook with _BYTE_EXACT_REQUEST=True skips tool normalization even when SDK flags are on
    tok_exact = capsule_integration._BYTE_EXACT_REQUEST.set(True)
    tok_route = capsule_integration._ACTIVE_ROUTE.set("tokenpak")
    try:
        hook_out, *_ = capsule_integration.capsule_request_hook(ANTHROPIC_BODY, "claude-sonnet-4-6")
        assert hook_out == ANTHROPIC_BODY
    finally:
        capsule_integration._ACTIVE_ROUTE.reset(tok_route)
        capsule_integration._BYTE_EXACT_REQUEST.reset(tok_exact)

    # 4. Capsule hook on non-SDK route ("openclaw") is NOT hijacked by sdk_tool_ordering=true
    tok_route2 = capsule_integration._ACTIVE_ROUTE.set("openclaw")
    try:
        called = []
        monkeypatch.setattr(
            "tokenpak.proxy._sdk_transforms.order_tools",
            lambda b: (called.append(True), b)[1],
        )
        capsule_integration.capsule_request_hook(ANTHROPIC_BODY, "claude-sonnet-4-6")
        assert called == []
    finally:
        capsule_integration._ACTIVE_ROUTE.reset(tok_route2)


def test_reconfiguration_preserves_sdk_alias_and_deep_merges_features(settings, monkeypatch):
    """DR-2 B2: re-running setup/init preserves sdk.* aliases and non-SDK features without reverting to legacy."""
    from types import SimpleNamespace

    from tokenpak import _cli_core as cli
    from tokenpak.proxy import _sdk_transforms

    settings.parent.mkdir(exist_ok=True)

    # Case 1: alias-only sdk.* profile
    settings.write_text(
        "sdk:\n  policy_version: 2\n  tool_ordering: false\n  cache_markers: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    assert cli.cmd_setup(SimpleNamespace(profile="balanced", port=8766, yes=True, start=False)) == 0
    monkeypatch.setattr(config_loader, "_config", None)
    reloaded = config_loader.read_file(settings)
    assert reloaded["sdk"] == {
        "policy_version": 2,
        "tool_ordering": False,
        "cache_markers": False,
    }
    assert _sdk_transforms.is_legacy_profile() is False
    pol = _sdk_transforms.configured("tokenpak")
    assert pol.tool_ordering is False and pol.cache_markers is False

    # Case 2: mixed features.* (including non-SDK keys) + sdk.*
    settings.write_text(
        "features:\n"
        "  capsule_builder: true\n"
        "  vault_injection: true\n"
        "  sdk_tool_ordering: false\n"
        "sdk:\n"
        "  cache_markers: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    preserved_feat, preserved_sdk = cli._preserved_profile_sections(settings)
    assert preserved_feat["capsule_builder"] is True
    assert preserved_feat["vault_injection"] is True
    assert preserved_feat["sdk_tool_ordering"] is False
    assert preserved_sdk == {"cache_markers": True}

    assert cli.cmd_setup(SimpleNamespace(profile="balanced", port=8766, yes=True, start=False)) == 0
    monkeypatch.setattr(config_loader, "_config", None)
    reloaded2 = config_loader.read_file(settings)
    assert reloaded2["features"]["capsule_builder"] is True
    assert reloaded2["features"]["vault_injection"] is True
    assert reloaded2["features"]["sdk_tool_ordering"] is False
    assert reloaded2["sdk"] == {"cache_markers": True}


def test_route_policy_sdk_markers_has_no_hidden_side_effects_and_pipeline_tracks_bytes(
    settings, monkeypatch
):
    """DR-2 B3 & N2: get_policy(ROUTE_SDK) changes only cache_control; stage_cache_control tracks actual byte changes."""
    from tokenpak.proxy import pipeline, route_policy

    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
    pol = route_policy.get_policy(route_policy.ROUTE_SDK)
    assert pol["cache_control"] == "sdk_markers"
    assert "stable_cache_stamps" not in pol
    assert "cache_cap" not in pol

    # stage_cache_control runs mark_cache cleanly for sdk_markers policy
    req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={},
        body=ANTHROPIC_BODY,
    )
    out_req, stage = pipeline.stage_cache_control(req, pol)
    assert stage.skipped is False
    assert stage.details["applied"] is True
    assert out_req.body != ANTHROPIC_BODY

    # Legacy branch reports applied=False when caller cache_control prevents mutation
    caller_marked = ANTHROPIC_BODY.replace(
        b'"stable context"}', b'"stable context","cache_control":{"type":"ephemeral"}}'
    )
    req_legacy = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={},
        body=caller_marked,
    )
    out_legacy, stage_legacy = pipeline.stage_cache_control(
        req_legacy, dict(route_policy._SDK_POLICY)
    )
    assert out_legacy.body == caller_marked
    assert stage_legacy.details["applied"] is False


def test_legacy_registry_and_prompt_builder_preserve_caller_cache_control_and_reject_dupes():
    """DR-2 C3 & obs 2: legacy registry never reorders tools carrying cache_control; duplicate keys stay untouched."""
    from tokenpak.proxy.prompt_builder import apply_deterministic_cache_breakpoints
    from tokenpak.proxy.tool_schema_registry import ToolSchemaRegistry

    # Tool with caller cache_control must NOT be reordered by legacy ToolSchemaRegistry
    body_marked_tools = (
        b'{"model":"claude-sonnet-4-6","tools":['
        b'{"name":"z_tool","input_schema":{"type":"object"}},'
        b'{"name":"a_tool","input_schema":{"type":"object"},"cache_control":{"type":"ephemeral"}}'
        b'],"messages":[{"role":"user","content":"hi"}]}'
    )
    reg = ToolSchemaRegistry()
    out, changed = reg.normalize_request(body_marked_tools)
    assert out == body_marked_tools
    assert changed is False

    # Duplicate-key payload hiding cache_control in first key must stay byte-identical
    dup_body = (
        b'{"model":"claude-sonnet-4-6",'
        b'"system":[{"type":"text","text":"s","cache_control":{"type":"ephemeral"}}],'
        b'"system":"plain","messages":[{"role":"user","content":"hi"}]}'
    )
    assert apply_deterministic_cache_breakpoints(dup_body) == dup_body


def test_preset_published_sdk_env_vars_do_not_override_saved_profile(settings, monkeypatch):
    """DR-2 C2: setting_origin == 'env' prevents preset-published env vars from acting as user overrides."""
    from tokenpak.proxy import _sdk_transforms
    from tokenpak.proxy import config as proxy_cfg

    settings.parent.mkdir(exist_ok=True)
    settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "false")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "false")
    monkeypatch.setattr(
        proxy_cfg,
        "_published_settings",
        {"TOKENPAK_SDK_TOOL_ORDERING", "TOKENPAK_SDK_CACHE_MARKERS"},
    )
    # Because those env vars came from a published preset, NOT user env, legacy profile remains intact
    assert _sdk_transforms.is_legacy_profile() is True
    pol = _sdk_transforms.configured("tokenpak")
    assert pol.tool_ordering is None
    assert pol.cache_markers is None


def test_asgi_forward_request_preserves_bytes_for_claude_code_oauth_and_transparent(
    settings, monkeypatch
):
    """DR-2 R2 Claude B1: real ASGI _forward_request preserves exact bytes for lowercase
    x-claude-code-session-id, lowercase OAuth authorization, and transparent mode under
    BOTH opt-in SDK flags ON and legacy unmigrated profiles."""
    import asyncio

    import httpx

    from tokenpak.proxy import capsule_integration, server_async
    from tokenpak.proxy.server import ProxyServer

    captured: list[bytes] = []

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        captured.append(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_asgi",
                "type": "message",
                "content": [],
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_upstream))
    monkeypatch.setattr(server_async, "_client", lambda: mock_client)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setattr(capsule_integration, "_CAPSULE_BUILDER_ENABLED", False)

    async def _run() -> None:
        for mode_label, setup_env in (
            (
                "sdk-on",
                {"TOKENPAK_SDK_TOOL_ORDERING": "true", "TOKENPAK_SDK_CACHE_MARKERS": "true"},
            ),
            ("legacy", {}),
        ):
            for k in ("TOKENPAK_SDK_TOOL_ORDERING", "TOKENPAK_SDK_CACHE_MARKERS"):
                monkeypatch.delenv(k, raising=False)
            for k, v in setup_env.items():
                monkeypatch.setenv(k, v)
            monkeypatch.setattr(config_loader, "_config", None)

            for case_label, hdrs, comp_mode in (
                (
                    "claude-code-lower",
                    {
                        "x-claude-code-session-id": "cc-lower-1",
                        "x-api-key": "sk-ant-api03-test",
                        "content-type": "application/json",
                    },
                    "hybrid",
                ),
                (
                    "anthropic-oauth-lower",
                    {
                        "authorization": "Bearer sk-ant-oat01-subscription-lower",
                        "content-type": "application/json",
                    },
                    "hybrid",
                ),
                (
                    "transparent",
                    {
                        "x-api-key": "sk-ant-api03-test",
                        "content-type": "application/json",
                    },
                    "transparent",
                ),
            ):
                captured.clear()
                ps = ProxyServer(
                    host="127.0.0.1",
                    port=0,
                    compilation_mode=comp_mode,
                    request_hook=capsule_integration.get_capsule_request_hook(),
                    intercept_hosts={"api.anthropic.com"},
                )
                app = server_async.create_async_app(ps)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    resp = await client.post(
                        "/v1/messages",
                        headers=hdrs,
                        content=ANTHROPIC_BODY,
                    )
                assert resp.status_code == 200, f"{mode_label}/{case_label}: {resp.text}"
                assert len(captured) == 1
                assert captured[0] == ANTHROPIC_BODY, f"{mode_label}/{case_label}"
        await mock_client.aclose()

    asyncio.run(_run())


def test_codex_oauth_subscription_remains_byte_exact_when_sdk_tool_ordering_enabled(
    recording_proxy, settings, monkeypatch
):
    """DR-2 R2 Codex B1: Codex OAuth subscription traffic is byte-exact even when SDK tool ordering is ON."""
    from tokenpak.proxy.route_policy import build_route_plan, is_byte_exact_request

    monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "true")
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")

    codex_url = "https://chatgpt.com/backend-api/codex/responses"
    codex_headers = {
        "Authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.synthetic-codex-oauth.sig",
        "ChatGPT-Account-Id": "acct_synthetic_01",
    }
    assert (
        is_byte_exact_request(
            route="tokenpak",
            headers=codex_headers,
            target_url=codex_url,
            compilation_mode="hybrid",
            should_intercept_host=True,
        )
        is True
    )
    plan = build_route_plan(
        route="tokenpak",
        provider="openai-codex",
        target_url=codex_url,
        headers=codex_headers,
        compilation_mode="hybrid",
    )
    assert plan.is_byte_exact is True
    assert "oauth_subscription" in plan.policy_reason

    codex_body = (
        b'{\n  "model": "gpt-5.4",\n'
        b'  "tools": [{"type":"function","name":"z_tool"},{"type":"function","name":"a_tool"}],\n'
        b'  "input": [{"role":"user","content":"hi"}]\n}\r\n'
    )
    recording_proxy.answer = lambda _req: httpx.Response(
        200,
        stream=httpx.ByteStream(ANSWER),
        headers={"Content-Type": "application/json"},
    )
    response = recording_proxy.send(
        "POST",
        "/codex/responses",
        codex_body,
        {"X-TokenPak-Session": "SDK-codex-test", **codex_headers},
    )
    assert response.status == 200
    assert len(recording_proxy.received) == 1
    assert str(recording_proxy.received[0].url) == codex_url
    assert recording_proxy.received[0].content == codex_body
    receipt = _wait_for_receipt(recording_proxy)
    assert receipt.outcome == "forwarded"
    assert receipt.route_plan.is_byte_exact is True
    assert "oauth_subscription" in receipt.route_plan.policy_reason
    assert receipt.applied_transforms == ()


def test_canonical_features_precedence_invalid_version_fail_closed_and_tokenpak_policy(
    settings, monkeypatch
):
    """DR-2 R2 Codex B2/B3/B4/B5: canonical features.sdk_* beats sdk.* alias; float/invalid policy_version
    rejected by validator AND fails closed at runtime; ToolSchemaRegistry rejects duplicate JSON keys;
    get_policy('tokenpak') matches get_policy('sdk') without disabling compaction."""
    from tokenpak.config.check import check_settings
    from tokenpak.proxy import _sdk_transforms, pipeline, route_policy
    from tokenpak.proxy.tool_schema_registry import ToolSchemaRegistry

    # B3: canonical features.sdk_cache_markers: false beats legacy sdk.cache_markers: true
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_cache_markers: false\n  sdk_tool_ordering: true\n"
        "sdk:\n  cache_markers: true\n  tool_ordering: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    pol = _sdk_transforms.configured("tokenpak")
    assert pol.cache_markers is False
    assert pol.tool_ordering is True

    # B4: float 2.0 or malformed version rejected by config check AND fails closed (no legacy!)
    for bad_cfg, key_name in (
        ({"features": {"sdk_policy_version": 2.0}}, "features.sdk_policy_version"),
        ({"sdk": {"policy_version": 2.0}}, "sdk.policy_version"),
        ({"features": {"sdk_policy_version": "abc"}}, "features.sdk_policy_version"),
    ):
        errs = [p for p in check_settings(bad_cfg) if p.error]
        assert any(p.name == key_name for p in errs), bad_cfg

    for bad_yaml in (
        "features:\n  sdk_policy_version: 2.0\n",
        "sdk:\n  policy_version: 2.0\n",
        "features:\n  sdk_policy_version: abc\n",
        "features:\n  sdk_policy_version: null\n",
    ):
        settings.write_text(bad_yaml)
        monkeypatch.setattr(config_loader, "_config", None)
        assert _sdk_transforms.is_legacy_profile() is False, bad_yaml
        bad_pol = _sdk_transforms.configured("tokenpak")
        assert bad_pol.tool_ordering is False and bad_pol.cache_markers is False, bad_yaml

    # B2: duplicate system keys with non-empty tools stay untouched through ToolSchemaRegistry
    dup_with_tools = (
        b'{"model":"claude-sonnet-4-6",'
        b'"system":[{"type":"text","text":"s","cache_control":{"type":"ephemeral"}}],'
        b'"system":"plain",'
        b'"tools":[{"name":"z_t","input_schema":{"type":"object"}},{"name":"a_t","input_schema":{"type":"object"}}],'
        b'"messages":[{"role":"user","content":"hi"}]}'
    )
    reg = ToolSchemaRegistry()
    out, changed = reg.normalize_request(dup_with_tools)
    assert out == dup_with_tools and changed is False

    # B5: get_policy("tokenpak") matches get_policy("sdk") and does NOT disable compaction
    settings.write_text("features:\n  sdk_policy_version: 2\n  sdk_cache_markers: false\n")
    monkeypatch.setattr(config_loader, "_config", None)
    assert route_policy.get_policy("tokenpak") == route_policy.get_policy(route_policy.ROUTE_SDK)
    assert route_policy.get_policy("tokenpak")["cache_control"] == "client_managed"
    req = pipeline.ProxyRequest(method="POST", url=ANTHROPIC, headers={}, body=ANTHROPIC_BODY)
    _, comp_stage = pipeline.stage_compaction(
        req,
        route_policy.get_policy("tokenpak"),
        compact_fn=lambda b, adapter=None: (b, 10, 10, 0),
    )
    assert comp_stage.skipped is False


@pytest.mark.parametrize("sdk_mode", ["enabled", "legacy"])
@pytest.mark.parametrize("provider_kind", ["anthropic_oauth", "codex_oauth"])
def test_r3_b1_router_selected_oauth_subscriptions_remain_byte_exact(
    recording_proxy, settings, monkeypatch, sdk_mode, provider_kind
):
    """DR-2 R3 B1: proxy-selected OAuth subscriptions via TOKENPAK_CREDS_ROUTER_ENABLED=1
    (Anthropic OAuth and Codex OAuth) MUST remain byte-exact under both SDK ON and legacy configs."""
    from types import SimpleNamespace

    from tokenpak.creds import providers as cred_providers
    from tokenpak.creds import router as cred_router
    from tokenpak.creds.model import KIND_OAUTH

    settings.parent.mkdir(exist_ok=True)
    if sdk_mode == "enabled":
        monkeypatch.setenv("TOKENPAK_SDK_TOOL_ORDERING", "true")
        monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
        settings.write_text(
            "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
        )
    else:
        settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")

    if provider_kind == "anthropic_oauth":
        url = ANTHROPIC
        body = ANTHROPIC_BODY
        fake_cred = SimpleNamespace(id="claude-sub-1", platform="anthropic", kind=KIND_OAUTH)
        fake_secret = "sk-ant-oat01-synthetic-router-oauth-token"
    else:
        url = "https://chatgpt.com/backend-api/codex/responses"
        body = (
            b'{\n  "model": "gpt-5.4",\n'
            b'  "tools": [{"type":"function","name":"z_tool"},{"type":"function","name":"a_tool"}],\n'
            b'  "input": [{"role":"user","content":"hi"}]\n}\r\n'
        )
        fake_cred = SimpleNamespace(id="codex-sub-1", platform="openai", kind=KIND_OAUTH)
        fake_secret = "eyJhbGciOiJSUzI1NiJ9.synthetic-router-codex-oauth.sig"

    monkeypatch.setattr(
        cred_router,
        "select",
        lambda ctx: SimpleNamespace(credential=fake_cred, layer="default", reason="test"),
    )
    monkeypatch.setattr(cred_providers, "resolve_secret", lambda cred: fake_secret)

    recording_proxy.answer = lambda _req: httpx.Response(
        200,
        stream=httpx.ByteStream(ANSWER),
        headers={"Content-Type": "application/json"},
    )
    # Client sends NO auth headers (so inbound classification is "unknown"); creds router injects OAuth!
    resp = recording_proxy.send(
        "POST",
        url if provider_kind == "anthropic_oauth" else "/codex/responses",
        body,
        {"X-TokenPak-Session": f"r3-b1-{provider_kind}-{sdk_mode}"},
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    assert recording_proxy.received[0].content == body
    receipt = _wait_for_receipt(recording_proxy)
    assert receipt.outcome == "forwarded"
    assert receipt.route_plan.credential_class == "subscription"
    assert receipt.route_plan.is_byte_exact is True
    assert "oauth_subscription" in receipt.route_plan.policy_reason
    assert receipt.applied_transforms == ()


def _count_cache_controls(obj: object) -> int:
    count = 0
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if "cache_control" in cur:
                count += 1
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return count


@pytest.mark.parametrize("sdk_mode", ["enabled", "disabled", "legacy"])
def test_r3_b2_vault_injection_preserves_conflict_safe_cache_marker_rule(
    recording_proxy, settings, monkeypatch, sdk_mode
):
    """DR-2 R3 B2: vault injection MUST NOT add a 5th cache_control marker when caller already
    supplies 4 markers (including tool markers and default ephemeral markers) across Enabled,
    Disabled, and Legacy SDK cache policies, while still injecting vault text."""
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import vault_bridge
    from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter

    settings.parent.mkdir(exist_ok=True)
    if sdk_mode == "enabled":
        settings.write_text(
            "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: false\n"
        )
    elif sdk_mode == "disabled":
        settings.write_text(
            "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: false\n  sdk_tool_ordering: false\n"
        )
    else:
        settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", True)

    def fake_vault_inject(body_bytes, adapter=None, *, request=None):
        active = adapter or AnthropicAdapter()
        injected = active.inject_system_context(body_bytes, "## Vault Context\nHelpful snippet.")
        return injected, 12, ["vault:doc1"], "## Vault Context\nHelpful snippet."

    monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", fake_vault_inject)

    # 4 caller-supplied markers (2 default ephemeral + 1 tool marker + 1 message marker; NO explicit ttl)
    four_marker_payload = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 100,
        "system": [
            {"type": "text", "text": "sys1", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "sys2", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "sys3 unmarked"},
        ],
        "tools": [
            {
                "name": "search",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello", "cache_control": {"type": "ephemeral"}}
                ],
            }
        ],
    }
    raw_body = json.dumps(four_marker_payload).encode("utf-8")
    assert _count_cache_controls(four_marker_payload) == 4

    recording_proxy._intercept_hosts = {"api.anthropic.com"}
    recording_proxy.answer = lambda _req: httpx.Response(
        200,
        stream=httpx.ByteStream(ANSWER),
        headers={"Content-Type": "application/json"},
    )
    resp = recording_proxy.send(
        "POST",
        ANTHROPIC,
        raw_body,
        {"x-api-key": "synthetic", "X-TokenPak-Session": f"r3-b2-{sdk_mode}"},
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    outbound = json.loads(recording_proxy.received[0].content)
    # Vault text was injected, AND outbound cache_control count stays strictly 4 (never 5)!
    assert any(
        isinstance(b, dict) and "Helpful snippet." in str(b.get("text", ""))
        for b in outbound["system"]
    )
    assert _count_cache_controls(outbound) == 4

    # Also verify: when SDK cache_markers is Disabled and caller supplies ZERO markers,
    # vault injection injects text WITHOUT adding any cache_control marker!
    if sdk_mode == "disabled":
        zero_marker_body = json.dumps(
            {
                "model": "claude-sonnet-4-5",
                "max_tokens": 100,
                "system": "plain system prompt",
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode("utf-8")
        resp2 = recording_proxy.send(
            "POST",
            ANTHROPIC,
            zero_marker_body,
            {"x-api-key": "synthetic", "X-TokenPak-Session": "r3-b2-disabled-zero"},
        )
        assert resp2.status == 200
        outbound2 = json.loads(recording_proxy.received[1].content)
        assert _count_cache_controls(outbound2) == 0


def test_r3_b3_b4_b5_strict_sdk_version_budget_float_deep_nesting_and_legacy_mixed_markers(
    settings, monkeypatch
):
    """DR-2 R3 B3/B4/B5:
    - B3: config/check rejects 0, -1, null, '+2', 2.0, True on sdk_policy_version while
      still accepting unrelated float ints like budget.total_tokens: 12000.0.
    - B4: 500 nested arrays never raise RecursionError in _contains_cache_control / stage_cache_control.
    - B5: legacy SDK policy preserves mixed default ephemeral + explicit 5m caller markers."""
    from tokenpak.config.check import check_settings
    from tokenpak.proxy import pipeline, prompt_builder, route_policy

    # B3: invalid SDK policy versions rejected; unrelated budget.total_tokens: 12000.0 accepted
    for bad_val in (0, -1, None, "+2", 2.0, True):
        for cfg, key_name in (
            ({"features": {"sdk_policy_version": bad_val}}, "features.sdk_policy_version"),
            ({"sdk": {"policy_version": bad_val}}, "sdk.policy_version"),
        ):
            errs = [p for p in check_settings(cfg) if p.error and p.name == key_name]
            assert len(errs) == 1, f"expected error for {key_name}={bad_val!r}, got {errs!r}"
    unrelated = check_settings({"budget": {"total_tokens": 12000.0}})
    assert [p for p in unrelated if p.error] == []

    # B4: 500 nested arrays in valid JSON never raise RecursionError
    nested: object = {"type": "text", "text": "leaf"}
    for _ in range(500):
        nested = [nested]
    assert prompt_builder._contains_cache_control(nested) is False
    deep_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "system": "sys",
            "messages": [{"role": "user", "content": "hi"}],
            "x_deep": nested,
        }
    ).encode("utf-8")
    out_bp = prompt_builder.apply_deterministic_cache_breakpoints(deep_body)
    assert isinstance(out_bp, bytes)
    req_deep = pipeline.ProxyRequest(method="POST", url=ANTHROPIC, headers={}, body=deep_body)
    req_out, _ = pipeline.stage_cache_control(req_deep, route_policy.get_policy("sdk"))
    assert isinstance(req_out.body, bytes)

    # B5: legacy SDK policy preserves BOTH caller markers (default ephemeral + explicit 5m)
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    mixed_payload = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 100,
        "system": [
            {"type": "text", "text": "block-default", "cache_control": {"type": "ephemeral"}},
            {
                "type": "text",
                "text": "block-5m",
                "cache_control": {"type": "ephemeral", "ttl": "5m"},
            },
        ],
        "messages": [{"role": "user", "content": "hello"}],
    }
    mixed_bytes = json.dumps(mixed_payload).encode("utf-8")
    req_mix = pipeline.ProxyRequest(method="POST", url=ANTHROPIC, headers={}, body=mixed_bytes)
    res_mix = pipeline.process_request(req_mix, route_policy.get_policy("tokenpak"))
    out_mix = json.loads(res_mix.request.body)
    assert _count_cache_controls(out_mix) == 2
    assert out_mix["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert out_mix["system"][1]["cache_control"] == {"type": "ephemeral", "ttl": "5m"}


@pytest.mark.parametrize("sdk_mode", ["enabled", "legacy"])
def test_r4_b1_codex_responses_with_local_proxy_bearer_and_legacy_oauth_stays_byte_exact(
    recording_proxy, settings, monkeypatch, sdk_mode
):
    """DR-2 R4 B1: local proxy auth bearer must be stripped BEFORE credential
    planning so /codex/responses + legacy Codex OAuth classifies as subscription
    (byte_exact) and never runs tool_schema_normalize before swapping auth."""
    from tokenpak.proxy import server as proxy_server

    settings.parent.mkdir(exist_ok=True)
    if sdk_mode == "enabled":
        settings.write_text(
            "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
        )
    else:
        settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)

    proxy_token = "tpk-local-proxy-secret-9911"
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", proxy_token)
    monkeypatch.setattr(proxy_server, "_is_proxy_credential", lambda v: proxy_token in (v or ""))
    monkeypatch.setattr(
        proxy_server,
        "_load_codex_credentials",
        lambda: ("codex-oauth-sub-token", "acct-r4-b1"),
    )

    codex_body = json.dumps(
        {
            "model": "gpt-5.3-codex",
            "input": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "function", "name": "zeta_tool", "parameters": {}},
                {"type": "function", "name": "alpha_tool", "parameters": {}},
            ],
        }
    ).encode("utf-8")

    resp = recording_proxy.send(
        "POST",
        "https://chatgpt.com/backend-api/codex/responses",
        codex_body,
        {
            "Authorization": f"Bearer {proxy_token}",
            "Content-Type": "application/json",
            "X-TokenPak-Session": f"r4-b1-{sdk_mode}",
        },
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    sent = recording_proxy.received[0]
    assert sent.content == codex_body, "local proxy bearer must not defeat Codex OAuth byte_exact"
    assert sent.headers.get("authorization") == "Bearer codex-oauth-sub-token"
    assert proxy_token not in str(sent.headers.get("authorization", ""))


def test_r4_b2_router_bearer_subscription_and_single_resolution_under_flaky_provider(
    recording_proxy, settings, monkeypatch
):
    """DR-2 R4 B2:
    1) KIND_BEARER carrying an Anthropic OAuth token resolves via url_credentials.classify_connection_class
       to 'subscription' (not silently swallowed by an invalid import).
    2) A flaky credential provider returning None at plan time and an OAuth token on a second call
       is NEVER re-resolved into a subscription after mutating the body."""
    from types import SimpleNamespace

    from tokenpak.creds import providers as creds_providers
    from tokenpak.creds import router as creds_router
    from tokenpak.creds.model import KIND_BEARER, KIND_OAUTH
    from tokenpak.proxy import creds_injection

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")

    # Part 1: KIND_BEARER holding Anthropic OAuth token must classify as 'subscription'
    fake_bearer_cred = SimpleNamespace(
        id="cred-bearer-oat",
        platform="anthropic",
        kind=KIND_BEARER,
    )
    fake_decision = SimpleNamespace(
        credential=fake_bearer_cred,
        layer="default",
        reason="test",
    )
    monkeypatch.setattr(creds_router, "select", lambda ctx: fake_decision)
    monkeypatch.setattr(
        creds_providers,
        "resolve_secret",
        lambda cred: "sk-ant-oat01-synthetic-subscription-token-1234567890",
    )
    assert creds_injection._peek_selected_connection_class(ANTHROPIC, {}) == "subscription"
    resp1 = recording_proxy.send(
        "POST",
        ANTHROPIC,
        ANTHROPIC_BODY,
        {"X-TokenPak-Session": "r4-b2-bearer-sub"},
    )
    assert resp1.status == 200
    assert recording_proxy.received[0].content == ANTHROPIC_BODY

    # Part 2: Flaky OAuth provider (None on 1st call, OAuth token on 2nd call)
    # Single-resolution guarantees resolve_secret is invoked AT MOST once per request,
    # so a request that planned without a subscription never mutates and then injects OAuth.
    call_count = {"n": 0}
    fake_oauth_cred = SimpleNamespace(
        id="cred-flaky-oauth",
        platform="anthropic",
        kind=KIND_OAUTH,
    )
    monkeypatch.setattr(
        creds_router,
        "select",
        lambda ctx: SimpleNamespace(credential=fake_oauth_cred, layer="default", reason="flaky"),
    )

    def _flaky_resolve(_cred):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return None
        return "sk-ant-oat01-late-token-should-never-be-injected-1234567890"

    monkeypatch.setattr(creds_providers, "resolve_secret", _flaky_resolve)
    recording_proxy.send(
        "POST",
        ANTHROPIC,
        ANTHROPIC_BODY,
        {"x-api-key": "sk-ant-api03-fallback-key", "X-Tokenpak-Caller": "flaky-test"},
    )
    assert call_count["n"] == 1
    assert len(recording_proxy.received) == 2
    assert "sk-ant-oat01-late-token" not in str(
        recording_proxy.received[1].headers.get("authorization", "")
    )


@pytest.mark.parametrize("vault_on", [False, True])
def test_r4_b3_vault_injection_preserves_1h_ttl_tool_breakpoint_and_cache_markers_receipt(
    recording_proxy, settings, monkeypatch, vault_on
):
    """DR-2 R4 B3: with sdk_cache_markers=true and TOKENPAK_CACHE_TTL=1h on an
    unmarked system+tools request, Vault ON must match Vault OFF on 1h TTL,
    tool breakpoint, and cache_markers: 1 receipt attribution (while leaving
    the volatile vault block unmarked)."""
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import vault_bridge
    from tokenpak.proxy.adapters import AnthropicAdapter

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CACHE_TTL", "1h")

    if vault_on:
        monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", True)

        def _fake_vault_inject(body_bytes, adapter=None, *, request=None):
            active = adapter or AnthropicAdapter()
            injected = active.inject_system_context(body_bytes, "[vault] Volatile snippet.")
            return injected, 12, ["vault:doc1"], "[vault] Volatile snippet."

        monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", _fake_vault_inject)
    else:
        monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", False)

    raw_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 100,
            "system": "Stable base instructions.",
            "tools": [
                {"name": "alpha", "description": "a", "input_schema": {"type": "object"}},
                {"name": "beta", "description": "b", "input_schema": {"type": "object"}},
            ],
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode("utf-8")

    resp = recording_proxy.send(
        "POST",
        ANTHROPIC,
        raw_body,
        {"x-api-key": "synthetic", "X-TokenPak-Session": f"r4-b3-{vault_on}"},
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    outbound = json.loads(recording_proxy.received[0].content)
    expected_cc = {"type": "ephemeral", "ttl": "1h"}

    # Tool breakpoint carries configured 1h TTL
    assert outbound["tools"][-1].get("cache_control") == expected_cc
    # Stable system block carries configured 1h TTL; volatile vault block does NOT
    if vault_on:
        assert len(outbound["system"]) == 2
        assert outbound["system"][0]["text"] == "Stable base instructions."
        assert outbound["system"][0].get("cache_control") == expected_cc
        assert "Volatile snippet." in outbound["system"][1]["text"]
        assert "cache_control" not in outbound["system"][1]
    else:
        assert outbound["system"][-1].get("cache_control") == expected_cc

    receipt = _wait_for_receipt(recording_proxy)
    counts = receipt.applied_transform_counts()
    assert counts.get("cache_markers") == 1
    if vault_on:
        assert counts.get("vault_inject") == 1


def test_r4_b4_duplicate_json_system_key_defeats_vault_mutation():
    """DR-2 R4 B4: AnthropicAdapter.inject_system_context rejects duplicate JSON
    keys before normalize() so an earlier duplicate system key with a caller 1h
    marker is preserved untouched."""
    from tokenpak.proxy.adapters import AnthropicAdapter

    dup_body = (
        b'{"model":"claude-sonnet-4-5",'
        b'"system":[{"type":"text","text":"pinned","cache_control":{"type":"ephemeral","ttl":"1h"}}],'
        b'"system":"plain second system",'
        b'"messages":[{"role":"user","content":"hi"}]}'
    )
    out = AnthropicAdapter().inject_system_context(dup_body, "[vault] injected")
    assert out == dup_body


def test_r4_polish_config_show_sdk_bool_validation_and_gzip_wire_fidelity(
    recording_proxy, settings, monkeypatch, capsys
):
    """DR-2 R4 polish:
    1) check_settings rejects numeric 1/0 on SDK boolean flags so validator & runtime agree.
    2) config show --json reports 'legacy' on legacy profiles and nested sdk.* effective booleans.
    3) Gzip-encoded API-key request with both SDK transforms disabled preserves raw gzip wire bytes."""
    import gzip
    from types import SimpleNamespace

    from tokenpak import _cli_core
    from tokenpak.config.check import check_settings

    # 1) Numeric 1/0 rejected on SDK boolean keys
    for cfg, key in (
        ({"features": {"sdk_tool_ordering": 1}}, "features.sdk_tool_ordering"),
        ({"features": {"sdk_cache_markers": 1}}, "features.sdk_cache_markers"),
        ({"sdk": {"tool_ordering": 1}}, "sdk.tool_ordering"),
        ({"sdk": {"cache_markers": 0}}, "sdk.cache_markers"),
    ):
        errs = [p for p in check_settings(cfg) if p.error and p.name == key]
        assert len(errs) == 1, f"expected numeric bool rejection for {key}, got {errs!r}"

    # 2) config show --json reflects legacy and nested sdk.* settings accurately
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    _cli_core.cmd_config(SimpleNamespace(config_cmd="show", json=True))
    shown_legacy = json.loads(capsys.readouterr().out)
    assert shown_legacy["features.sdk_tool_ordering"] == "legacy"
    assert shown_legacy["features.sdk_cache_markers"] == "legacy"

    settings.write_text("sdk:\n  tool_ordering: true\n  cache_markers: false\n")
    monkeypatch.setattr(config_loader, "_config", None)
    _cli_core.cmd_config(SimpleNamespace(config_cmd="show", json=True))
    shown_nested = json.loads(capsys.readouterr().out)
    assert shown_nested["features.sdk_tool_ordering"] is True
    assert shown_nested["features.sdk_cache_markers"] is False

    # 3) Gzip-encoded API-key request with both SDK transforms off preserves raw compressed bytes
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: false\n  sdk_cache_markers: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    packed = gzip.compress(ANTHROPIC_BODY)
    resp = recording_proxy.send(
        "POST",
        ANTHROPIC,
        packed,
        {
            "x-api-key": "synthetic",
            "Content-Encoding": "gzip",
            "X-TokenPak-Session": "r4-polish-gzip",
        },
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    sent = recording_proxy.received[0]
    assert sent.headers.get("content-encoding") == "gzip"
    assert b"".join(sent.stream) == packed


def test_r5_b1_config_set_on_empty_home_stamps_v2_while_existing_legacy_stays_preserved(
    settings, monkeypatch
):
    """DR-2 R5 B1: `tokenpak config set profile balanced` on an empty home creates
    a brand-new profile with `features.sdk_policy_version: 2` (both SDK transforms
    OFF by default), while updating an existing legacy file leaves it unversioned."""
    from tokenpak.cli.commands import config as config_cmd
    from tokenpak.proxy import _sdk_transforms

    # Empty home: no config file exists yet
    if settings.exists():
        settings.unlink()
    monkeypatch.setattr(config_loader, "_config", None)

    rc = config_cmd.run_set("profile", "balanced")
    assert rc == 0
    monkeypatch.setattr(config_loader, "_config", None)
    loaded = config_loader.read_file(settings)
    assert loaded["profile"] == "balanced"
    assert loaded["features"]["sdk_policy_version"] == _sdk_transforms.SDK_POLICY_VERSION
    eff = _sdk_transforms.configured("tokenpak")
    assert eff.tool_ordering is False
    assert eff.cache_markers is False
    assert _sdk_transforms.legacy_profile_notice() is None

    # Existing legacy unversioned file: updating profile must NOT inject sdk_policy_version
    settings.write_text("mode: hybrid\n", encoding="utf-8")
    monkeypatch.setattr(config_loader, "_config", None)
    rc2 = config_cmd.run_set("profile", "balanced")
    assert rc2 == 0
    monkeypatch.setattr(config_loader, "_config", None)
    loaded2 = config_loader.read_file(settings)
    assert loaded2["profile"] == "balanced"
    assert "sdk_policy_version" not in loaded2.get("features", {})
    eff2 = _sdk_transforms.configured("tokenpak")
    assert eff2.tool_ordering is None and eff2.cache_markers is None


def test_r5_b2_router_short_opaque_bearer_with_anthropic_beta_oauth_stays_byte_exact(
    recording_proxy, settings, monkeypatch
):
    """DR-2 R5 B2: a router-selected short (<16 char) opaque bearer paired with
    an `anthropic-beta` OAuth header must classify as `subscription` at planning
    time (using full effective outbound headers, not `{}`), staying byte_exact."""
    from types import SimpleNamespace

    from tokenpak.creds import providers as creds_providers
    from tokenpak.creds import router as creds_router
    from tokenpak.creds.model import KIND_BEARER
    from tokenpak.proxy import creds_injection

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")

    short_bearer_cred = SimpleNamespace(
        id="cred-short-bearer",
        platform="anthropic",
        kind=KIND_BEARER,
    )
    monkeypatch.setattr(
        creds_router,
        "select",
        lambda ctx: SimpleNamespace(credential=short_bearer_cred, layer="default", reason="r5-b2"),
    )
    monkeypatch.setattr(creds_providers, "resolve_secret", lambda _cred: "short-tok-123")

    oauth_beta_hdrs = {
        "anthropic-beta": "oauth-2025-04-20",
        "X-TokenPak-Session": "r5-b2-short-bearer",
    }
    assert (
        creds_injection._peek_selected_connection_class(ANTHROPIC, oauth_beta_hdrs)
        == "subscription"
    )

    resp = recording_proxy.send("POST", ANTHROPIC, ANTHROPIC_BODY, oauth_beta_hdrs)
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    assert recording_proxy.received[0].content == ANTHROPIC_BODY
    receipt = _wait_for_receipt(recording_proxy)
    assert receipt.route_plan.credential_class == "subscription"
    assert receipt.route_plan.is_byte_exact is True
    assert receipt.applied_transforms == ()


def test_r5_b3_standalone_pipeline_process_request_vault_deferral_and_1h_ttl(settings, monkeypatch):
    """DR-2 R5 B3: standalone `pipeline.process_request()` defers Vault cache
    markers to `stage_cache_control` with `exclude_last_system=True`, preserving
    `TOKENPAK_CACHE_TTL=1h`, tool breakpoint, unmarked volatile vault block, and
    `applied=True` on `cache_control` stage."""
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import pipeline, route_policy, vault_bridge
    from tokenpak.proxy.adapters import AnthropicAdapter

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CACHE_TTL", "1h")
    monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", True)

    def _fake_vault_inject(body_bytes, adapter=None, *, request=None):
        active = adapter or AnthropicAdapter()
        injected = active.inject_system_context(body_bytes, "[vault] Volatile snippet.")
        return injected, 12, ["vault:doc1"], "[vault] Volatile snippet."

    monkeypatch.setattr(vault_bridge, "_inject_vault_context_with_text", _fake_vault_inject)

    raw_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 100,
            "system": "Stable base instructions.",
            "tools": [
                {"name": "alpha", "description": "a", "input_schema": {"type": "object"}},
                {"name": "beta", "description": "b", "input_schema": {"type": "object"}},
            ],
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode("utf-8")

    req = pipeline.ProxyRequest(method="POST", url=ANTHROPIC, headers={}, body=raw_body)
    res = pipeline.process_request(req, route_policy.get_policy("tokenpak"))
    outbound = json.loads(res.request.body)
    expected_cc = {"type": "ephemeral", "ttl": "1h"}

    assert len(outbound["system"]) == 2
    assert outbound["system"][0]["text"] == "Stable base instructions."
    assert outbound["system"][0].get("cache_control") == expected_cc
    assert "Volatile snippet." in outbound["system"][1]["text"]
    assert "cache_control" not in outbound["system"][1]
    assert outbound["tools"][-1].get("cache_control") == expected_cc
    cache_stages = [s for s in res.stages if s.name == "cache_control"]
    assert cache_stages and cache_stages[-1].details.get("applied") is True


def test_r5_polish_openai_gzip_wire_fidelity_and_duplicate_key_vault_zero_counts(
    recording_proxy, settings, monkeypatch
):
    """DR-2 R5 observations:
    1) OpenAI API-key gzip request with both SDK transforms disabled preserves
       raw compressed wire bytes + Content-Encoding: gzip.
    2) vault_bridge reports 0 injected tokens and empty sources when duplicate-key
       rejection leaves bytes unchanged."""
    import gzip

    from tokenpak.proxy import vault_bridge
    from tokenpak.proxy.adapters import AnthropicAdapter

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: false\n  sdk_cache_markers: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)

    packed = gzip.compress(OPENAI_BODY)
    resp = recording_proxy.send(
        "POST",
        OPENAI,
        packed,
        {
            "Authorization": "Bearer sk-openai-synthetic-r5-gzip",
            "Content-Encoding": "gzip",
            "X-TokenPak-Session": "r5-openai-gzip",
        },
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    sent = recording_proxy.received[0]
    assert sent.headers.get("content-encoding") == "gzip"
    assert b"".join(sent.stream) == packed

    # Duplicate-key rejection in vault_bridge reports 0 tokens and [] sources
    dup_body = (
        b'{"model":"claude-sonnet-4-5",'
        b'"system":[{"type":"text","text":"pinned","cache_control":{"type":"ephemeral","ttl":"1h"}}],'
        b'"system":"plain",'
        b'"messages":[{"role":"user","content":"hello vault query"}]}'
    )

    class _FakeVaultIdx:
        available = True

        def compile_injection(self, _q, **_kw):
            return "## Vault\nSnippet", 15, ["vault:doc1"]

    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: _FakeVaultIdx())
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)
    out_body, out_tokens, out_sources, out_text = vault_bridge._retrieve_vault_context_with_text(
        dup_body, adapter=AnthropicAdapter()
    )
    assert out_body == dup_body
    assert out_tokens == 0
    assert out_sources == []
    assert out_text == ""


# ---------------------------------------------------------------------------
# DR-2 Round 6 regression tests (TRU-04)
# ---------------------------------------------------------------------------


def test_r6_p1_repeated_anthropic_beta_headers_preserve_oauth_classification_at_plan_time(
    recording_proxy, settings, monkeypatch
):
    """DR-2 R6 P1 #1: repeated `anthropic-beta` headers where an earlier header
    carries `oauth-2025-04-20` and a later header carries a different beta must
    be merged during planning (matching forwarding) so a short opaque router
    bearer classifies as subscription BEFORE SDK transforms run."""
    import socket
    from types import SimpleNamespace

    from tokenpak.creds import providers as creds_providers
    from tokenpak.creds import router as creds_router
    from tokenpak.creds.model import KIND_BEARER

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "api.anthropic.com")

    short_bearer_cred = SimpleNamespace(
        id="short-bearer-r6",
        platform="anthropic",
        kind=KIND_BEARER,
    )
    monkeypatch.setattr(
        creds_router,
        "select",
        lambda ctx: SimpleNamespace(credential=short_bearer_cred, layer="default", reason="r6-p1"),
    )
    monkeypatch.setattr(creds_providers, "resolve_secret", lambda _cred: "short-tok")

    raw_req = (
        f"POST {ANTHROPIC} HTTP/1.1\r\n"
        f"Host: api.anthropic.com\r\n"
        f"Content-Type: application/json\r\n"
        f"anthropic-version: 2023-06-01\r\n"
        f"anthropic-beta: oauth-2025-04-20\r\n"
        f"anthropic-beta: prompt-caching-2024-07-31\r\n"
        f"X-TokenPak-Session: r6-p1-repeated-beta\r\n"
        f"Content-Length: {len(ANTHROPIC_BODY)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + ANTHROPIC_BODY

    with socket.create_connection(("127.0.0.1", recording_proxy.port), timeout=10) as sock:
        sock.sendall(raw_req)
        resp = b""
        while chunk := sock.recv(65536):
            resp += chunk
    assert resp.startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))
    assert len(recording_proxy.received) == 1
    assert recording_proxy.received[0].content == ANTHROPIC_BODY
    receipt = _wait_for_receipt(recording_proxy)
    assert receipt.route_plan.credential_class == "subscription"
    assert receipt.route_plan.is_byte_exact is True
    assert receipt.applied_transforms == ()


def test_r6_p1_standalone_process_request_unmocked_vault_adapter_detection(settings, monkeypatch):
    """DR-2 R6 P1 #2: standalone `pipeline.process_request(..., adapter=None)`
    must detect AnthropicAdapter from `request.url` / `request.headers` (NOT
    fall back to PassthroughAdapter), running real unmocked Vault injection +
    1h SDK marker deferral end-to-end."""
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import pipeline, route_policy, vault_bridge

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: false\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_CACHE_TTL", "1h")
    monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", True)

    class _FakeVaultIdx:
        available = True

        def compile_injection(self, _q, **_kw):
            return "## Vault\nReal unmocked snippet.", 14, ["vault:real-doc"]

    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: _FakeVaultIdx())
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)

    raw_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 100,
            "system": "Stable base instructions.",
            "tools": [
                {"name": "alpha", "description": "a", "input_schema": {"type": "object"}},
                {"name": "beta", "description": "b", "input_schema": {"type": "object"}},
            ],
            "messages": [{"role": "user", "content": "explain vault architecture"}],
        }
    ).encode("utf-8")

    # Pass adapter=None and do NOT mock _inject_vault_context_with_text!
    req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={"x-api-key": "sk-ant-api03-standalone-test"},
        body=raw_body,
    )
    res = pipeline.process_request(req, route_policy.get_policy("tokenpak"), adapter=None)
    outbound = json.loads(res.request.body)
    expected_cc = {"type": "ephemeral", "ttl": "1h"}

    assert len(outbound["system"]) == 2
    assert outbound["system"][0]["text"] == "Stable base instructions."
    assert outbound["system"][0].get("cache_control") == expected_cc
    assert "Real unmocked snippet." in outbound["system"][1]["text"]
    assert "cache_control" not in outbound["system"][1]
    assert outbound["tools"][-1].get("cache_control") == expected_cc


def test_r6_p1_standalone_process_request_preserves_oauth_subscription_bytes(settings, monkeypatch):
    """DR-2 R6 P1 #3: standalone `pipeline.process_request()` and
    `stage_cache_control()` must classify OAuth/subscription headers and never
    inject SDK cache markers on OAuth requests even with `get_policy('tokenpak')`."""
    from tokenpak.proxy import pipeline, route_policy

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)

    oauth_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 100,
            "system": "Stable base instructions.",
            "tools": [{"name": "beta", "input_schema": {}}, {"name": "alpha", "input_schema": {}}],
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode("utf-8")

    for hdrs in (
        {"Authorization": "Bearer sk-ant-oat01-standalone-oauth-token"},
        {"Authorization": "Bearer opaque", "anthropic-beta": "oauth-2025-04-20"},
    ):
        req = pipeline.ProxyRequest(
            method="POST", url=ANTHROPIC, headers=dict(hdrs), body=oauth_body
        )
        res = pipeline.process_request(req, route_policy.get_policy("tokenpak"))
        assert res.request.body == oauth_body

        req_direct = pipeline.ProxyRequest(
            method="POST", url=ANTHROPIC, headers=dict(hdrs), body=oauth_body
        )
        out_req, stage = pipeline.stage_cache_control(
            req_direct, route_policy.get_policy("tokenpak")
        )
        assert stage.skipped is True
        assert stage.skip_reason == "oauth_subscription"
        assert out_req.body == oauth_body


@pytest.mark.parametrize("sdk_enabled", [True, False])
def test_r6_p2_compressed_codex_subscription_preserves_raw_wire_bytes_regardless_of_sdk_flags(
    recording_proxy, settings, monkeypatch, sdk_enabled
):
    """DR-2 R6 P2: compressed Codex OAuth subscription requests must preserve
    exact original compressed wire bytes + Content-Encoding: gzip regardless of
    whether SDK transform flags are enabled or disabled."""
    import gzip

    from tokenpak.proxy import server as proxy_server

    settings.parent.mkdir(exist_ok=True)
    flag = "true" if sdk_enabled else "false"
    settings.write_text(
        f"features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: {flag}\n  sdk_cache_markers: {flag}\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    proxy_token = "tpk-local-proxy-r6-p2-9911"
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", proxy_token)
    monkeypatch.setattr(proxy_server, "_is_proxy_credential", lambda v: proxy_token in (v or ""))
    monkeypatch.setattr(
        proxy_server,
        "_load_codex_credentials",
        lambda: ("codex-oauth-sub-r6-token", "acct-r6-codex"),
    )

    codex_body = json.dumps(
        {
            "model": "gpt-5.3-codex",
            "input": [{"role": "user", "content": "hello codex gzip"}],
            "tools": [
                {"type": "function", "name": "zebra"},
                {"type": "function", "name": "alpha"},
            ],
        }
    ).encode("utf-8")
    packed = gzip.compress(codex_body)

    resp = recording_proxy.send(
        "POST",
        "https://chatgpt.com/backend-api/codex/responses",
        packed,
        {
            "Authorization": f"Bearer {proxy_token}",
            "Content-Encoding": "gzip",
            "X-TokenPak-Session": f"r6-p2-codex-gzip-{sdk_enabled}",
        },
    )
    assert resp.status == 200
    assert len(recording_proxy.received) == 1
    sent = recording_proxy.received[0]
    assert sent.headers.get("content-encoding") == "gzip"
    assert b"".join(sent.stream) == packed
    receipt = _wait_for_receipt(recording_proxy)
    assert receipt.route_plan.credential_class == "subscription"
    assert receipt.route_plan.is_byte_exact is True
    assert receipt.applied_transforms == ()


# ---------------------------------------------------------------------------
# DR-2 Round 7 regression tests (TRU-04)
# ---------------------------------------------------------------------------


def test_r7_p1_standalone_oauth_disables_vault_splice_with_system_array_and_long_query(
    settings, monkeypatch
):
    """DR-2 R7 P1 #1: standalone `pipeline.process_request()` on an OAuth
    subscription request must disable vault_injection so `stage_byte_restore()`
    NEVER splices Vault text even with Vault enabled, successful retrieval,
    a system array, and a >=50-char user query."""
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import pipeline, route_policy, vault_bridge

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_cache_markers: true\n  sdk_tool_ordering: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(proxy_cfg, "VAULT_INJECTION_ENABLED", True)

    class _FakeVaultIdx:
        available = True

        def compile_injection(self, _q, **_kw):
            return "## Vault\nMust NEVER splice into OAuth.", 20, ["vault:oauth-leak"]

    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: _FakeVaultIdx())
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)

    long_query = (
        "Please explain the complete distributed tokenpak proxy architecture and "
        "request routing invariants across all subscription clients."
    )
    assert len(long_query) >= 50
    oauth_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 256,
            "system": [{"type": "text", "text": "Stable system block for subscription."}],
            "messages": [{"role": "user", "content": long_query}],
        }
    ).encode("utf-8")

    req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={"Authorization": "Bearer sk-ant-oat01-r7-oauth-vault-guard"},
        body=oauth_body,
    )
    res = pipeline.process_request(req, route_policy.get_policy("tokenpak"))
    assert res.request.body == oauth_body
    assert res.vault_injection_text == ""
    assert b"Must NEVER splice" not in res.request.body


def test_r7_p1_direct_inject_vault_context_detects_adapter_from_request_snapshot(
    settings, monkeypatch
):
    """DR-2 R7 P1 #2 + DR-2 R8 P1: direct `vault_bridge.inject_vault_context(...,
    adapter=None, request=req)` must:
    1) Resolve AnthropicAdapter from request.url / request.headers before worker
       submission (NOT fall back to PassthroughAdapter);
    2) Enforce effective SDK cache-marker policy (TOKENPAK_SDK_CACHE_MARKERS=false
       -> vault text injected with ZERO cache_control markers);
    3) Preserve subscription/OAuth request bytes unchanged (zero Vault splice)."""
    from tokenpak.proxy import pipeline, vault_bridge

    class _FakeVaultIdx:
        available = True

        def compile_injection(self, _q, **_kw):
            return "## Vault\nDirect helper snippet.", 16, ["vault:direct"]

    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: _FakeVaultIdx())
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)

    raw_body = json.dumps(
        {
            "model": "claude-sonnet-4-5",
            "max_tokens": 128,
            "system": "Base instructions.",
            "messages": [
                {
                    "role": "user",
                    "content": "Explain vault context injection when calling direct helper with no adapter.",
                }
            ],
        }
    ).encode("utf-8")

    # 1. API-key request with TOKENPAK_SDK_CACHE_MARKERS=false -> text injected, ZERO cache_control markers!
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "false")
    req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={"x-api-key": "sk-ant-api03-direct-r7"},
        body=raw_body,
    )
    new_body, tokens, sources = vault_bridge.inject_vault_context(
        raw_body, adapter=None, request=req
    )
    assert new_body != raw_body
    expected = vault_bridge.count_tokens("## Vault\nDirect helper snippet.")
    assert tokens == expected
    assert sources == ["vault:direct"]
    parsed = json.loads(new_body)
    assert any("Direct helper snippet." in str(b) for b in parsed["system"])
    assert not any(isinstance(b, dict) and "cache_control" in b for b in parsed["system"])

    # 2. API-key request with TOKENPAK_SDK_CACHE_MARKERS=true -> text injected + conflict-safe marker!
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
    marked_body, tokens2, sources2 = vault_bridge.inject_vault_context(
        raw_body, adapter=None, request=req
    )
    assert tokens2 == expected and sources2 == ["vault:direct"]
    parsed_marked = json.loads(marked_body)
    assert parsed_marked["system"][0].get("cache_control") == {"type": "ephemeral"}
    assert "cache_control" not in parsed_marked["system"][1]

    # 3. Subscription/OAuth request -> exact byte preservation, zero Vault splice even with markers ON!
    for sub_hdrs in (
        {"Authorization": "Bearer sk-ant-oat01-direct-vault-oauth"},
        {"Authorization": "Bearer short-tok", "anthropic-beta": "oauth-2025-04-20"},
    ):
        oauth_req = pipeline.ProxyRequest(
            method="POST",
            url=ANTHROPIC,
            headers=sub_hdrs,
            body=raw_body,
        )
        sub_body, sub_tok, sub_src = vault_bridge.inject_vault_context(
            raw_body, adapter=None, request=oauth_req
        )
        assert sub_body == raw_body
        assert sub_tok == 0
        assert sub_src == []


def test_r9_p1_p2_direct_vault_helper_claude_code_preserved_and_requestless_three_state_policy(
    settings, monkeypatch
):
    """DR-2 R9 P1 & P2:
    - P1: direct `vault_bridge.inject_vault_context(..., request=cc_req)` for a
      Claude Code request (API key + X-Claude-Code-Session-Id) MUST return
      unchanged bytes, 0 tokens, and empty sources under BOTH
      TOKENPAK_SDK_CACHE_MARKERS=false and TOKENPAK_SDK_CACHE_MARKERS=true
      (whether adapter is None or explicit AnthropicAdapter()).
    - P2: direct calls — both request-less (`inject_vault_context(body, adapter=AnthropicAdapter())`)
      and request-present (`request=sdk_req`) — MUST preserve three-state
      `cache_markers` policy across legacy (`None`, including explicit
      `features.stable_cache_control_auto: true`), explicit `False`
      (env `false` and v2 default), and explicit `True`."""
    from tokenpak.proxy import pipeline, vault_bridge
    from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter

    class _FakeVaultIdx:
        available = True

        def compile_injection(self, _q, **_kw):
            return "## Vault\nDirect R9 snippet.", 12, ["vault:r9"]

    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: _FakeVaultIdx())
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)

    raw_body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "system": "Stable system prompt",
            "messages": [
                {"role": "user", "content": "Explain the vault architecture in detail please"}
            ],
        }
    ).encode("utf-8")

    # P1: Claude Code API-key request + X-Claude-Code-Session-Id -> byte-exact, 0 tokens, [] sources
    cc_req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={
            "x-api-key": "sk-ant-api03-claude-code-r9",
            "X-Claude-Code-Session-Id": "cc-sess-r9",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        body=raw_body,
    )
    for marker_env in ("false", "true"):
        monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", marker_env)
        for explicit_adapter in (None, AnthropicAdapter()):
            out_body, out_tok, out_src = vault_bridge.inject_vault_context(
                raw_body, adapter=explicit_adapter, request=cc_req
            )
            assert out_body == raw_body, (marker_env, explicit_adapter)
            assert out_tok == 0, (marker_env, explicit_adapter)
            assert out_src == [], (marker_env, explicit_adapter)

    # P2: Three-state cache_markers across BOTH request-less and request-present direct calls
    sdk_req = pipeline.ProxyRequest(
        method="POST",
        url=ANTHROPIC,
        headers={
            "x-api-key": "sk-ant-api03-sdk-r9",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        body=raw_body,
    )

    def _assert_direct_modes(expect_marker: bool, label: str) -> None:
        for mode_name, call_kwargs in (
            ("request-less", {"adapter": AnthropicAdapter(), "request": None}),
            ("request-present", {"adapter": None, "request": sdk_req}),
        ):
            out_body, out_tok, out_src = vault_bridge.inject_vault_context(raw_body, **call_kwargs)
            assert out_tok == vault_bridge.count_tokens("## Vault\nDirect R9 snippet.")
            assert out_src == ["vault:r9"], (label, mode_name)
            parsed = json.loads(out_body)
            assert any("Direct R9 snippet." in str(b) for b in parsed["system"]), (label, mode_name)
            if expect_marker:
                assert parsed["system"][0].get("cache_control") == {"type": "ephemeral"}, (
                    label,
                    mode_name,
                    parsed["system"],
                )
                assert "cache_control" not in parsed["system"][1], (label, mode_name)
            else:
                assert not any(
                    isinstance(b, dict) and "cache_control" in b for b in parsed["system"]
                ), (label, mode_name, parsed["system"])

    # (a) Legacy unmigrated profile (cache_markers=None) -> retains stable-prefix marker
    monkeypatch.delenv("TOKENPAK_SDK_CACHE_MARKERS", raising=False)
    monkeypatch.delenv("TOKENPAK_STABLE_CACHE_CONTROL_AUTO", raising=False)
    settings.parent.mkdir(exist_ok=True)
    settings.write_text("features: {}\n")
    monkeypatch.setattr(config_loader, "_config", None)
    _assert_direct_modes(expect_marker=True, label="legacy-none")

    # (b) Explicit legacy cache enablement (stable_cache_control_auto: true -> cache_markers=None)
    settings.write_text("features:\n  stable_cache_control_auto: true\n")
    monkeypatch.setattr(config_loader, "_config", None)
    _assert_direct_modes(expect_marker=True, label="legacy-explicit-auto-true")

    # (c) Explicit False via v2 profile default (sdk_policy_version: 2 -> cache_markers=False)
    settings.write_text("features:\n  sdk_policy_version: 2\n")
    monkeypatch.setattr(config_loader, "_config", None)
    _assert_direct_modes(expect_marker=False, label="v2-default-false")

    # (d) Explicit False via env (TOKENPAK_SDK_CACHE_MARKERS=false) on legacy profile
    settings.write_text("features: {}\n")
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "false")
    _assert_direct_modes(expect_marker=False, label="env-false")

    # (e) Explicit True via env (TOKENPAK_SDK_CACHE_MARKERS=true) on v2 profile
    settings.write_text("features:\n  sdk_policy_version: 2\n")
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_SDK_CACHE_MARKERS", "true")
    _assert_direct_modes(expect_marker=True, label="env-true")


def test_r7_p2_asgi_repeated_anthropic_beta_merges_consistently_in_planning_and_forwarding(
    settings, monkeypatch
):
    """DR-2 R7 P2: experimental ASGI server_async must merge repeated
    `anthropic-beta` headers consistently across BOTH planning and forwarding
    so an OAuth flag in the second header paired with a short opaque bearer
    stays byte_exact with zero SDK mutations."""
    import asyncio
    import warnings

    import httpx

    from tokenpak.proxy import server_async
    from tokenpak.proxy.server import ProxyServer

    settings.parent.mkdir(exist_ok=True)
    settings.write_text(
        "features:\n  sdk_policy_version: 2\n  sdk_tool_ordering: true\n  sdk_cache_markers: true\n"
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "api.anthropic.com")

    captured: list[dict] = []

    def _mock_upstream(request: httpx.Request) -> httpx.Response:
        captured.append(
            {"url": str(request.url), "body": request.content, "headers": dict(request.headers)}
        )
        return httpx.Response(
            200,
            json={"id": "msg_r7", "usage": {"input_tokens": 10, "output_tokens": 5}},
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_upstream))
    monkeypatch.setattr(server_async, "_client", lambda: mock_client)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    ps = ProxyServer(
        host="127.0.0.1",
        port=0,
        compilation_mode="hybrid",
        request_hook=lambda body, _m, _t: (b'{"mutated": true}', 5, 5, 0),
        intercept_hosts={"api.anthropic.com"},
    )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        app = server_async.create_async_app(ps)

    async def _run():
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                return await client.post(
                    "/v1/messages",
                    content=ANTHROPIC_BODY,
                    headers=[
                        ("content-type", "application/json"),
                        ("authorization", "Bearer short-tok"),
                        ("anthropic-version", "2023-06-01"),
                        ("anthropic-beta", "prompt-caching-2024-07-31"),
                        ("anthropic-beta", "oauth-2025-04-20"),
                    ],
                )
        finally:
            await mock_client.aclose()

    resp = asyncio.run(_run())
    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0]["body"] == ANTHROPIC_BODY
    fwd_beta = {k.lower(): v for k, v in captured[0]["headers"].items()}.get("anthropic-beta", "")
    assert "prompt-caching-2024-07-31" in fwd_beta
    assert "oauth-2025-04-20" in fwd_beta
