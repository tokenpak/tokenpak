"""Exercise the same offline entry points readers run from the source tree."""

import json
import re
import runpy
import sys
from pathlib import Path

import pytest

from tokenpak import HeuristicEngine
from tokenpak.core.tokens import count_tokens_uncached

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def run_example(monkeypatch, capsys, path, *args):
    path = str(EXAMPLES / path)
    monkeypatch.setattr(sys, "argv", [path, *args])
    runpy.run_path(path, run_name="__main__")
    return capsys.readouterr().out


def test_debugging_prompt_keeps_the_reproduction(monkeypatch, capsys):
    output = run_example(monkeypatch, capsys, "coding_context.py", "--json")
    result = json.loads(output)
    prompt = result["text"]
    report = result["report"]
    assert "return sum(prices) or None" in prompt
    assert "assert subtotal([]) == 0" in prompt
    assert "expected 0, got None" in prompt and "negative amounts" in prompt
    assert "Unrelated style" not in prompt
    assert prompt.count("INFO") == 1
    assert result["changed"] == ["dedup_repeated_lines"]
    assert report["final_order"] == ["task", "source", "test", "failure"]
    assert count_tokens_uncached(prompt) == report["summary"]["output_tokens"]
    assert report["summary"]["output_tokens"] <= 160 < result["raw_tokens"]


def test_debugging_prompt_refuses_tiny_budget(monkeypatch, capsys):
    with pytest.raises(SystemExit) as error:
        run_example(monkeypatch, capsys, "coding_context.py", "--budget", "2")
    assert error.value.code == 2
    assert "critical blocks need" in capsys.readouterr().err


def test_basic_example_empty_file(monkeypatch, capsys, tmp_path):
    source = tmp_path / "empty.txt"
    source.write_text("", encoding="utf-8")
    assert "Compressed tokens  0" in run_example(
        monkeypatch, capsys, "basic_compression.py", "--file", str(source)
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cache_usage.py", "Hit rate 50%"),
        ("streaming_compression.py", "ERROR build failed on step 95"),
        ("metrics_collection.py", "task, test"),
        ("with_proxy.py", "Forecast only"),
        ("langchain_integration/main.py", "Retry only idempotent writes."),
        ("multi_turn_compression/main.py", "Which test is missing in change 11?"),
        ("openai_wrapper/main.py", '"role": "system"'),
        ("claude_integration/main.py", '"system":'),
    ],
)
def test_local_scripts(monkeypatch, capsys, name, expected):
    from tokenpak.sdk import TokenPakClient

    def unexpected(*args, **kwargs):
        pytest.fail("A default example tried to contact a live proxy")

    monkeypatch.setattr(TokenPakClient, "reroute", unexpected)
    assert expected in run_example(monkeypatch, capsys, name)


@pytest.mark.parametrize(
    ("path", "field", "key"),
    [
        ("/v1/completions", "prompt", "received_prompt_tokens"),
        ("/v1/search", "query", "received_query_tokens"),
        ("/demo/compress", "text", "compressed_tokens"),
    ],
)
def test_fastapi_receives_the_bytes_it_reports(path, field, key):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from examples.fastapi_middleware.app import app

    text = "In order to test this change, repeat the request. " * 120
    result = HeuristicEngine().compact(text)
    assert len(result) < len(text)
    with TestClient(app) as client:
        response = client.post(path, json={field: text})
    assert response.status_code == 200
    assert int(response.headers["x-tokenpak-original-tokens"]) == len(text) // 4
    assert (
        response.json()[key]
        == int(response.headers["x-tokenpak-compressed-tokens"])
        == len(result) // 4
    )
    if field == "text":
        assert response.json()["original_tokens"] == len(text) // 4


@pytest.mark.parametrize(
    ("path", "field", "key"),
    [
        ("/v1/complete", "prompt", "prompt_tokens"),
        ("/v1/chat", "message", "message_tokens"),
        ("/demo/compress", "text", "compressed_tokens"),
    ],
)
def test_flask_compresses_once(monkeypatch, path, field, key):
    pytest.importorskip("flask")
    from examples.flask_integration import app as demo

    text = "In order to test this change, repeat the request. " * 120
    seen = []

    def compact(value):
        seen.append(value)
        return value[:200]

    monkeypatch.setattr(demo._engine, "compact", compact)
    with demo.app.test_client() as client:
        response = client.post(path, json={field: text})
        assert client.post(path, json=[]).status_code == 400
    assert response.status_code == 200
    assert seen == [text]
    assert response.get_json()[key] == 50
    if field == "text":
        assert response.get_json()["original_tokens"] == len(text) // 4


@pytest.mark.parametrize("path", ["sdk-workflows.md", "recipe-sdk.md", "recipes.md"])
def test_guide_snippets_are_executable(path):
    doc = EXAMPLES.parent / "docs" / "guides" / path
    blocks = re.findall(r"```python\n(.*?)\n```", doc.read_text(encoding="utf-8"), re.S)
    assert blocks
    for source in blocks:
        # Each snippet is independently copyable. Network examples define
        # functions and leave the decision to make a request to the reader.
        exec(compile(source, str(doc), "exec"), {})


@pytest.mark.parametrize(
    "folder",
    [
        "tokenpak/sdk/autogen",
        "tokenpak/sdk/crewai",
        "tokenpak/sdk/langchain",
        "tokenpak/sdk/llamaindex",
        "tokenpak/sdk/local",
        "packages/autogen-tokenpak",
        "packages/crewai-tokenpak",
        "packages/langchain-tokenpak",
        "packages/langfuse-tokenpak",
        "packages/llamaindex-tokenpak",
        "packages/tokenpak-agents",
        "packages/tokenpak-local",
        "packages/tokenpak-vectordb",
    ],
)
def test_framework_readme_and_examples(monkeypatch, folder):
    root = EXAMPLES.parent / folder
    if root.name == "langchain-tokenpak":
        pytest.importorskip("langchain_core")
    standalone = folder.startswith("packages/")
    if standalone:
        monkeypatch.syspath_prepend(str(root))
    before = set(sys.modules)
    try:
        doc = root / "README.md"
        blocks = re.findall(r"```python\n(.*?)\n```", doc.read_text(encoding="utf-8"), re.S)
        assert blocks
        for source in blocks:
            exec(compile(source, str(doc), "exec"), {})
        scripts = sorted((root / "examples").glob("[!_]*.py"))
        assert scripts
        for script in scripts:
            monkeypatch.setattr(sys, "argv", [str(script)])
            runpy.run_path(str(script), run_name="__main__")
    finally:
        # Standalone adapters must remain optional for the rest of the suite.
        if standalone:
            module = root.name.replace("-", "_")
            for name in set(sys.modules) - before:
                if name.split(".")[0] == module:
                    sys.modules.pop(name, None)


def test_local_sdk_docstring():
    import doctest

    import tokenpak.sdk

    result = doctest.testmod(tokenpak.sdk)
    assert result.attempted > 0 and result.failed == 0
