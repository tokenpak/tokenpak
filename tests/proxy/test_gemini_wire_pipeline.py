# SPDX-License-Identifier: Apache-2.0
"""Tests for Google/Gemini wire-side proxy pipeline compatibility:

1. ``GoogleGenerativeAIAdapter.inject_system_context`` (schema-valid, no ``stream``/``model``)
2. ``GoogleGenerativeAIAdapter.detect`` for ``/v1/models/*:<op>`` paths
3. ``capsule_integration._estimate_tokens`` and ``CapsuleBuilder.process`` on Gemini ``contents``
4. ``classify_message_risk`` for Gemini ``parts`` (functionCall / functionResponse / protected)
"""

from __future__ import annotations

import json

from tokenpak.companion.capsules.builder import CapsuleBuilder
from tokenpak.proxy.adapters import build_default_registry
from tokenpak.proxy.adapters.google_adapter import GoogleGenerativeAIAdapter
from tokenpak.proxy.capsule_integration import _estimate_tokens
from tokenpak.proxy.request_pipeline import classify_message_risk


class TestGoogleAdapterSystemInjection:
    def setup_method(self):
        self.adapter = GoogleGenerativeAIAdapter()

    def test_injects_into_absent_system_instruction_without_adding_stream_or_model(self):
        raw = {
            "contents": [{"role": "user", "parts": [{"text": "Explain caching"}]}],
            "generationConfig": {"temperature": 0.2},
        }
        out = self.adapter.inject_system_context(json.dumps(raw).encode("utf-8"), "VAULT CONTEXT")
        parsed = json.loads(out)
        assert "stream" not in parsed
        assert "model" not in parsed
        assert parsed["contents"] == raw["contents"]
        assert parsed["generationConfig"] == raw["generationConfig"]
        assert parsed["systemInstruction"] == {"parts": [{"text": "VAULT CONTEXT"}]}

    def test_appends_to_existing_system_instruction_parts_preserving_original(self):
        raw = {
            "systemInstruction": {"parts": [{"text": "Be concise."}]},
            "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
        }
        out = self.adapter.inject_system_context(json.dumps(raw).encode("utf-8"), "PAK BLOCK")
        parsed = json.loads(out)
        assert "stream" not in parsed
        assert parsed["systemInstruction"]["parts"] == [
            {"text": "Be concise."},
            {"text": "PAK BLOCK"},
        ]

    def test_converts_string_system_instruction_cleanly(self):
        raw = {
            "systemInstruction": "Base prompt",
            "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
        }
        out = self.adapter.inject_system_context(json.dumps(raw).encode("utf-8"), "INJECTED")
        parsed = json.loads(out)
        assert "stream" not in parsed
        assert parsed["systemInstruction"] == {
            "parts": [{"text": "Base prompt"}, {"text": "INJECTED"}]
        }

    def test_fail_open_on_empty_injection_or_invalid_json(self):
        raw_bytes = b'{"contents": []}'
        assert self.adapter.inject_system_context(raw_bytes, "") == raw_bytes
        assert self.adapter.inject_system_context(b"{not-json", "CTX") == b"{not-json"
        assert self.adapter.inject_system_context(b"[1, 2]", "CTX") == b"[1, 2]"


class TestGoogleAdapterDetect:
    def test_detects_v1_gemini_operations_via_registry(self):
        registry = build_default_registry()
        for path in (
            "/v1/models/gemini-2.5-pro:generateContent",
            "/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            "/v1/models/gemini-2.5-flash:countTokens",
            "/v1beta/models/gemini-2.5-pro:generateContent",
        ):
            adapter = registry.detect(path=path, headers={}, body=b'{"contents": []}')
            assert adapter.source_format == "google-generative-ai", path

    def test_does_not_steal_anthropic_or_openai_routes(self):
        registry = build_default_registry()
        anth = registry.detect(
            path="/v1/messages",
            headers={"x-api-key": "sk-ant-test"},
            body=b'{"model": "claude-sonnet-4-6", "messages": []}',
        )
        assert anth.source_format == "anthropic-messages"
        oai = registry.detect(
            path="/v1/chat/completions",
            headers={"authorization": "Bearer sk-test"},
            body=b'{"model": "gpt-4o", "messages": []}',
        )
        assert oai.source_format == "openai-chat"


class TestGeminiCapsuleSupport:
    def test_estimate_tokens_counts_gemini_contents_and_system_instruction(self):
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": "S" * 400}]},
                "contents": [
                    {"role": "user", "parts": [{"text": "U" * 800}]},
                    {"role": "model", "parts": [{"text": "M" * 400}]},
                ],
            }
        ).encode("utf-8")
        assert _estimate_tokens(body) == 400

    def test_classify_message_risk_handles_gemini_parts(self):
        assert (
            classify_message_risk({"parts": [{"functionCall": {"name": "read_file", "args": {}}}]})
            == "config"
        )
        assert (
            classify_message_risk(
                {"parts": [{"functionResponse": {"name": "read_file", "response": {}}}]}
            )
            == "config"
        )
        assert classify_message_risk({"parts": [{"text": "```python\nx = 1\n```"}]}) == "code"
        assert (
            classify_message_risk({"parts": [{"text": "Simple prose narrative paragraph."}]})
            == "narrative"
        )

    def test_capsule_builder_preserves_role_bearing_gemini_turns_and_compresses_roleless_narrative(
        self,
    ):
        long_prose = ("This is a detailed narrative background sentence for context. " * 40).strip()
        body = json.dumps(
            {
                "contents": [
                    # Role-less narrative context outside hot window -> eligible
                    {"parts": [{"text": long_prose}]},
                    # Role-bearing turn outside hot window -> must stay untouched
                    {"role": "user", "parts": [{"text": long_prose}]},
                    # Tool call block outside hot window -> must stay untouched
                    {"parts": [{"functionCall": {"name": "search", "args": {"q": long_prose}}}]},
                    # Hot window trailing turns
                    {"role": "user", "parts": [{"text": "turn 1"}]},
                    {"role": "model", "parts": [{"text": "reply 1"}]},
                    {"role": "user", "parts": [{"text": "turn 2"}]},
                    {"role": "model", "parts": [{"text": "reply 2"}]},
                ]
            }
        ).encode("utf-8")
        builder = CapsuleBuilder(enabled=True, min_block_chars=200, hot_window=4)
        out_bytes, stats = builder.process(body)
        assert stats["blocks_capsulized"] == 1
        out = json.loads(out_bytes)
        assert out["contents"][0]["parts"][0]["text"] != long_prose
        assert out["contents"][1]["parts"][0]["text"] == long_prose
        assert out["contents"][2]["parts"][0]["functionCall"]["args"]["q"] == long_prose
