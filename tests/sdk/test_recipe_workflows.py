# SPDX-License-Identifier: Apache-2.0
"""User workflows for the YAML recipe SDK and intent-based context assembly."""

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tokenpak.compression import _recipe_js, recipe_sdk, recipes
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError
from tokenpak.compression.recipes import (
    CompressionRecipeEngine,
    CompressionRuleEngine,
    ContentSegment,
    MissingBlockError,
    Recipe,
    RecipeEngine,
    RecipeType,
)
from tokenpak.core.tokens import count_tokens

ROOT = Path(__file__).resolve().parents[2] / "tokenpak" / "recipes_oss"


def write(tmp_path, operations, *, pattern=None):
    data = {
        "name": "example",
        "category": "general",
        "description": "Test",
        "pattern": pattern or {"match": "any"},
        "action": {"operations": operations},
    }
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def apply(name, text, filename):
    result = RecipeSDK().apply(ROOT / (name + ".yaml"), input_text=text, filename_hint=filename)
    assert result["pattern_match"] and not result["ops_skipped"]
    return result["output"]


@pytest.mark.parametrize("mode", ["extension", "filename", "content", "path_pattern", "any"])
def test_all_scaffold_patterns_work_and_round_trip_strings(tmp_path, mode):
    sdk = RecipeSDK()
    description = 'Use "web:prod" here\nor off'
    path = sdk.create(
        "on",
        category="python",
        match_mode=mode,
        description=description,
        output_dir=tmp_path,
        ext=".py",
    )
    record = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert record["name"] == "on" and record["description"] == description
    assert sdk.validate(path) == []
    assert sdk.apply(path, input_text="# TODO\nf()", filename_hint="example.py")["pattern_match"]
    with pytest.raises(RecipeValidationError):
        sdk.create("on", output_dir=tmp_path)
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == record


def test_domain_examples_use_requested_names_and_bad_names_are_refused(tmp_path):
    path = RecipeSDK().create("My-Template", domain_example="legal", output_dir=tmp_path)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["name"] == "my-template"
    for options in (
        {"name": ".."},
        {"name": "Bad", "match_mode": "absent"},
        {"name": "test", "domain_example": "absent"},
    ):
        with pytest.raises(RecipeValidationError):
            RecipeSDK().create(**options, output_dir=tmp_path)


@pytest.mark.parametrize(
    "op",
    [
        {"type": "regex_replace", "pattern": "["},
        {"type": "regex_replace", "pattern": "hello", "flags": "made-up"},
        {"type": "regex_replace", "pattern": "hello", "replacement": r"\2"},
        {"type": "regex_replace", "pattern": "a", "replacement_fn": "custom"},
        {"type": "truncate_lines", "max_length": True},
        {"type": "truncate_stack_trace", "keep_frames": 0},
        {"type": "dedup_paragraphs", "similarity_threshold": float("nan")},
        {"type": "keyword_filter", "keep_keywords": "oops"},
        {"type": "python_docstring_compress", "mode": "unknown"},
        {"type": "python_import_sort", "order": ["stdlib"]},
        {"type": "json_keep_keys", "keys": []},
        {"type": "remove_lines", "condition": "oops"},
        {"type": "json_array_dedup_objects", "annotation": True},
        {"type": "python_stub_functions", "function_pattern": "("},
        {"type": "md_consolidate_links", "min_occurrences": 1.5},
        {"type": "truncate_after", "patterns": ["["]},
        {"type": "env_dedup_keys", "keep": "all"},
        {"type": "remove_block", "start_patterns": []},
        {"type": "csv_keep_head", "keep_header": "yes"},
        {"type": False},
        123,
        {},
    ],
)
def test_invalid_op_is_a_schema_error(tmp_path, op):
    with pytest.raises(RecipeValidationError, match=r"operations\[0\]"):
        RecipeSDK().validate(write(tmp_path, [op]))


