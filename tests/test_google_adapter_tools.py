"""Tests for Google adapter function calling translation."""

from __future__ import annotations

import json

import httpx
import pytest

from tokenpak.proxy.adapters import GoogleGenerativeAIAdapter
from tokenpak.proxy.adapters.canonical import CanonicalRequest


@pytest.fixture
def send_tools():
    """Capture adapter output at a mock HTTP boundary, without provider access.

    This characterizes serialization, not Google's acceptance of the schema.
    """

    def send(tools):
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="You are helpful.",
            messages=[{"role": "user", "content": "Hello"}],
            tools=tools,
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )
        requests = []

        def capture(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"candidates": []})

        with httpx.Client(transport=httpx.MockTransport(capture), trust_env=False) as client:
            response = client.post(
                "https://google.invalid/v1beta/models/gemini-2-flash:generateContent",
                content=GoogleGenerativeAIAdapter().denormalize(canonical),
                headers={"Content-Type": "application/json"},
            )
        assert response.status_code == 200
        assert len(requests) == 1
        return requests[0]

    return send


class TestGoogleAdapterFunctionCalling:
    """Google adapter function calling: OpenAI and Anthropic tools → functionDeclarations."""

    def setup_method(self):
        self.adapter = GoogleGenerativeAIAdapter()

    # --- basic translation --------------------------------------------------

    def test_openai_tool_translates_to_function_declarations(self):
        """OpenAI tool format → Google functionDeclarations."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="You are helpful.",
            messages=[{"role": "user", "content": "Hello"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather for a city",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string", "description": "City name"},
                            },
                            "required": ["location"],
                        },
                    },
                }
            ],
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )

        result = self.adapter.denormalize(canonical)
        payload = json.loads(result)

        assert "tools" in payload
        assert len(payload["tools"]) == 1
        fd = payload["tools"][0]["functionDeclarations"]
        assert len(fd) == 1
        assert fd[0]["name"] == "get_weather"
        assert fd[0]["description"] == "Get weather for a city"
        assert fd[0]["parameters"]["type"] == "OBJECT"
        assert fd[0]["parameters"]["properties"]["location"]["type"] == "STRING"
        assert fd[0]["parameters"]["properties"]["location"]["description"] == "City name"
        assert fd[0]["parameters"]["required"] == ["location"]

    def test_anthropic_tool_translates_to_function_declarations(self):
        """Anthropic input_schema tool format → Google functionDeclarations."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="You are helpful.",
            messages=[{"role": "user", "content": "Hello"}],
            tools=[
                {
                    "name": "search_db",
                    "description": "Search the database",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["query"],
                    },
                }
            ],
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )

        result = self.adapter.denormalize(canonical)
        payload = json.loads(result)

        fd = payload["tools"][0]["functionDeclarations"]
        assert fd[0]["name"] == "search_db"
        assert fd[0]["description"] == "Search the database"
        assert fd[0]["parameters"]["type"] == "OBJECT"
        assert fd[0]["parameters"]["properties"]["query"]["type"] == "STRING"
        assert fd[0]["parameters"]["properties"]["limit"]["type"] == "INTEGER"
        assert fd[0]["parameters"]["required"] == ["query"]

    def test_multiple_tools_all_translated(self):
        """Multiple tools produce multiple functionDeclarations in a single tools entry."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="",
            messages=[{"role": "user", "content": "Go"}],
            tools=[
                {
                    "type": "function",
                    "function": {"name": "fn_a", "parameters": {"type": "object"}},
                },
                {
                    "type": "function",
                    "function": {"name": "fn_b", "parameters": {"type": "object"}},
                },
            ],
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )

        result = self.adapter.denormalize(canonical)
        payload = json.loads(result)

        fd = payload["tools"][0]["functionDeclarations"]
        assert len(fd) == 2
        assert {d["name"] for d in fd} == {"fn_a", "fn_b"}

    # --- schema type mapping ------------------------------------------------

    def test_schema_types_uppercased(self):
        """All JSON Schema primitive types map to Google uppercase equivalents."""
        schema = {
            "type": "object",
            "properties": {
                "a_string": {"type": "string"},
                "a_number": {"type": "number"},
                "an_integer": {"type": "integer"},
                "a_boolean": {"type": "boolean"},
                "an_array": {"type": "array", "items": {"type": "string"}},
            },
        }
        frozen = self.adapter._freeze_schema_for_google(schema)
        assert frozen["type"] == "OBJECT"
        assert frozen["properties"]["a_string"]["type"] == "STRING"
        assert frozen["properties"]["a_number"]["type"] == "NUMBER"
        assert frozen["properties"]["an_integer"]["type"] == "INTEGER"
        assert frozen["properties"]["a_boolean"]["type"] == "BOOLEAN"
        assert frozen["properties"]["an_array"]["type"] == "ARRAY"
        assert frozen["properties"]["an_array"]["items"]["type"] == "STRING"

    # --- nested objects -----------------------------------------------------

    def test_nested_object_schema_translated(self):
        """Nested object schemas are recursively translated."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="",
            messages=[{"role": "user", "content": "Go"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "create_user",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "address": {
                                    "type": "object",
                                    "properties": {
                                        "street": {"type": "string"},
                                        "zip": {"type": "string"},
                                    },
                                    "required": ["street"],
                                }
                            },
                        },
                    },
                }
            ],
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )

        result = self.adapter.denormalize(canonical)
        payload = json.loads(result)
        params = payload["tools"][0]["functionDeclarations"][0]["parameters"]
        addr = params["properties"]["address"]
        assert addr["type"] == "OBJECT"
        assert addr["properties"]["street"]["type"] == "STRING"
        assert addr["properties"]["zip"]["type"] == "STRING"
        assert addr["required"] == ["street"]

    # --- array types --------------------------------------------------------

    def test_array_items_recursively_translated(self):
        """Array items schema is recursively translated."""
        schema = {
            "type": "object",
            "properties": {
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "scores": {
                    "type": "array",
                    "items": {"type": "number"},
                },
            },
        }
        frozen = self.adapter._freeze_schema_for_google(schema)
        assert frozen["properties"]["tags"]["type"] == "ARRAY"
        assert frozen["properties"]["tags"]["items"]["type"] == "STRING"
        assert frozen["properties"]["scores"]["items"]["type"] == "NUMBER"

    # --- nullable / optional fields -----------------------------------------

    def test_nullable_type_union_translated(self):
        """["string", "null"] becomes type=STRING + nullable=true."""
        schema = {"type": ["string", "null"], "description": "Optional label"}
        frozen = self.adapter._freeze_schema_for_google(schema)
        assert frozen["type"] == "STRING"
        assert frozen["nullable"] is True
        assert frozen["description"] == "Optional label"

    def test_null_only_type_becomes_string_nullable(self):
        """["null"] alone becomes type=STRING + nullable=true."""
        schema = {"type": ["null"]}
        frozen = self.adapter._freeze_schema_for_google(schema)
        assert frozen["type"] == "STRING"
        assert frozen["nullable"] is True

    # --- unsupported schema features stripped --------------------------------

    def test_pattern_and_min_length_sent_while_other_keys_stripped(self, send_tools):
        """The outgoing schema retains pattern/minLength but drops the listed keys."""
        schema = {
            "type": "object",
            "$schema": "http://json-schema.org/draft-07/schema#",
            "additionalProperties": False,
            "title": "MyTool",
            "default": {},
            "properties": {
                "name": {
                    "type": "string",
                    "format": "email",
                    "pattern": "^[a-z]+$",
                    "minLength": 1,
                }
            },
        }
        payload = send_tools([{"name": "my_tool", "parameters": schema}])
        assert payload["tools"] == [
            {
                "functionDeclarations": [
                    {
                        "name": "my_tool",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "name": {
                                    "type": "STRING",
                                    "pattern": "^[a-z]+$",
                                    "minLength": 1,
                                }
                            },
                        },
                    }
                ]
            }
        ]

    def test_enum_preserved(self):
        """enum values are preserved in the frozen schema."""
        schema = {"type": "string", "enum": ["asc", "desc"]}
        frozen = self.adapter._freeze_schema_for_google(schema)
        assert frozen["enum"] == ["asc", "desc"]
        assert frozen["type"] == "STRING"

    # --- error cases --------------------------------------------------------

    def test_ref_only_schema_sent_without_parameters(self, send_tools):
        """Dropping a root $ref leaves no parameters in the outgoing declaration."""
        schema = {"$ref": "#/definitions/MyType"}
        payload = send_tools([{"name": "my_tool", "parameters": schema}])
        assert payload["tools"] == [{"functionDeclarations": [{"name": "my_tool"}]}]

    def test_multi_type_union_sends_first_type(self, send_tools):
        """A non-null type union is reduced to its first member on the wire."""
        schema = {"type": ["string", "integer"]}
        payload = send_tools([{"name": "my_tool", "parameters": schema}])
        assert payload["tools"] == [
            {"functionDeclarations": [{"name": "my_tool", "parameters": {"type": "STRING"}}]}
        ]

    def test_unrecognized_tool_format_raises_value_error(self):
        """Tool with unrecognized format raises ValueError."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="",
            messages=[{"role": "user", "content": "Hi"}],
            tools=[{"unknown_key": "whatever"}],
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )
        # Regex updated to match canonical error message
        # ("Cannot translate tool to Google functionDeclarations:
        # unrecognized format..."). Earlier version expected
        # "unrecognized tool format" verbatim; canonical phrasing is
        # "unrecognized format" elsewhere in the same message.
        with pytest.raises(ValueError, match="unrecognized format"):
            self.adapter.denormalize(canonical)

    # --- regression: no-tool and empty-tool paths ---------------------------

    def test_google_adapter_works_without_tools(self):
        """Should work normally when no tools are specified."""
        canonical = CanonicalRequest(
            model="gemini-2-flash",
            system="You are helpful.",
            messages=[{"role": "user", "content": "Hello"}],
            tools=None,
            generation={},
            stream=False,
            raw_extra={},
            source_format="google-generative-ai",
        )

        result = self.adapter.denormalize(canonical)
        payload = json.loads(result)

        assert payload["model"] == "gemini-2-flash"
        assert payload["stream"] is False
        assert "tools" not in payload

    def test_google_adapter_empty_tools_omitted_from_request(self, send_tools):
        """An empty canonical tools list produces a request without tools."""
        payload = send_tools([])
        assert payload == {
            "model": "gemini-2-flash",
            "stream": False,
            "systemInstruction": {"parts": [{"text": "You are helpful."}]},
            "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
        }
