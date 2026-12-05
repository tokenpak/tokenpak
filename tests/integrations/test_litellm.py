"""Tests for TokenPak × LiteLLM integration.

These tests do NOT require litellm or an API key — they exercise the
formatter, parser, middleware and proxy handler in isolation, with an
offline stand-in wherever litellm itself would be called.
"""

# The LiteLLM adapter ships in the wheel as tokenpak.sdk.integrations.litellm.
# It imports litellm lazily, so this suite needs neither litellm nor provider
# credentials. It is imported directly below: a moved or broken module must
# fail collection instead of skipping the whole file.
import builtins
import sys
from fractions import Fraction
from types import SimpleNamespace

import pytest

import tokenpak.sdk.integrations.litellm  # noqa: F401


@pytest.mark.parametrize("field", ["tokenpak_budget", "max_tokens"])
@pytest.mark.parametrize(
    "value",
    [
        False,
        [],
        {},
        object(),
        -1,
        1.5,
        Fraction(2**60 + 1, 2**60),
        float("nan"),
        float("inf"),
        10**400,
        "1.0",
    ],
)
def test_budget_conversion_rejects_malformed_values(field, value):
    from tokenpak.sdk.integrations.litellm.parser import extract_budget_from_kwargs

    with pytest.raises(ValueError, match=rf"Invalid field '{field}'"):
        extract_budget_from_kwargs({field: value})


@pytest.mark.parametrize(
    ("explicit", "maximum", "effective"),
    [
        (None, 20, 20),
        (0, 30, 30),
        ("", None, 8000),
        (0, "", 8000),
        ("0", 20, 0),
        (None, "0", 0),
        (Fraction(2**53 + 1), 20, 2**53 + 1),
    ],
)
def test_budget_conversion_preserves_supported_values(explicit, maximum, effective):
    from tokenpak.sdk.integrations.litellm.parser import extract_budget_from_kwargs

    assert (
        extract_budget_from_kwargs({"tokenpak_budget": explicit, "max_tokens": maximum})
        == effective
    )


@pytest.mark.parametrize("entry_point", ["hook", "wrap"])
@pytest.mark.parametrize(
    ("kwargs", "configured", "effective"),
    [
        ({}, 40, 8000),
        ({"tokenpak_budget": 0, "max_tokens": None}, 0, 8000),
        ({"tokenpak_budget": "0", "max_tokens": 20}, 40, 40),
        ({"max_tokens": "0"}, 0, 0),
        ({"max_tokens": 25}, 40, 25),
        ({"tokenpak_budget": Fraction(2**53 + 1)}, 40, 2**53 + 1),
    ],
)
def test_middleware_resolves_exact_budget(entry_point, kwargs, configured, effective):
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

    middleware = TokenPakMiddleware(budget=configured)
    data = {"tokenpak": [_make_block()], **kwargs}
    if entry_point == "hook":
        result = middleware.pre_call_hook(None, None, data, "completion")
        assert result["_tokenpak_meta"]["budget"] == effective
    else:
        result = middleware.wrap_kwargs(**data)
    assert (
        result["messages"][0]["content"].splitlines()[1].startswith(f"BUDGET: {{max:{effective},")
    )


@pytest.mark.parametrize("entry_point", ["hook", "wrap"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("budget", None),
        ("budget", False),
        ("budget", 10**400),
        ("tokenpak_budget", Fraction(2**60 + 1, 2**60)),
        ("max_tokens", float("nan")),
        ("tokenpak[0].compressed_tokens", -1),
        ("tokenpak[0].compressed_tokens", []),
    ],
)
def test_middleware_reports_actionable_validation_errors(entry_point, field, value):
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

    block = _make_block()
    calls = []

    def read():
        calls.append(1)
        yield block

    data = {"tokenpak": SimpleNamespace(list_blocks=read)}
    middleware = TokenPakMiddleware(budget=value if field == "budget" else 40)
    if field.startswith("tokenpak["):
        block.compressed_tokens = value
    elif field == "budget":
        data["tokenpak_budget"] = "0"
    else:
        data[field] = value

    with pytest.raises(ValueError) as caught:
        if entry_point == "hook":
            middleware.pre_call_hook(None, None, data, "completion")
        else:
            middleware.wrap_kwargs(**data)
    assert f"Invalid field '{field}'" in str(caught.value)
    assert calls == ([1] if field.startswith("tokenpak[") else [])