def test_bad_recipe_does_not_hide_valid_catalog(tmp_path):
    bad = tmp_path / "oops.yaml"
    bad.write_text("name: [", encoding="utf-8")
    with pytest.raises(RecipeValidationError):
        RecipeSDK().validate(bad)
    write(tmp_path, [{"type": "json_compact"}])
    catalog = CompressionRecipeEngine()
    catalog.load_from_dir(tmp_path)
    assert catalog.list_recipes() == ["example"]
    for pattern in (
        {"match": "path_pattern", "path_patterns": ["["]},
        {"match": "extension", "extensions": ".py"},
    ):
        with pytest.raises(RecipeValidationError):
            RecipeSDK().validate(write(tmp_path, [], pattern=pattern))


def test_apply_only_compresses_matching_content_and_preview_is_bounded(tmp_path):
    path = write(
        tmp_path,
        [{"type": "strip_comments"}],
        pattern={"match": "extension", "extensions": [".py"]},
    )
    text = "# header\n" + "x=42\n" * 120
    sdk = RecipeSDK()
    for hint in ("", "sample.js"):
        report = sdk.apply(path, input_text=text, filename_hint=hint)
        assert report["output"] == text
        assert not report["ops_applied"] and not report["pattern_match"]
    forced = sdk.test(path, input_text=text)
    assert forced["forced_preview"] and forced["warnings"]
    assert len(forced["output_preview"]) == 501 and "output" not in forced
    result = sdk.apply(path, input_text=text, filename_hint=r"src\demo.py")
    assert result["output"] == "x=42\n" * 120
    assert result["input_tokens"] == count_tokens(text)
    assert result["output_tokens"] == count_tokens(result["output"])
    assert result["tokenizer"] and not result["ops_skipped"]


def test_skipped_unknown_and_nonmatching_data_are_not_silent(tmp_path):
    path = write(
        tmp_path,
        [{"type": "json_compact"}, {"type": "custom_brand_rule"}, {"type": "collapse_whitespace"}],
    )
    report = RecipeSDK().apply(path, input_text="plain text")
    assert report["warnings"]
    assert [op["index"] for op in report["ops_skipped"]] == [0, 1]
    assert report["ops_applied"] == ["collapse_whitespace"]
    assert report["ops_changed"] == []
    assert report["output"] == "plain text"
    assert "plain text" not in json.dumps(report["ops_skipped"])


def test_absent_js_extra_keeps_code_and_explains_install(monkeypatch):
    _recipe_js._languages.cache_clear()
    monkeypatch.setitem(sys.modules, "tree_sitter_typescript", None)
    data = "const Hero = () => <div/>"
    report = RecipeSDK().apply(
        ROOT / "js-jsx-component-signature.yaml", input_text=data, filename_hint="card.jsx"
    )
    assert report["output"] == data
    assert not report["ops_applied"]
    assert all("tokenpak[recipe-js]" in op["reason"] for op in report["ops_skipped"])


def test_benchmark_runs_exact_number_without_reparsing_yaml(tmp_path, monkeypatch):
    path = write(tmp_path, [{"type": "json_compact"}])
    calls = []
    loads = []
    original, load = recipe_sdk.execute, recipe_sdk.yaml.safe_load

    def record(text, ops):
        calls.append(text)
        return original(text, ops)

    def read(data):
        loads.append(1)
        return load(data)

    monkeypatch.setattr(recipe_sdk, "execute", record)
    monkeypatch.setattr(recipe_sdk.yaml, "safe_load", read)
    report = RecipeSDK().benchmark(path, samples=["[    5    ]", "a"], runs=2)
    assert len(calls) == 4 and len(loads) == 1
    assert report["samples_changed"] == 1
    assert len(report["ops_skipped"]) == 1 and report["ops_skipped"][0]["sample"] == 1
    assert report["input_tokens"] > report["output_tokens"]
    assert report["timing_ms"]["max"] >= report["timing_ms"]["mean"] >= report["timing_ms"]["min"]
    for bad in ({"samples": []}, {"samples": [None]}, {"runs": 0}, {"runs": True}, {"runs": 2.5}):
        with pytest.raises(RecipeValidationError):
            RecipeSDK().benchmark(path, **bad)


