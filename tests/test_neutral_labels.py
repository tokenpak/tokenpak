"""Check the public examples and defaults affected by the label cleanup."""

from tokenpak.cli.fleet import interactive_add_machine
from tokenpak.core.runtime.cache_spec import CacheMode, Provider, default_cache_mode
from tokenpak.telemetry.attribution import AGENT_EMOJI


def test_blank_machine_name_cancels_after_neutral_examples(monkeypatch):
    prompts = []

    def cancel(prompt):
        prompts.append(prompt)
        return "  "

    monkeypatch.setattr("builtins.input", cancel)
    assert interactive_add_machine([]) is None
    assert len(prompts) == 1
    assert "laptop" in prompts[0] and "desktop" in prompts[0]


def test_attribution_has_only_generic_builtin_sources():
    assert set(AGENT_EMOJI) == {"unknown", "localhost"}


def test_cache_mode_order_keeps_the_explicit_provider_default():
    assert default_cache_mode(Provider.ANTHROPIC) == CacheMode.BLOCK_EXPLICIT