@pytest.mark.parametrize(
    ("first", "second"),
    [(int(sys.float_info.max), 0), (sys.float_info.max, 0.5), (0.5, sys.float_info.max)],
)
def test_formatter_checks_estimated_and_explicit_token_total(first, second):
    from tokenpak.sdk.integrations.litellm.formatter import compile_pack

    blocks = [_make_block(tokens=first), _make_block(tokens=second)]
    with pytest.raises(ValueError, match=r"tokenpak\[1\]\.compressed_tokens.*add up"):
        compile_pack(blocks, compaction="none")


@pytest.mark.parametrize("entry_point", ["compile", "hook", "wrap"])
@pytest.mark.parametrize(
    ("blocks", "field"),
    [
        ([{"content": "\ud800", "slice_id": "given"}], "blocks[0].content"),
        ([{"path": object()}], "blocks[0].path"),
        ([{"type": None}], "blocks[0].type"),
        ([{"ref": None}], "blocks[0].ref"),
        ([{"slice_id": []}], "blocks[0].slice_id"),
        ([{"tokens": True}], "blocks[0].tokens"),
        ([{"tokens": sys.float_info.max}, {"tokens": None}], "blocks[1].tokens"),
        ([{"tokens": 0}, {"tokens": sys.float_info.max}], "blocks[1].tokens"),
    ],
)
def test_raw_pack_callers_report_original_field_names(entry_point, blocks, field):
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware, compile_pack

    pack = {"blocks": blocks}
    middleware = TokenPakMiddleware()
    with pytest.raises(ValueError) as exc:
        if entry_point == "compile":
            compile_pack(pack)
        elif entry_point == "hook":
            middleware.pre_call_hook(None, None, {"tokenpak": pack}, "completion")
        else:
            middleware.wrap_kwargs(tokenpak=pack)
    assert f"Invalid field 'tokenpak.{field}': expected " in str(exc.value)


@pytest.mark.filterwarnings("error:overflow encountered:RuntimeWarning")
@pytest.mark.parametrize("dtype", ["float16", "float32"])
@pytest.mark.parametrize("entry_point", ["hook", "wrap"])
@pytest.mark.parametrize("field", ["tokenpak_budget", "max_tokens", "budget"])
@pytest.mark.parametrize("value", [80, 1.5, float("inf")])
def test_numpy_middleware_budget(dtype, entry_point, field, value):
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

    numpy = pytest.importorskip("numpy", minversion="2.0")
    budget = getattr(numpy, dtype)(value)
    blocks = [_make_block(tokens=getattr(numpy, dtype)(8.5))]
    middleware = TokenPakMiddleware(budget=budget if field == "budget" else 50)
    data = {"tokenpak": blocks}
    if field == "budget":
        data["tokenpak_budget"] = "0"
    else:
        data[field] = budget

    def call_middleware():
        if entry_point == "hook":
            return middleware.pre_call_hook(None, None, data, "completion")
        return middleware.wrap_kwargs(**data)

    if value == 80:
        result = call_middleware()
        assert result["messages"][0]["content"].splitlines()[1] == "BUDGET: {max:80, used:8}"
        if entry_point == "hook":
            assert result["_tokenpak_meta"]["budget"] == 80
    else:
        with pytest.raises(ValueError, match=rf"Invalid field '{field}': expected "):
            call_middleware()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_block(path="docs/intro.md", content="This is the content of the intro.", tokens=10):
    return SimpleNamespace(
        path=path,
        compressed_content=content,
        content=content,
        file_type="markdown",
        quality_score=1.0,
        compressed_tokens=tokens,
        raw_tokens=tokens,
        slice_id="",
    )