def test_code_literals_comments_and_non_ascii_survive_source_edits():
    src = 'value = "abc # not a comment" # remove\nx = 1 # noqa\n'
    assert (
        apply("py-comment-density-reduction", src, "app.py")
        == 'value = "abc # not a comment"\nx = 1 # noqa\n'
    )
    src = "payload = '''line\nkeep me'''\nasync def café(été: int):\n    '''First.\n    Later.'''\n    return été"
    out = apply("py-docstring-to-signature", src, "app.py")
    assert "keep me" in out and "Later" not in out and "First" in out
    stub = apply("py-type-hint-body-removal", src, "app.py")
    assert "été: int" in stub and "return" not in stub
    ast.parse(stub)
    sql = "select 'from  -- test' as label -- remove"
    assert "'from  -- test'" in apply("cp-sql-normalization", sql, "data.sql")
    raw = '{"long":0.1234567890123456789012, "note":"two  spaces"}'
    assert apply("cfg-json-whitespace-normalization", raw, "a.json") == raw.replace(', "', ',"')


def test_data_records_and_fenced_code_stay_distinct(tmp_path):
    long = "A" * 1024
    nb = {"cells": [{"source": [long], "outputs": [{"data": {"image/png": long}}]}]}
    small = json.loads(apply("cp-notebook-output-stripping", json.dumps(nb), "d.ipynb"))
    assert small["cells"][0]["source"] == [long]
    assert long not in json.dumps(small["cells"][0]["outputs"])
    csv = 'id,value\n1,"one\ntwo"\n2,text\n'
    path = write(tmp_path, [{"type": "csv_keep_head", "max_rows": 1}])
    assert RecipeSDK().apply(path, input_text=csv)["output"] == 'id,value\n1,"one\ntwo"\n'
    literal = "~~~py\n# Heading\n- same\n- same\n~~~\n"
    assert literal in apply("md-bullet-list-dedup", "- x\n- x\n" + literal, "test.md")
    assert (
        apply("md-code-block-compression", "~~~\n" + "x\n" * 55, "test.md") == "~~~\n" + "x\n" * 55
    )


def test_required_content_and_optional_object_scores_respect_budget(tmp_path):
    data = {
        "intent": "patch",
        "description": "Fix a test",
        "required_blocks": ["task"],
        "optional_blocks": ["task", "low", "high", "high", "absent"],
        "max_tokens": count_tokens("task") + count_tokens("details"),
        "priority_order": ["optional_by_relevance"],
    }
    path = tmp_path / "patch.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    engine = RecipeEngine()
    engine.load_recipes(str(tmp_path))
    recipe = engine.get_recipe("patch")
    assert engine.list_recipes() == ["patch"]
    with pytest.raises(MissingBlockError):
        engine.to_segments(recipe, {})
    with pytest.raises(ValueError, match="budget"):
        engine.to_segments(recipe, {"task": "too much " * 100})
    blocks = {
        "task": "task",
        "high": SimpleNamespace(content="details", relevance_score=0.95),
        "low": {"content": "details", "relevance_score": 0.6},
    }
    assert [seg["segment_id"] for seg in engine.to_segments(recipe, blocks)] == ["task", "high"]
    with pytest.raises(ValueError):
        Recipe.from_dict({**data, "max_tokens": True}, source="fixture")
    duplicate = tmp_path / "second.yaml"
    duplicate.write_text(yaml.safe_dump(data), encoding="utf-8")
    other = RecipeEngine()
    with pytest.raises(ValueError, match="Duplicate"):
        other.load_recipes(str(tmp_path))
    assert not other.list_recipes()


def test_rule_engine_keeps_new_rate_limit_details_and_separate_lists():
    engine = CompressionRuleEngine()
    segment = ContentSegment("API rate limit reached after 20 calls.", "memory")
    for _ in range(3):
        engine.apply_recipes(segment, [RecipeType.BOILERPLATE_STRIP])
    different = segment.with_content("API rate limit reached after 10 calls.")
    assert (
        engine.apply_recipes(different, [RecipeType.BOILERPLATE_STRIP]).raw_content
        == different.raw_content
    )
    assert engine._list_dedup("- check\n- check\n# Next\n- check") == "- check\n# Next\n- check"


