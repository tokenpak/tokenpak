"""Plugin, installation and direct text envelope behavior in embedding apps."""

import logging
from types import SimpleNamespace

import pytest

from tokenpak.compression.wire import make_slice_id, pack
from tokenpak.sdk import _pro_hooks as hooks
from tokenpak.sdk import registry


def test_plugin_failure_diagnostics_and_detached_command_records(monkeypatch, caplog):
    monkeypatch.setattr(hooks, "_cli_commands", {})

    def fail():
        raise LookupError("private configuration detail")

    def register():
        hooks.register_cli_command("audit", "Inspect cost", register)

    monkeypatch.setattr(
        hooks.importlib.metadata,
        "entry_points",
        lambda **kwargs: [
            SimpleNamespace(name="failing", load=fail),
            SimpleNamespace(name="valid", load=lambda: SimpleNamespace(register=register)),
        ],
    )
    with caplog.at_level(logging.DEBUG, logger=hooks.__name__):
        hooks._load_plugins()
    assert "LookupError" in caplog.text and "private configuration detail" not in caplog.text
    copied = hooks.get_cli_commands()
    copied["audit"]["desc"] = "new"
    assert hooks.get_cli_commands()["audit"] == {"desc": "Inspect cost", "fn": register}


def test_pack_handles_sparse_source_objects():
    for data in [
        SimpleNamespace(source_type="file", source_id="src/api.py"),
        {"source_type": "file", "source_id": "src/api.py"},
    ]:
        wire = pack([{"content": "text", "provenance": data}], budget=40)
        assert "[SOURCE: file:src/api.py]" in wire
        assert "[VERSION:" not in wire
    wire = pack([{"content": "text", "provenance": SimpleNamespace(source_version=23)}], budget=40)
    assert "[VERSION: 23]" in wire


@pytest.mark.parametrize("field", ["content", "ref"])
@pytest.mark.parametrize("bad", [None, 8, [], "\ud800"])
def test_slice_id_requires_a_well_formed_source(field, bad):
    values = {"content": "test", "ref": "file.py", field: bad}
    with pytest.raises(ValueError, match=field):
        make_slice_id(**values)
    with pytest.raises(ValueError, match=field):
        pack([values], 20)


def test_platform_detection_with_no_console_and_explicit_overrides(monkeypatch):
    for name in ("OPENCLAW_GATEWAY_URL", "OPENCLAW_HOST", "TERM_PROGRAM", "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(registry.sys, "stdin", None)
    assert registry.detect_platform() == "cron"
    monkeypatch.setenv("TERM_PROGRAM", "cursor")
    assert registry.detect_platform() == "ide"
    assert registry.get_adapter().__class__.__name__ == "GenericAdapter"
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    assert registry.detect_platform() == "claude_cli"
    assert registry.get_adapter().__class__.__name__ == "ClaudeCLIAdapter"


def test_setup_uses_cli_backend_without_exiting_the_host(monkeypatch):
    from tokenpak.cli.commands import install

    called = []

    def run(args):
        called.append((args.mode, args.proxy_url, args.systemd))
        if len(called) > 1:
            raise SystemExit(1)

    monkeypatch.setattr(install, "run_install_cmd", run)
    result = registry.setup_platform("claude_cli", proxy_url="http://example.test", mode="proxy")
    assert result == {"platform": "claude_cli", "status": "configured"}
    assert called == [("proxy", "http://example.test", False)]
    assert "error" in registry.setup_platform("claude_cli")
    assert "error" in registry.setup_platform("missing")