# ---------------------------------------------------------------------------
# formatter.py
# ---------------------------------------------------------------------------


class TestFormatter:
    def test_blocks_to_messages_basic(self):
        from tokenpak.sdk.integrations.litellm.formatter import blocks_to_messages

        blocks = [_make_block()]
        messages = blocks_to_messages(blocks, budget=8000)

        assert len(messages) >= 1
        system = messages[0]
        assert system["role"] == "system"
        assert "TOKPAK:1" in system["content"]

    def test_blocks_to_messages_appends_existing(self):
        from tokenpak.sdk.integrations.litellm.formatter import blocks_to_messages

        blocks = [_make_block()]
        existing = [{"role": "user", "content": "Hello"}]
        messages = blocks_to_messages(blocks, existing_messages=existing)

        roles = [m["role"] for m in messages]
        assert roles[0] == "system"
        assert "user" in roles

    def test_blocks_to_messages_skips_existing_system(self):
        from tokenpak.sdk.integrations.litellm.formatter import blocks_to_messages

        blocks = [_make_block()]
        existing = [
            {"role": "system", "content": "Old system prompt"},
            {"role": "user", "content": "Hello"},
        ]
        messages = blocks_to_messages(blocks, existing_messages=existing)
        # Only one system message (the compiled tokenpak)
        system_msgs = [m for m in messages if m["role"] == "system"]
        assert len(system_msgs) == 1
        assert "TOKPAK:1" in system_msgs[0]["content"]

    def test_compile_pack_from_list(self):
        from tokenpak.sdk.integrations.litellm.formatter import compile_pack

        blocks = [_make_block(), _make_block(path="docs/api.md", content="API reference")]
        messages = compile_pack(blocks, budget=4000)
        assert messages[0]["role"] == "system"
        assert "TOKPAK:1" in messages[0]["content"]

    def test_compile_pack_from_dict(self):
        from tokenpak.sdk.integrations.litellm.formatter import compile_pack

        pack_dict = {
            "version": "1.0",
            "blocks": [
                {"ref": "intro", "type": "text", "content": "Intro content.", "tokens": 5},
            ],
        }
        messages = compile_pack(pack_dict)
        assert messages[0]["role"] == "system"
        assert "TOKPAK:1" in messages[0]["content"]

    def test_compaction_aggressive_truncates(self):
        from tokenpak.sdk.integrations.litellm.formatter import blocks_to_messages

        long_content = "word " * 10000  # ~50k chars
        blocks = [_make_block(content=long_content, tokens=12500)]
        messages = blocks_to_messages(blocks, budget=100, compaction="aggressive")
        system = messages[0]["content"]
        # Should be truncated; content in TOKPAK block should be short
        assert len(system) < len(long_content)


# ---------------------------------------------------------------------------
# parser.py
# ---------------------------------------------------------------------------


