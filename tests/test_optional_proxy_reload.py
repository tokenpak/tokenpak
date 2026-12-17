# SPDX-License-Identifier: Apache-2.0
"""Exercise optional reload support without signalling a real process."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.dashboard import settings_persistence as settings
from tokenpak.proxy.adapters import embedding_router as embeddings
from tokenpak.proxy.adapters import ollama_embedding_adapter as ollama


def test_router_can_start_and_refresh_without_sighup(monkeypatch):
    monkeypatch.setattr(embeddings, "signal", SimpleNamespace(signal=Mock()))
    monkeypatch.setenv("TOKENPAK_OLLAMA_URL", "http://localhost:11434")
    router = embeddings.EmbeddingRouter()
    assert router.resolve_model("nomic-embed-text")[1].source_format == "ollama-embeddings"
    assert router.discover_providers()
    embeddings.signal.signal.assert_not_called()


def test_reload_registers_and_rediscovers_on_supported_hosts(monkeypatch):
    register = Mock()
    monkeypatch.setattr(embeddings, "signal", SimpleNamespace(SIGHUP=1, signal=register))
    monkeypatch.setenv("TOKENPAK_OLLAMA_URL", "http://localhost:11434")
    router = embeddings.EmbeddingRouter()
    register.assert_called_once_with(1, router._handle_sighup)
    refresh = Mock()
    monkeypatch.setattr(router, "discover_providers", refresh)
    register.call_args.args[1](1, None)
    refresh.assert_called_once_with()


@pytest.mark.parametrize("error", [ValueError("worker thread"), OSError("unavailable")])
def test_signal_registration_failure_keeps_discovery(monkeypatch, error):
    register = Mock(side_effect=error)
    monkeypatch.setattr(embeddings, "signal", SimpleNamespace(SIGHUP=1, signal=register))
    monkeypatch.setenv("TOKENPAK_OLLAMA_URL", "http://localhost:11434")
    assert embeddings.EmbeddingRouter().available_providers


@pytest.mark.parametrize(
    "supported,pid,expected",
    [
        (False, "321", False),
        (True, "321", True),
        (True, "bad", False),
        (True, "0", False),
        (True, "-1", False),
        (True, "9" * 400, False),
    ],
)
def test_setting_persists_with_optional_reload(monkeypatch, tmp_path, supported, pid, expected):
    path = tmp_path / "tokenpak.env"
    pid_path = tmp_path / "proxy.pid"
    pid_path.write_text(pid)
    monkeypatch.setattr(settings, "_proxy_pid_path", lambda: pid_path)
    monkeypatch.setattr(settings, "signal", SimpleNamespace(**({"SIGHUP": 1} if supported else {})))
    send = Mock()
    monkeypatch.setattr(settings.os, "kill", send)
    assert settings.write_settings({"TOKENPAK_MODE": "hybrid"}, path=path) == (True, [])
    assert settings.read_env_file(path)["TOKENPAK_MODE"] == "hybrid"
    if expected:
        send.assert_called_once_with(321, 1)
    else:
        send.assert_not_called()


def test_settings_survive_a_missing_or_stopped_proxy(monkeypatch, tmp_path):
    pid_path = tmp_path / "proxy.pid"
    path = tmp_path / "tokenpak.env"
    monkeypatch.setattr(settings, "_proxy_pid_path", lambda: pid_path)
    monkeypatch.setattr(settings, "signal", SimpleNamespace(SIGHUP=1))
    send = Mock(side_effect=ProcessLookupError("stopped"))
    monkeypatch.setattr(settings.os, "kill", send)
    assert settings.write_settings({"TOKENPAK_MODE": "hybrid"}, path=path) == (True, [])
    pid_path.write_text("432")
    assert settings.write_settings({"TOKENPAK_BUDGET_TOTAL": "100"}, path=path) == (True, [])
    send.assert_not_called()
    assert settings.write_settings({"TOKENPAK_MODE": "hybrid"}, path=path) == (True, [])
    send.assert_called_once_with(432, 1)


@pytest.mark.parametrize("url", ["", "  ", "http://localhost:11434", " http://localhost:11434 "])
def test_explicit_ollama_setting_avoids_discovery_request(monkeypatch, url):
    monkeypatch.setenv("TOKENPAK_OLLAMA_URL", url)
    probe = Mock()
    monkeypatch.setattr(ollama, "urlopen", probe)
    adapter = ollama.OllamaEmbeddingAdapter()
    assert adapter.is_available() == bool(url.strip())
    assert adapter.get_default_upstream() == url.strip()
    probe.assert_not_called()


def test_unset_ollama_setting_probes_and_closes_response(monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.delenv("TOKENPAK_OLLAMA_URL", raising=False)
    response = MagicMock()
    probe = Mock(side_effect=[response, OSError("not running")])
    monkeypatch.setattr(ollama, "urlopen", probe)
    adapter = ollama.OllamaEmbeddingAdapter()
    assert adapter.is_available()
    probe.assert_called_once_with("http://localhost:11434/v1/models", timeout=2)
    response.__exit__.assert_called_once()
    assert not adapter.is_available()
