"""Client effort labels remain distinct in telemetry and forecasts."""

import json

import pytest

from tokenpak.proxy.server import _provider_usage_observation
from tokenpak.proxy.spend_guard.session_state import _reasoning_effort_cell


@pytest.mark.parametrize(
    "effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
)
@pytest.mark.parametrize("field", ["reasoning_effort", "reasoning", "output_config"])
def test_request_effort_labels(effort, field):
    body = {field: effort if field == "reasoning_effort" else {"effort": effort}}
    wire = json.dumps(body).encode()
    observation = _provider_usage_observation(
        "openai", {"input_tokens": 2, "output_tokens": 3}, wire
    )
    assert observation["reasoning_effort"] == effort
    assert observation["reasoning_effort_source"] == "request_body"
    assert observation["reasoning_effort_raw"] == effort
    assert json.loads(wire) == body
    assert _reasoning_effort_cell(effort, effort, "request_body") == (effort, False)


@pytest.mark.parametrize("effort", ["none", "minimal", "xhigh", "max", "ultra"])
def test_provider_and_legacy_effort_labels(effort):
    observation = _provider_usage_observation(
        "openai", {"input_tokens": 2, "output_tokens": 3, "reasoning_effort": effort}, b"{}"
    )
    assert observation["reasoning_effort"] == effort
    assert observation["reasoning_effort_raw"] == effort
    assert observation["reasoning_effort_source"] == "provider_usage_object"
    assert _reasoning_effort_cell("", effort, "request_body_unrecognized") == (effort, False)
    assert _reasoning_effort_cell("", effort, "provider_usage_object_unrecognized") == (
        effort,
        False,
    )
    assert _reasoning_effort_cell("high", effort, "request_body_unrecognized") == ("unknown", True)


def test_unknown_effort_stays_raw():
    observation = _provider_usage_observation("openai", {}, b'{"reasoning_effort":"future"}')
    assert observation["reasoning_effort"] == ""
    assert observation["reasoning_effort_raw"] == "future"
    assert observation["reasoning_effort_source"] == "request_body_unrecognized"
    assert _reasoning_effort_cell("", "future", "request_body_unrecognized") == ("unknown", True)


def test_unknown_provider_effort_retains_precedence_and_raw_provenance():
    observation = _provider_usage_observation(
        "openai",
        {"input_tokens": 2, "output_tokens": 3, "reasoning_effort": "future"},
        b'{"reasoning_effort":"high"}',
    )
    assert observation["reasoning_effort"] == ""
    assert observation["reasoning_effort_raw"] == "future"
    assert observation["reasoning_effort_source"] == "provider_usage_object_unrecognized"