class TestParser:
    def test_explicit_tokenpak_kwarg(self):
        from tokenpak.sdk.integrations.litellm.parser import parse_tokenpak_request

        fake_pack = object()
        pack, cleaned = parse_tokenpak_request({"model": "gpt-4", "tokenpak": fake_pack})
        assert pack is fake_pack
        assert "tokenpak" not in cleaned

    def test_message_content_auto_detect(self):
        from tokenpak.sdk.integrations.litellm.parser import parse_tokenpak_request

        pack_data = {"version": "1.0", "blocks": []}
        kwargs = {
            "model": "gpt-4",
            "messages": [
                {"role": "user", "content": {"type": "tokenpak", "pack": pack_data}},
            ],
        }
        pack, cleaned = parse_tokenpak_request(kwargs)
        assert pack == pack_data
        # The tokenpak message should have been removed
        assert all(
            not (isinstance(m.get("content"), dict) and m["content"].get("type") == "tokenpak")
            for m in cleaned.get("messages", [])
        )

    def test_no_tokenpak_returns_none(self):
        from tokenpak.sdk.integrations.litellm.parser import parse_tokenpak_request

        kwargs = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]}
        pack, cleaned = parse_tokenpak_request(kwargs)
        assert pack is None
        assert cleaned["messages"][0]["content"] == "Hi"

    def test_existing_tokpak_wire_format_passthrough(self):
        from tokenpak.sdk.integrations.litellm.parser import parse_tokenpak_request

        wire = "TOKPAK:1\nBUDGET: {max:8000, used:100}\nBLOCKS: 1\n---\n[REF: x]\ncontent\n---"
        kwargs = {
            "model": "gpt-4",
            "messages": [{"role": "system", "content": wire}],
        }
        pack, cleaned = parse_tokenpak_request(kwargs)
        assert pack is None  # Already compiled — pass through

    def test_extract_budget_default(self):
        from tokenpak.sdk.integrations.litellm.parser import extract_budget_from_kwargs

        assert extract_budget_from_kwargs({}) == 8000

    def test_extract_budget_override(self):
        from tokenpak.sdk.integrations.litellm.parser import extract_budget_from_kwargs

        assert extract_budget_from_kwargs({"tokenpak_budget": 4000}) == 4000

    def test_extract_compaction_default(self):
        from tokenpak.sdk.integrations.litellm.parser import extract_compaction_from_kwargs

        assert extract_compaction_from_kwargs({}) == "balanced"

    def test_extract_compaction_override(self):
        from tokenpak.sdk.integrations.litellm.parser import extract_compaction_from_kwargs

        assert extract_compaction_from_kwargs({"tokenpak_compaction": "aggressive"}) == "aggressive"

    def test_invalid_compaction_falls_back(self):
        from tokenpak.sdk.integrations.litellm.parser import extract_compaction_from_kwargs

        assert extract_compaction_from_kwargs({"tokenpak_compaction": "unknown"}) == "balanced"


# ---------------------------------------------------------------------------
# middleware.py
# ---------------------------------------------------------------------------