def test_lazy_catalog_is_never_published_half_loaded(monkeypatch):
    monkeypatch.setattr(recipes, "_oss_engine", None)
    original = CompressionRecipeEngine.load_defaults

    def fail(self):
        raise RuntimeError("busy")

    monkeypatch.setattr(CompressionRecipeEngine, "load_defaults", fail)
    with pytest.raises(RuntimeError):
        recipes.get_oss_engine()
    assert recipes._oss_engine is None
    monkeypatch.setattr(CompressionRecipeEngine, "load_defaults", original)
    assert recipes.get_oss_engine().get_recipe("py-test-skeleton")


def test_named_recipes_load_one_packaged_rule_and_return_fresh_receipts(monkeypatch):
    from tokenpak import RecipeSDK as PublicSDK
    from tokenpak import RecipeValidationError as PublicError

    assert (PublicSDK, PublicError) == (RecipeSDK, RecipeValidationError)
    recipe_sdk._builtin.cache_clear()
    paths = []
    read = Path.read_text

    def read_once(path, *args, **kwargs):
        paths.append(path)
        return read(path, *args, **kwargs)

    def no_overlay():
        pytest.fail("apply_builtin should not discover user recipes")

    monkeypatch.setattr(Path, "read_text", read_once)
    monkeypatch.setattr(recipes, "user_recipes_dir", no_overlay)
    sdk = PublicSDK()
    name = "cp-log-output-compression"
    try:
        receipt = sdk.apply_builtin(name, input_text="INFO poll\n" * 8)
        assert receipt["output"].count("INFO") == 1
        receipt["warnings"].append("caller edit")
        receipt["ops_changed"].clear()
        again = sdk.apply_builtin(name, input_text="INFO poll\n" * 8)
        assert not again["warnings"] and again["ops_changed"] == ["dedup_repeated_lines"]
        assert paths == [recipes._OSS_RECIPES_DIR / f"{name}.yaml"]
        for invalid in ("", "not-a-rule", "file.yaml", None, "dir/file", Path("custom")):
            with pytest.raises(PublicError, match="built-in recipe"):
                sdk.apply_builtin(invalid, input_text="")
    finally:
        recipe_sdk._builtin.cache_clear()


def test_recipe_list_includes_the_packaged_log_rule(capsys):
    from tokenpak._cli_core import cmd_recipe_list

    cmd_recipe_list(SimpleNamespace(category="common_patterns"))
    assert "cp-log-output-compression" in capsys.readouterr().out


def test_explicit_builtin_selection_preserves_exact_boundaries():
    sdk = RecipeSDK()
    name = "cp-log-output-compression"
    log = "test start\r\n" + "poll job\r\n" * 8 + "first\nsecond\rlast\r\n" + "end\n" * 2 + "end"
    skipped = sdk.apply_builtin(name, input_text=log)
    assert not skipped["pattern_match"] and skipped["output"] == log
    assert not skipped["ops_applied"]
    receipt = sdk.apply_builtin(name, input_text=log, require_match=False)
    assert receipt["warnings"] and not receipt["pattern_match"]
    assert not receipt["forced_preview"]
    assert receipt["output"] == "test start\r\npoll job (×8)\r\nfirst\nsecond\rlast\r\nend (×3)"
    with pytest.raises(RecipeValidationError, match="require_match"):
        sdk.apply_builtin(name, input_text=log, require_match=0)
    assert not sdk.apply_builtin(name, input_text="INFO task\r\n")["ops_changed"]
    assert (
        sdk.apply_builtin(name, input_text="INFO task\r\n\r\n\r\n")["output"]
        == "INFO task\r\n\r\n\r\n"
    )


@pytest.mark.parametrize("sep", ["\r\n", "\n", "\r"])
@pytest.mark.parametrize("count", [1, 2, 3, 16, 17, 32, 33, 250])
def test_log_runs_preserve_neighbors_and_last_line(sep, count):
    line = "waiting 🧾"
    run = sep.join([line] * count)
    folded = run if count < 3 else f"{line} (×{count})"
    middle = f"{sep}{line} longer{sep}FAIL empty-cart{sep}{sep}"
    result = RecipeSDK().apply_builtin(
        "cp-log-output-compression", input_text=run + middle + run, require_match=False
    )
    assert result["output"] == folded + middle + folded