class TestTokenPakMiddleware:
    def test_init_default(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        mw = TokenPakMiddleware()
        assert mw.compaction == "balanced"
        assert mw.budget == 8000

    def test_invalid_compaction_raises(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        with pytest.raises(ValueError):
            TokenPakMiddleware(compaction="invalid")

    def test_wrap_kwargs_compiles_pack(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        mw = TokenPakMiddleware()
        blocks = [_make_block()]
        result = mw.wrap_kwargs(model="gpt-4", tokenpak=blocks)

        assert "tokenpak" not in result
        assert "messages" in result
        assert result["messages"][0]["role"] == "system"
        assert "TOKPAK:1" in result["messages"][0]["content"]

    def test_wrap_kwargs_no_tokenpak_passthrough(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        mw = TokenPakMiddleware()
        kwargs = {"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]}
        result = mw.wrap_kwargs(**kwargs)
        assert result == kwargs

    def test_pre_call_hook_injects_messages(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        mw = TokenPakMiddleware()
        blocks = [_make_block()]
        data = {"model": "gpt-4", "tokenpak": blocks}
        result = mw.pre_call_hook(None, None, data, "completion")

        assert "tokenpak" not in result
        assert result["messages"][0]["role"] == "system"

    def test_post_call_hook_attaches_stats(self):
        from tokenpak.sdk.integrations.litellm.middleware import TokenPakMiddleware

        mw = TokenPakMiddleware()
        blocks = [_make_block()]
        data = {"model": "gpt-4", "tokenpak": blocks}
        processed = mw.pre_call_hook(None, None, data, "completion")

        # Simulate a response object
        response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=150))
        mw.post_call_success_hook(processed, None, response)

        assert hasattr(response, "tokenpak_stats")
        assert "compile_ms" in response.tokenpak_stats
        assert "budget" in response.tokenpak_stats


# ---------------------------------------------------------------------------
# proxy.py
# ---------------------------------------------------------------------------


class TestProxyHandler:
    def test_missing_tokenpak_returns_error(self):
        import asyncio

        from tokenpak.sdk.integrations.litellm.proxy import ProxyHandler

        handler = ProxyHandler()

        async def run():
            return await handler.handle({"model": "gpt-4"})

        result = asyncio.run(run())
        assert "error" in result
        assert result["error"]["status"] == 400

    def test_missing_litellm_returns_install_hint(self, monkeypatch):
        import asyncio

        from tokenpak.sdk.integrations.litellm import ProxyHandler

        monkeypatch.setitem(sys.modules, "litellm", None)
        result = asyncio.run(ProxyHandler().handle({"tokenpak": {"blocks": []}}))

        assert result == {
            "error": {
                "status": 500,
                "message": "litellm is not installed. Run: pip install tokenpak[integrations-litellm]",
            }
        }

    @pytest.mark.parametrize(
        ("error_type", "missing_name"),
        [
            (ImportError, None),
            (ModuleNotFoundError, "litellm.internal"),
            (ModuleNotFoundError, "transitive_dependency"),
        ],
        ids=["import-error", "nested-module", "transitive-dependency"],
    )
    def test_litellm_import_failure_returns_safe_error(
        self, monkeypatch, caplog, error_type, missing_name
    ):
        import asyncio

        from tokenpak.sdk.integrations.litellm import ProxyHandler

        original_import = builtins.__import__
        private_path = "/private/example/litellm.py"
        private_value = "private-import-detail"

        def failing_import(name, *args, **kwargs):
            if name == "litellm":
                raise error_type(private_value, name=missing_name, path=private_path)
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", failing_import)
        result = asyncio.run(ProxyHandler().handle({"tokenpak": {"blocks": []}}))

        assert result == {
            "error": {"status": 500, "message": "LiteLLM is installed but failed to import."}
        }
        assert f"LiteLLM import failed ({error_type.__name__})" in caplog.messages
        assert private_value not in caplog.text
        assert private_path not in caplog.text
        if missing_name:
            assert missing_name not in caplog.text
        assert all(record.exc_info is None for record in caplog.records)

    def test_process_forwards_compiled_messages_to_litellm(self, monkeypatch):
        """With an offline stand-in for litellm, the compiled pack is forwarded
        and compile stats are attached to the response. No network, no keys."""
        import asyncio

        calls = []

        async def fake_acompletion(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=42))

        monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(acompletion=fake_acompletion))

        from tokenpak.sdk.integrations.litellm.proxy import ProxyHandler

        handler = ProxyHandler(temperature=0)
        pack = {
            "version": "1.0",
            "blocks": [
                {"ref": "intro", "type": "text", "content": "Intro content.", "tokens": 5},
            ],
        }

        async def run():
            return await handler._process(
                {
                    "model": "gpt-4",
                    "tokenpak": pack,
                    "tokenpak_budget": 4000,
                    "messages": [{"role": "user", "content": "Summarise"}],
                }
            )

        response = asyncio.run(run())

        assert len(calls) == 1
        sent = calls[0]
        assert sent["model"] == "gpt-4"
        assert sent["temperature"] == 0
        assert "tokenpak" not in sent
        assert "tokenpak_budget" not in sent
        assert sent["messages"][0]["role"] == "system"
        assert "TOKPAK:1" in sent["messages"][0]["content"]
        assert sent["messages"][-1] == {"role": "user", "content": "Summarise"}
        assert response.tokenpak_stats["budget"] == 4000
        assert response.tokenpak_stats["prompt_tokens"] == 42

    def test_process_maps_litellm_failure_to_502(self, monkeypatch):
        """A provider-side error from litellm surfaces as a 502, not a crash."""
        import asyncio

        async def failing_acompletion(**kwargs):
            raise RuntimeError("synthetic upstream failure")

        monkeypatch.setitem(
            sys.modules, "litellm", SimpleNamespace(acompletion=failing_acompletion)
        )

        from tokenpak.sdk.integrations.litellm.proxy import ProxyHandler

        handler = ProxyHandler()

        async def run():
            return await handler._process(
                {"model": "gpt-4", "tokenpak": {"version": "1.0", "blocks": []}}
            )

        result = asyncio.run(run())
        assert result["error"]["status"] == 502
        assert "synthetic upstream failure" in result["error"]["message"]
