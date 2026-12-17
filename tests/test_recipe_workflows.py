"""Real recipe workflows, from a YAML file on disk to an automation result."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

from tokenpak.compression import recipe_sdk as sdk_module
from tokenpak.compression import recipes as recipes_module
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError
from tokenpak.compression.recipes import CompressionRecipe


@pytest.fixture
def sdk():
    return RecipeSDK()


def _recipe(root: Path, **fields):
    data = {
        "name": "logs",
        "description": "test log compression",
        "category": "logs",
        "pattern": {"match": "any"},
        "action": {"operations": [{"type": "collapse_whitespace"}]},
        **fields,
    }
    path = root / "logs.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8-sig")
    return path


@pytest.mark.parametrize(
    ("mode", "filename", "content"),
    [
        ("extension", "dir/report.md", ""),
        ("filename", "dir/sample.md", ""),
        ("any", "anything", ""),
        ("content", "notes.txt", "hello world"),
        ("path_pattern", "dir/report.md", ""),
    ],
)
def test_generated_recipe_round_trip(sdk, tmp_path, mode, filename, content):
    description = 'Check: "quotation" # café 音\nsecond line'
    path = sdk.create(
        "Logs", output_dir=tmp_path, match_mode=mode, ext=".md", description=description
    )
    recipe = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert recipe["description"] == description
    assert sdk.validate(path) == []
    runtime = CompressionRecipe.from_dict(recipe, source=str(path))
    assert runtime.matches(filename, content)
    assert sdk.test(path, input_text=content, filename_hint=filename)["pattern_match"]
    assert sdk.benchmark(path, samples=[content], runs=1)["samples_tested"] == 1


@pytest.mark.parametrize(
    "options",
    [
        {"name": "---"},
        {"name": "\ud800"},
        {"name": None},
        {"name": "a", "description": "\ud800"},
        {"name": "a", "category": "\ud800"},
        {"name": "a", "ext": "\ud800"},
        {"name": "a", "ext": "..."},
        {"name": "a", "match_mode": "glob"},
        {"name": "a", "domain_example": "unknown"},
    ],
)
def test_refuse_invalid_scaffolds_before_writing(sdk, tmp_path, options):
    with pytest.raises(RecipeValidationError):
        sdk.create(output_dir=tmp_path, **options)
    assert not list(tmp_path.iterdir())


def test_user_edits_survive_duplicate_creation(sdk, tmp_path):
    path = sdk.create("my recipe", output_dir=tmp_path)
    path.write_text("local edits", encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="already exists"):
        sdk.create("My-recipe", output_dir=tmp_path)
    assert path.read_bytes() == b"local edits"


@pytest.mark.parametrize("bad", [None, [], {}, False, 0.25, 2024, " ", "\ud800"])
def test_names_must_be_text(sdk, tmp_path, bad):
    with pytest.raises(RecipeValidationError, match="name"):
        sdk.validate(_recipe(tmp_path, name=bad))


@pytest.mark.parametrize("field", ["category", "description"])
def test_metadata_must_be_utf8(sdk, tmp_path, field):
    with pytest.raises(RecipeValidationError, match=field):
        sdk.validate(_recipe(tmp_path, **{field: "\ud800"}))


@pytest.mark.parametrize("field", ["category", "description"])
@pytest.mark.parametrize("value", [[], {}, False, 0.25])
def test_metadata_that_is_not_text_is_read_as_v1_35_read_it(sdk, tmp_path, field, value):
    path = _recipe(tmp_path, **{field: value})
    warnings = sdk.validate(path)
    assert any(f"Field '{field}'" in w and "v1.35.0" in w for w in warnings), warnings
    recipe = CompressionRecipe.from_dict(sdk._validated(path)[0], source=str(path))
    assert getattr(recipe, field) == str(value)


@pytest.mark.parametrize(
    "pattern",
    [
        {"match": "extension", "extensions": [None]},
        {"match": "extension", "extensions": None},
        {"match": "filename", "filenames": None},
        {"match": "content", "keywords": [False]},
        {"match": "content", "keywords": 5},
        {"match": "path_pattern", "path_patterns": ["("]},
        {"match": "path_pattern", "path_patterns": ["a{9999999999999999}"]},
        {"match": "wildcard"},
        {"match": {}},
        {"match": []},
    ],
)
def test_matchers_reject_unusable_patterns(sdk, tmp_path, pattern):
    with pytest.raises(RecipeValidationError, match="pattern"):
        sdk.validate(_recipe(tmp_path, pattern=pattern))


@pytest.mark.parametrize(
    "op",
    [
        {"type": None},
        {"type": []},
        {"type": "regex_replace"},
        {"type": "regex_replace", "pattern": "["},
        {"type": "regex_replace", "pattern": "a", "replacement": r"\2"},
        {"type": "regex_replace", "pattern": "a", "replacement": r"\g<missing>"},
        {"type": "regex_replace", "pattern": "a", "replacement": None},
        {"type": "regex_replace", "pattern": "a", "flags": ["NOT_A_FLAG"]},
        {"type": "regex_replace", "pattern": "a", "flags": ["ASCII", "UNICODE"]},
        {"type": "regex_replace", "pattern": "a", "flags": None},
        {"type": "regex_replace", "pattern": "a", "flags": [[]]},
        {"type": "remove_empty_lines", "max_consecutive": -1},
        {"type": "remove_empty_lines", "max_consecutive": True},
        {"type": "truncate_lines", "max_length": 1.5},
        {"type": "truncate_lines", "max_length": None},
        {"type": "python_docstring_compress", "mode": "unknown"},
        {"type": "keyword_filter", "keep_keywords": []},
        {"type": "keyword_filter", "keep_keywords": "word"},
    ],
)
def test_operation_settings_warn_and_never_block_a_recipe(sdk, tmp_path, op):
    path = _recipe(tmp_path, action={"operations": [op]})
    warnings = sdk.validate(path)
    assert any(w.startswith("action.operations[0]") for w in warnings), warnings
    assert sdk.test(path, input_text="a\n\n\nb")["valid"]


@pytest.mark.parametrize(
    "hint",
    [-0.5, 1.5, None, [], {}, "nan", ".inf", "high", float("inf"), float("nan"), 10**400],
)
def test_invalid_hints_are_reported(sdk, tmp_path, hint):
    with pytest.raises(RecipeValidationError, match="compression_hint"):
        sdk.validate(_recipe(tmp_path, action={"operations": [], "compression_hint": hint}))


def test_declared_regex_flags_and_hint_reach_preview(sdk, tmp_path):
    action = {
        "operations": [
            {"type": "regex_replace", "pattern": "^debug:.*$", "flags": ["IGNORECASE", "M"]},
            {"type": "regex_replace", "pattern": "ok", "replacement": "done", "flags": "I"},
        ],
        "compression_hint": 0.2,
    }
    path = _recipe(tmp_path, action=action)
    assert sdk.validate(path) == []
    result = sdk.test(path, input_text="OK\nDEBUG: discard")
    assert result["output_preview"] == "done\n"
    assert result["compression_hint"] == 0.2
    assert sdk.benchmark(path, samples=["ok"])["hint_vs_actual"]["hint"] == 0.2
    # v1.35.0 ignored lowercase names and read a text hint with float().
    action["operations"][0]["flags"] = ["ignorecase", "M"]
    action["operations"][1]["flags"] = "ignorecase"
    action["compression_hint"] = "0.2"
    path = _recipe(tmp_path, action=action)
    warnings = sdk.validate(path)
    assert len(warnings) == 3 and all("v1.35.0" in w for w in warnings), warnings
    assert sdk.test(path, input_text="OK\nDEBUG: discard")["output_preview"] == "OK\nDEBUG: discard"
    assert sdk.test(path, input_text="ok\ndebug: x")["compression_hint"] == 0.2


def test_each_call_uses_the_same_document_it_validated(sdk, tmp_path, monkeypatch):
    path = _recipe(tmp_path)
    load = yaml.safe_load
    calls = []

    def counted(text):
        calls.append(text)
        return load(text)

    monkeypatch.setattr(yaml, "safe_load", counted)
    sdk.test(path, input_text="test")
    assert len(calls) == 1
    calls.clear()
    sdk.benchmark(path, runs=1)
    assert len(calls) == 1


def test_each_repetition_is_counted_once(sdk, tmp_path, monkeypatch):
    path = _recipe(tmp_path)
    calls = []

    def preview(sample, operations):
        calls.append(sample)
        return sample[:1], []

    monkeypatch.setattr(sdk_module, "_apply_operations", preview)
    result = sdk.benchmark(path, samples=["abc", "d"], runs=3)
    assert calls == ["abc"] * 3 + ["d"] * 3
    assert result["input_chars"] == 4
    assert result["total_chars_processed"] == 12
    assert result["compression"]["mean"] == pytest.approx(1 / 3, abs=0.0001)


@pytest.mark.parametrize("count", [0, -1, False, 1.5, 10**400, "2", [], {}])
@pytest.mark.timeout(10)
def test_invalid_run_counts_never_start_a_trial(sdk, tmp_path, count, monkeypatch):
    path = _recipe(tmp_path)

    def unexpected(*args):
        pytest.fail("invalid count reached the benchmark loop")

    monkeypatch.setattr(sdk_module, "_apply_operations", unexpected)
    with pytest.raises(RecipeValidationError, match="runs"):
        sdk.benchmark(path, runs=count)


@pytest.mark.parametrize("samples", [[], [None], [1], [True], ["\ud800"], "string", {}])
def test_invalid_samples_do_not_fall_back_to_generated_input(sdk, tmp_path, samples):
    with pytest.raises(RecipeValidationError, match="sample"):
        sdk.benchmark(_recipe(tmp_path), samples=samples)


def test_bad_files_have_recipe_errors(sdk, tmp_path):
    recipe = _recipe(tmp_path)
    with pytest.raises(RecipeValidationError, match="File not found"):
        sdk.test(recipe, input_file=tmp_path / "absent")
    with pytest.raises(RecipeValidationError, match="Choose one"):
        sdk.test(recipe, input_text="abc", input_file=recipe)
    recipe.write_bytes(b"name: [\n")
    with pytest.raises(RecipeValidationError, match="line 2"):
        sdk.validate(recipe)
    recipe.write_bytes(b"\xff")
    with pytest.raises(RecipeValidationError, match="Cannot read"):
        sdk.validate(recipe)


def test_every_shipped_recipe_loads_and_previews(sdk):
    shipped = Path(sdk_module.__file__).resolve().parents[1] / "recipes_oss"
    files = sorted(shipped.glob("*.yaml"))
    assert files
    for path in files:
        assert sdk.test(path, input_text="a  b\n")["valid"], path.name
    html = sdk.test(shipped / "cp-html-to-text.yaml", input_text="<SCRIPT>x()</SCRIPT>hello")
    assert "x()" not in html["output_preview"]
    markdown = shipped / "gen-markdown-formatting-normalization.yaml"
    assert sdk.test(markdown, input_text="#Title")["output_preview"] == "# Title"
    assert sdk.test(markdown, input_text="## Title")["output_preview"] == "## Title"
    # Shipped recipes write flags in a form that v1.35.0 and this version read alike.
    for path in files:
        for op in yaml.safe_load(path.read_text(encoding="utf-8"))["action"]["operations"]:
            assert "replacement_fn" not in op, path.name
            for name in op.get("flags", []):
                assert name in ("IGNORECASE", "MULTILINE", "DOTALL"), path.name


def test_json_workflow(monkeypatch, capsys, tmp_path):
    from tokenpak.cli import main

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "isolated"))

    def command(*args, exit_code=0):
        monkeypatch.setattr(sys, "argv", ["tokenpak", "recipe", *map(str, args), "--json"])
        try:
            main()
        except SystemExit as exc:
            assert exc.code == exit_code
        else:
            assert exit_code == 0
        out, err = capsys.readouterr()
        assert "Traceback" not in err
        return json.loads(out)

    catalog = command("list", "--category", "python")
    assert catalog["total"] == len(catalog["recipes"]) > 0
    assert all(row["category"] == "python" for row in catalog["recipes"])
    name = "gen-whitespace-normalization"
    assert command("validate", name)["valid"]
    assert command("test", name, "--input-text", "a   b")["output_preview"] == "a b"
    assert command("benchmark", name, "--runs", 1)["recipe"] == name
    assert "recipe list" in command("validate", "unknown-custom-recipe", exit_code=1)["error"]
    created = command("create", "packed", "--output-dir", tmp_path, "--ext", "py")
    path = Path(created["file"])
    assert command("validate", path)["valid"] is True
    example = tmp_path / "sample.py"
    example.write_text("# intro\ncafé   音", encoding="utf-8-sig")
    result = command("test", path, "--input-file", example)
    assert result["pattern_match"]
    assert result["output_preview"] == "café 音"
    samples = tmp_path / "samples.json"
    samples.write_text('["a  b","音"]', encoding="utf-8-sig")
    result = command("benchmark", path, "--samples-file", samples, "--runs", 2)
    assert result["input_chars"] == 5 and result["total_chars_processed"] == 10
    for invalid in ("[]", "{}", "[", "[null]"):
        samples.write_text(invalid, encoding="utf-8")
        error = command("benchmark", path, "--samples-file", samples, exit_code=1)
        assert error["valid"] is False and error["error"]
    assert "error" in command("benchmark", path, "--runs", 0, exit_code=1)
    assert "error" in command("validate", example, exit_code=1)
    assert "error" in command("create", "packed", "--output-dir", tmp_path, exit_code=1)


def test_named_recipes_use_the_valid_overlay_and_do_not_cross_homes(
    sdk, tmp_path, monkeypatch, caplog
):
    from tokenpak.compression.recipes import get_oss_engine

    home = tmp_path / "workspace a"
    recipes = home / "recipes"
    recipes.mkdir(parents=True)
    name = "gen-whitespace-normalization"
    source = "# retained\nx   y"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    (recipes / "01-broken.yaml").write_bytes(b"broken: [")
    (recipes / "02-invalid-utf8.yaml").write_bytes(b"\xff")
    _recipe(recipes, name=name, action={"operations": [{"type": "strip_comments"}]})
    assert sdk.test(name, input_text=source)["output_preview"] == "x   y"
    assert get_oss_engine().get_recipe(name).category == "logs"
    assert "01-broken.yaml" in caplog.text and "02-invalid-utf8.yaml" in caplog.text
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "workspace b"))
    assert sdk.test(name, input_text=source)["output_preview"] == "# retained\nx y"
    assert get_oss_engine().get_recipe(name).category == "general"


def test_local_file_wins_over_same_catalog_name(sdk, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    name = "gen-whitespace-normalization"
    _recipe(tmp_path, name="project-specific").rename(tmp_path / name)
    result = sdk.benchmark(name, samples=["hello"], runs=1)
    assert result["recipe"] == "project-specific"


def _isolated(tmp_path, monkeypatch):
    """Use an empty home and working directory; return the home's overlay directory."""
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / "recipes").mkdir(parents=True)
    work.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.chdir(work)
    return home / "recipes"


def _cli(monkeypatch, capsys, *args, exit_code=0):
    from tokenpak.cli import main

    monkeypatch.setattr(sys, "argv", ["tokenpak", "recipe", *map(str, args)])
    try:
        main()
    except SystemExit as exc:
        assert exc.code == exit_code
    else:
        assert exit_code == 0
    out, err = capsys.readouterr()
    assert "Traceback" not in err
    return out, err


@pytest.mark.parametrize("name", ["company.logs", "my recipe", "Team Logs v2.1", "café.音"])
def test_listed_names_with_dots_and_spaces_resolve(sdk, tmp_path, monkeypatch, capsys, name):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    _recipe(overlay, name=name)
    assert name in get_oss_engine().list_recipes()
    # The SDK resolves each listed name to the overlay entry.
    assert sdk.validate(name) == []
    assert sdk.test(name, input_text="a   b")["output_preview"] == "a b"
    assert sdk.benchmark(name, samples=["a   b"], runs=1)["recipe"] == name
    # The CLI passes the argument through unchanged.
    out, _ = _cli(monkeypatch, capsys, "validate", name, "--json")
    assert json.loads(out)["valid"] is True
    out, _ = _cli(monkeypatch, capsys, "test", name, "--input-text", "a   b", "--json")
    assert json.loads(out)["output_preview"] == "a b"
    out, _ = _cli(monkeypatch, capsys, "benchmark", name, "--runs", 1, "--json")
    assert json.loads(out)["recipe"] == name
    # An existing file at the same path takes priority over the catalog entry.
    local = _recipe(
        Path.cwd(), name="local-file", action={"operations": [{"type": "strip_comments"}]}
    )
    local.rename(Path.cwd() / name)
    assert sdk.validate(name) == []
    assert sdk.test(name, input_text="# c\nx   y")["output_preview"] == "x   y"
    assert sdk.benchmark(name, samples=["x"], runs=1)["recipe"] == "local-file"
    out, _ = _cli(monkeypatch, capsys, "benchmark", name, "--runs", 1, "--json")
    assert json.loads(out)["recipe"] == "local-file"


@pytest.mark.parametrize(
    ("target", "expected", "other"),
    [
        ("company.missing", "Unknown recipe", "File not found"),
        ("no such recipe", "Unknown recipe", "File not found"),
        ("gen-whitespace", "Unknown recipe", "File not found"),
        ("missing.yaml", "File not found", "Unknown recipe"),
        ("Missing.YML", "File not found", "Unknown recipe"),
        ("sub/company.logs", "File not found", "Unknown recipe"),
        ("sub\\company.logs", "File not found", "Unknown recipe"),
        ("./gen-whitespace-normalization", "File not found", "Unknown recipe"),
    ],
)
def test_unknown_names_and_missing_files_have_separate_errors(
    sdk, tmp_path, monkeypatch, capsys, target, expected, other
):
    _isolated(tmp_path, monkeypatch)
    calls = {
        "validate": sdk.validate,
        "test": lambda value: sdk.test(value, input_text="x"),
        "benchmark": lambda value: sdk.benchmark(value, runs=1),
    }
    for command, call in calls.items():
        with pytest.raises(RecipeValidationError) as caught:
            call(target)
        assert expected in str(caught.value) and other not in str(caught.value), command
        out, _ = _cli(monkeypatch, capsys, command, target, "--json", exit_code=1)
        error = json.loads(out)["error"]
        assert expected in error and other not in error, command


@pytest.mark.parametrize(
    ("pattern", "replacement", "source", "expected"),
    [
        ("\t", " ", "a\tb", "a b"),
        ("  ", " ", "a  b", "a b"),
        ("\r\n", "\n", "a\r\nb", "a\nb"),
        (" ", "", "a b", "ab"),
    ],
)
def test_whitespace_only_regex_patterns_are_valid(
    sdk, tmp_path, monkeypatch, pattern, replacement, source, expected
):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    action = {
        "operations": [{"type": "regex_replace", "pattern": pattern, "replacement": replacement}]
    }
    path = _recipe(tmp_path, action=action)
    assert sdk.validate(path) == []
    assert sdk.test(path, input_text=source)["output_preview"] == expected
    ratio = (len(source) - len(expected)) / len(source)
    assert sdk.benchmark(path, samples=[source], runs=1)["compression"]["mean"] == round(ratio, 4)
    # A user override with this pattern wins over the bundled recipe of the same name.
    name = "gen-whitespace-normalization"
    _recipe(overlay, name=name, action=action)
    assert get_oss_engine().get_recipe(name).category == "logs"
    assert sdk.test(name, input_text=source)["output_preview"] == expected


@pytest.mark.parametrize(
    ("op", "valid"),
    [
        ({"type": "regex_replace", "pattern": ""}, False),
        ({"type": "keyword_filter", "keep_keywords": [""]}, False),
        ({"type": "regex_replace", "pattern": "\ud800"}, True),
        ({"type": "keyword_filter", "keep_keywords": ["\t"]}, True),
        ({"type": "keyword_filter", "keep_keywords": [" ", "x"]}, True),
    ],
)
def test_only_empty_text_counts_as_missing(sdk, tmp_path, op, valid):
    path = _recipe(tmp_path, action={"operations": [op]})
    warnings = sdk.validate(path)
    if valid:
        assert warnings == []
    else:
        assert any(w.startswith("action.operations[0]") and "empty" in w for w in warnings)


@pytest.mark.parametrize(
    ("pattern", "valid"),
    [
        ({"match": "content", "keywords": [" "]}, True),
        ({"match": "content", "keywords": ["\t"]}, True),
        ({"match": "path_pattern", "path_patterns": [" "]}, True),
        ({"match": "content", "keywords": [""]}, False),
        ({"match": "path_pattern", "path_patterns": [""]}, False),
        ({"match": "extension", "extensions": [""]}, False),
    ],
)
def test_whitespace_matchers_are_text(sdk, tmp_path, pattern, valid):
    path = _recipe(tmp_path, pattern=pattern)
    warnings = sdk.validate(path)
    if valid:
        assert warnings == []
    else:
        assert any("[0] is empty, so it matches everything" in w for w in warnings), warnings


_NAME = "gen-whitespace-normalization"
_INVALID_OVERRIDES = {
    "unknown match mode": (
        "override.yaml",
        yaml.safe_dump(
            {
                "name": _NAME,
                "category": "logs",
                "description": "x",
                "pattern": {"match": "glob"},
                "action": {"operations": []},
            }
        ).encode(),
    ),
    "invalid hint": (
        "override.yaml",
        yaml.safe_dump(
            {
                "name": f"  {_NAME}  ",
                "category": "logs",
                "description": "x",
                "pattern": {"match": "any"},
                "action": {"operations": [], "compression_hint": None},
            }
        ).encode(),
    ),
    "broken YAML": (f"{_NAME}.yaml", b"name: [\n"),
    "invalid UTF-8": (f"{_NAME}.yml", b"\xff"),
    "not a mapping": (f"{_NAME}.yaml", b"- a\n"),
    "missing fields": (f"{_NAME}.yaml", b"description: x\n"),
    "empty name": (f"{_NAME}.yaml", b"name:\ncategory: logs\n"),
}


@pytest.mark.parametrize("case", sorted(_INVALID_OVERRIDES))
def test_invalid_user_override_never_falls_back_to_the_packaged_recipe(
    sdk, tmp_path, monkeypatch, capsys, caplog, case
):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    filename, content = _INVALID_OVERRIDES[case]
    (overlay / filename).write_bytes(content)
    engine = get_oss_engine()
    assert engine.get_recipe(_NAME) is None
    assert _NAME not in engine.list_recipes()
    assert filename in engine.invalid_recipes()[_NAME]
    assert filename in caplog.text
    calls = {
        "validate": sdk.validate,
        "test": lambda value: sdk.test(value, input_text="a   b"),
        "benchmark": lambda value: sdk.benchmark(value, runs=1),
    }
    for command, call in calls.items():
        with pytest.raises(RecipeValidationError, match=re.escape(filename)):
            call(_NAME)
        out, _ = _cli(monkeypatch, capsys, command, _NAME, "--json", exit_code=1)
        assert filename in json.loads(out)["error"], command
    out, _ = _cli(monkeypatch, capsys, "list", "--json")
    listed = json.loads(out)
    assert _NAME not in {row["name"] for row in listed["recipes"]}
    assert [row["name"] for row in listed["unavailable"]] == [_NAME]
    assert filename in listed["unavailable"][0]["error"]
    out, err = _cli(monkeypatch, capsys, "list")
    assert _NAME not in out and filename in err
    # Removing the local file restores the packaged recipe in a new engine.
    (overlay / filename).unlink()
    monkeypatch.setattr(recipes_module, "_oss_engine", None)
    assert get_oss_engine().get_recipe(_NAME).category == "general"


@pytest.mark.parametrize("names", [("a.yaml", "b.yaml"), ("b.yaml", "a.yaml")])
def test_a_valid_and_an_invalid_override_of_one_name_fail_loudly(sdk, tmp_path, monkeypatch, names):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    valid, invalid = names
    _recipe(overlay, name=_NAME).rename(overlay / valid)
    _recipe(overlay, name=_NAME, action={"operations": [], "compression_hint": 2}).rename(
        overlay / invalid
    )
    assert get_oss_engine().get_recipe(_NAME) is None
    with pytest.raises(RecipeValidationError, match=re.escape(invalid)):
        sdk.test(_NAME, input_text="x")


def test_valid_overrides_follow_file_name_order(sdk, tmp_path, monkeypatch, caplog):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    _recipe(overlay, name=_NAME, category="python").rename(overlay / "b.yaml")
    _recipe(overlay, name=_NAME, category="markdown").rename(overlay / "a.yml")
    _recipe(overlay, name="other.name", category="sql").rename(overlay / f"{_NAME}.yaml")
    engine = get_oss_engine()
    assert engine.get_recipe(_NAME).category == "python"
    assert engine.get_recipe("other.name").category == "sql"
    assert engine.invalid_recipes() == {}
    assert "a.yml" in caplog.text and "b.yaml" in caplog.text
    assert sdk.test(_NAME, input_text="x")["valid"]


def test_create_without_options_uses_documented_defaults(monkeypatch, capsys, tmp_path):
    _isolated(tmp_path, monkeypatch)
    out, _ = _cli(monkeypatch, capsys, "create", "foo")
    created = Path.cwd() / "foo.yaml"
    assert "foo.yaml" in out
    recipe = yaml.safe_load(created.read_text(encoding="utf-8"))
    assert recipe["category"] == "general"
    assert recipe["pattern"] == {"match": "extension", "extensions": [".txt"]}
    _cli(monkeypatch, capsys, "validate", created)
    out, _ = _cli(monkeypatch, capsys, "create", "bar", "--json")
    assert json.loads(out) == {"file": str(Path("bar.yaml"))}
    for option in ("--ext", "--category"):
        out, _ = _cli(monkeypatch, capsys, "create", "baz", option, "", "--json", exit_code=1)
        assert json.loads(out)["valid"] is False
    assert not (Path.cwd() / "baz.yaml").exists()


def test_runtime_callers_skip_an_unavailable_name(tmp_path, monkeypatch, capsys):
    from tokenpak.compression.recipes import get_oss_engine
    from tokenpak.services.optimization.route_recipe_policy import RoutePolicy, select_recipes

    overlay = _isolated(tmp_path, monkeypatch)
    policy = RoutePolicy(route_class="test", recipe_names=(_NAME,))
    assert [r.name for r in select_recipes(policy)] == [_NAME]
    assert _NAME in {r.name for r in get_oss_engine().recipes_for_file("notes.txt")}
    (overlay / f"{_NAME}.yaml").write_bytes(b"name: [\n")
    monkeypatch.setattr(recipes_module, "_oss_engine", None)
    assert select_recipes(policy) == []
    assert _NAME not in {r.name for r in get_oss_engine().recipes_for_file("notes.txt")}
    from tokenpak.cli import main

    monkeypatch.setattr(sys, "argv", ["tokenpak", "demo", "--recipe", _NAME])
    main()
    out = capsys.readouterr().out
    assert "unavailable" in out and f"{_NAME}.yaml" in out


# ── Compatibility with v1.35.0 ───────────────────────────────────────────────
#
# tests/fixtures/recipe_v1_35_0.py holds the v1.35.0 loader, validator and
# preview. Each case loads one user override with that copy and with this
# code. Classes:
#   same     v1.35.0 loaded, validated and ran it. It loads here, with a
#            warning that names the file and field, and runs the same way.
#   skipped  v1.35.0 loaded and validated it, but its preview failed on an
#            operation. It loads here with a warning; the preview skips that
#            operation. Routes run only operation types, so they are unchanged.
#   fixed    v1.35.0 failed on the flags text; here it names that flag.
#   refused  v1.35.0 refused it or failed on it at the named stage. The name
#            is unavailable here.

_SAMPLE = "Alpha  beta\nalpha\n\n\n\nkeep: one\n#Title\n# Done\nIt is worth noting that z"
_FILES = ("app.py", "happy", "notes.txt", "dir/report.md", "")


def _v1_35_module():
    import importlib.util

    path = Path(__file__).parent / "fixtures" / "recipe_v1_35_0.py"
    spec = importlib.util.spec_from_file_location("tests_fixtures_recipe_v1_35_0", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses read the module of the class
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def v1_35():
    return _v1_35_module()


def _ops(*ops):
    return {"action": {"operations": [{"type": "collapse_whitespace"}, *ops]}}


def _regex(**op):
    return _ops({"type": "regex_replace", **op})


_COMPAT = [
    # The examples from the review, then the rest of each field's class.
    ("description null", {"description": None}, "same", "description"),
    ("description number", {"description": 5}, "same", "description"),
    ("category number", {"category": 5}, "same", "category"),
    ("category list", {"category": []}, "same", "category"),
    (
        "extensions text",
        {"pattern": {"match": "extension", "extensions": ".py"}},
        "same",
        "pattern.extensions",
    ),
    (
        "extensions empty",
        {"pattern": {"match": "extension", "extensions": []}},
        "same",
        "pattern.extensions",
    ),
    (
        "extensions empty entry",
        {"pattern": {"match": "extension", "extensions": [""]}},
        "same",
        "pattern.extensions[0]",
    ),
    (
        "extensions mapping",
        {"pattern": {"match": "extension", "extensions": {".py": 1}}},
        "same",
        "pattern.extensions",
    ),
    (
        "filenames text",
        {"pattern": {"match": "filename", "filenames": "app.py notes.txt"}},
        "same",
        "pattern.filenames",
    ),
    (
        "filenames empty",
        {"pattern": {"match": "filename", "filenames": []}},
        "same",
        "pattern.filenames",
    ),
    (
        "filenames number",
        {"pattern": {"match": "filename", "filenames": [1, "app.py"]}},
        "same",
        "pattern.filenames[0]",
    ),
    (
        "keywords text",
        {"pattern": {"match": "content", "keywords": "zq"}},
        "same",
        "pattern.keywords",
    ),
    (
        "keywords empty entry",
        {"pattern": {"match": "content", "keywords": [""]}},
        "same",
        "pattern.keywords[0]",
    ),
    (
        "path patterns text",
        {"pattern": {"match": "path_pattern", "path_patterns": "py"}},
        "same",
        "pattern.path_patterns",
    ),
    (
        "path patterns empty entry",
        {"pattern": {"match": "path_pattern", "path_patterns": [""]}},
        "same",
        "pattern.path_patterns[0]",
    ),
    ("max_length text", _ops({"type": "truncate_lines", "max_length": "3"}), "same", "max_length"),
    ("max_length zero", _ops({"type": "truncate_lines", "max_length": 0}), "same", "max_length"),
    (
        "max_length negative",
        _ops({"type": "truncate_lines", "max_length": -2}),
        "same",
        "max_length",
    ),
    (
        "max_length fraction",
        _ops({"type": "truncate_lines", "max_length": 4.5}),
        "same",
        "max_length",
    ),
    (
        "max_length boolean",
        _ops({"type": "truncate_lines", "max_length": True}),
        "same",
        "max_length",
    ),
    (
        "max_length null",
        _ops({"type": "truncate_lines", "max_length": None}),
        "skipped",
        "max_length",
    ),
    (
        "max_length word",
        _ops({"type": "truncate_lines", "max_length": "long"}),
        "skipped",
        "max_length",
    ),
    (
        "max_consecutive minus one",
        _ops({"type": "remove_empty_lines", "max_consecutive": -1}),
        "same",
        "max_consecutive",
    ),
    (
        "max_consecutive minus three",
        _ops({"type": "remove_empty_lines", "max_consecutive": -3}),
        "same",
        "max_consecutive",
    ),
    (
        "max_consecutive text",
        _ops({"type": "remove_empty_lines", "max_consecutive": "2"}),
        "same",
        "max_consecutive",
    ),
    (
        "max_consecutive null",
        _ops({"type": "remove_empty_lines", "max_consecutive": None}),
        "skipped",
        "max_consecutive",
    ),
    ("keep_keywords missing", _ops({"type": "keyword_filter"}), "same", "keep_keywords"),
    (
        "keep_keywords empty",
        _ops({"type": "keyword_filter", "keep_keywords": []}),
        "same",
        "keep_keywords",
    ),
    (
        "keep_keywords null",
        _ops({"type": "keyword_filter", "keep_keywords": None}),
        "same",
        "keep_keywords",
    ),
    (
        "keep_keywords text",
        _ops({"type": "keyword_filter", "keep_keywords": "kz"}),
        "same",
        "keep_keywords",
    ),
    (
        "keep_keywords empty entry",
        _ops({"type": "keyword_filter", "keep_keywords": ["", "x"]}),
        "same",
        "keep_keywords",
    ),
    (
        "keep_keywords mapping",
        _ops({"type": "keyword_filter", "keep_keywords": {"keep": 1}}),
        "same",
        "keep_keywords",
    ),
    (
        "keep_keywords number entry",
        _ops({"type": "keyword_filter", "keep_keywords": [1]}),
        "skipped",
        "keep_keywords",
    ),
    (
        "keep_keywords number",
        _ops({"type": "keyword_filter", "keep_keywords": 5}),
        "skipped",
        "keep_keywords",
    ),
    (
        "docstring mode",
        _ops({"type": "python_docstring_compress", "mode": "short"}),
        "same",
        "mode",
    ),
    ("type null", _ops({"type": None}), "same", "action.operations[1]"),
    ("type list", _ops({"type": ["x"]}), "same", "action.operations[1]"),
    ("type empty", _ops({"type": ""}), "same", "action.operations[1]"),
    ("flags compact", _regex(pattern="^ALPHA", replacement="A", flags="IM"), "same", None),
    (
        "flags names",
        _regex(pattern="^ALPHA", replacement="A", flags=["IGNORECASE", "M"]),
        "same",
        None,
    ),
    (
        "flags prefixed name",
        _regex(pattern="^alpha", replacement="A", flags=["re.MULTILINE"]),
        "same",
        "flags",
    ),
    (
        "flags lowercase",
        _regex(pattern="^ALPHA", replacement="A", flags=["ignorecase", "multiline"]),
        "same",
        "flags",
    ),
    (
        "flags lowercase text",
        _regex(pattern="^ALPHA", replacement="A", flags="im"),
        "same",
        "flags",
    ),
    (
        "flags full name text",
        _regex(pattern="alpha.*", replacement="A", flags="IGNORECASE"),
        "same",
        "flags",
    ),
    (
        "flags mapping",
        _regex(pattern="^alpha", replacement="A", flags={"MULTILINE": True}),
        "same",
        "flags",
    ),
    (
        "flags debug",
        _regex(pattern="^alpha", replacement="A", flags=["DEBUG", "M"]),
        "same",
        "flags",
    ),
    (
        "flags multiline text",
        _regex(pattern="^alpha", replacement="A", flags="MULTILINE"),
        "fixed",
        "Alpha beta\nA\n\nkeep: one\n#Title\n# Done\nIt is worth noting that z",
    ),
    ("flags locale", _regex(pattern="a", replacement="b", flags=["LOCALE"]), "skipped", "flags"),
    (
        "flags ascii and unicode",
        _regex(pattern="a", replacement="b", flags=["ASCII", "UNICODE"]),
        "skipped",
        "action.operations[1]",
    ),
    ("flags null", _regex(pattern="a", replacement="b", flags=None), "skipped", "flags"),
    ("flags number entry", _regex(pattern="a", replacement="b", flags=[1]), "skipped", "flags"),
    ("pattern missing", _ops({"type": "regex_replace"}), "same", "pattern"),
    ("pattern empty", _regex(pattern="", replacement=""), "same", "pattern"),
    ("pattern invalid", _regex(pattern="(", replacement="x"), "same", "regular expression"),
    ("pattern number", _regex(pattern=5), "skipped", "pattern"),
    (
        "replacement group missing",
        _regex(pattern="a", replacement=r"\2"),
        "same",
        "regular expression",
    ),
    ("replacement null", _regex(pattern="a", replacement=None), "skipped", "replacement"),
    (
        "replacement_fn",
        _regex(pattern=r"^#+(?=\S)", flags=["M"], replacement_fn="add_space_after_hash"),
        "same",
        "replacement_fn",
    ),
    (
        "replacement_fn unknown",
        _regex(pattern="#", replacement_fn="upper"),
        "same",
        "replacement_fn",
    ),
    (
        "replacement and replacement_fn",
        _regex(pattern="#", replacement="+", replacement_fn="add_space_after_hash"),
        "same",
        "replacement_fn",
    ),
    (
        "hint text",
        {"action": {"operations": [{"type": "collapse_whitespace"}], "compression_hint": "0.4"}},
        "same",
        "compression_hint",
    ),
    (
        "hint boolean",
        {"action": {"operations": [{"type": "collapse_whitespace"}], "compression_hint": True}},
        "same",
        "compression_hint",
    ),
    (
        "hint bytes",
        {"action": {"operations": [{"type": "collapse_whitespace"}], "compression_hint": b"0.4"}},
        "same",
        "compression_hint",
    ),
    ("hint null", {"action": {"operations": [], "compression_hint": None}}, "refused", "hint"),
    (
        "hint out of range",
        {"action": {"operations": [], "compression_hint": 2}},
        "refused",
        "validate",
    ),
    (
        "hint not a number",
        {"action": {"operations": [], "compression_hint": "high"}},
        "refused",
        "validate",
    ),
    (
        "hint too large",
        {"action": {"operations": [], "compression_hint": 10**400}},
        "refused",
        "validate",
    ),
    (
        "extensions null",
        {"pattern": {"match": "extension", "extensions": None}},
        "refused",
        "matches",
    ),
    (
        "extensions number entry",
        {"pattern": {"match": "extension", "extensions": [1]}},
        "refused",
        "matches",
    ),
    ("filenames null", {"pattern": {"match": "filename", "filenames": None}}, "refused", "matches"),
    (
        "keywords boolean entry",
        {"pattern": {"match": "content", "keywords": [False]}},
        "refused",
        "matches",
    ),
    (
        "path patterns invalid",
        {"pattern": {"match": "path_pattern", "path_patterns": ["("]}},
        "refused",
        "matches",
    ),
    (
        "path patterns invalid text",
        {"pattern": {"match": "path_pattern", "path_patterns": "a("}},
        "refused",
        "matches",
    ),
    ("pattern list", {"pattern": []}, "refused", "validate"),
    ("match unknown", {"pattern": {"match": "glob"}}, "refused", "validate"),
    ("match key missing", {"pattern": {"match": "extension"}}, "refused", "validate"),
    (
        "operations not a list",
        {"action": {"operations": "collapse_whitespace"}},
        "refused",
        "validate",
    ),
    ("operation without type", _ops({"pattern": "a"}), "refused", "validate"),
    ("category empty", {"category": " "}, "refused", "loader"),
    ("description not UTF-8", {"description": "\ud800"}, "refused", "print"),
    ("category not UTF-8", {"category": "\ud800"}, "refused", "print"),
]


def _write_override(overlay, edits):
    document = {
        "name": _NAME,
        "category": "logs",
        "description": "compatibility check",
        "pattern": {"match": "any"},
        "action": {"operations": [{"type": "collapse_whitespace"}], "compression_hint": 0.3},
        **edits,
    }
    path = overlay / "override.yaml"
    # v1.35.0 read recipe files as UTF-8 without a byte order mark.
    path.write_text(yaml.safe_dump(document, allow_unicode=False), encoding="utf-8")
    return path


class _OneRecipe:
    def __init__(self, recipe):
        self.recipe = recipe

    def get_recipe(self, name):
        return self.recipe if name == _NAME else None


def _route(recipe):
    from tokenpak.services.optimization.route_recipe_policy import (
        RoutePolicy,
        apply_policy,
        select_recipes,
    )

    policy = RoutePolicy(route_class="test", recipe_names=(_NAME,))
    engine = _OneRecipe(recipe)
    selected = [r.name for r in select_recipes(policy, content_sample=_SAMPLE, engine=engine)]
    result = apply_policy(_SAMPLE, policy=policy, engine=engine)
    return selected, result.text, result.recipes_applied


def _old_stage_fails(v1_35, path, stage):
    """Return whether v1.35.0 refused or failed on *path* at *stage*."""
    engine = v1_35.CompressionRecipeEngine()
    engine.load_from_dir(path.parent, override_existing=True)
    recipe = engine._recipes.get(_NAME)
    if stage == "loader":
        return recipe is None
    assert recipe is not None, "v1.35.0 loaded this file"
    try:
        if stage == "validate":
            v1_35.RecipeSDK().validate(path)
        elif stage == "hint":
            recipe.compression_hint  # noqa: B018 - list and routes read it
        elif stage == "matches":
            for filename in _FILES:
                recipe.matches(filename=filename, content_sample=_SAMPLE)
        elif stage == "print":
            # recipe list printed both fields as UTF-8 text.
            (recipe.category + recipe.description).encode("utf-8")
        else:
            raise AssertionError(stage)
    except (TypeError, ValueError, OverflowError, re.error, UnicodeEncodeError):
        return True
    return False


@pytest.mark.parametrize(("case", "edits", "kind", "detail"), _COMPAT, ids=[c[0] for c in _COMPAT])
def test_user_overrides_that_v1_35_ran_keep_loading(
    sdk, v1_35, tmp_path, monkeypatch, caplog, case, edits, kind, detail
):
    from tokenpak.compression.recipes import get_oss_engine

    overlay = _isolated(tmp_path, monkeypatch)
    path = _write_override(overlay, edits)
    monkeypatch.setattr(recipes_module, "_oss_engine", None)
    engine = get_oss_engine()

    if kind == "refused":
        assert _old_stage_fails(v1_35, path, detail), "v1.35.0 accepted this file"
        assert engine.get_recipe(_NAME) is None
        assert "override.yaml" in engine.invalid_recipes()[_NAME]
        assert _route(None)[0] == []
        return

    # v1.35.0 loaded the file, accepted it in recipe validate and used it.
    old_engine = v1_35.CompressionRecipeEngine()
    old_engine.load_from_dir(overlay, override_existing=True)
    old = old_engine._recipes[_NAME]
    v1_35.RecipeSDK().validate(path)
    old.compression_hint  # noqa: B018 - list and routes read it

    new = engine.get_recipe(_NAME)
    assert new is not None and engine.invalid_recipes() == {}
    assert new.compression_hint == old.compression_hint
    assert new.match_mode == old.match_mode
    for filename in _FILES:
        assert new.matches(filename, _SAMPLE) == old.matches(filename, _SAMPLE), filename
    assert _route(new) == _route(old)

    warnings = sdk.validate(_NAME)
    if detail is None or kind == "fixed":
        assert warnings == [] and "override.yaml" not in caplog.text
    else:
        assert warnings and all(w.startswith(f"{path}: ") for w in warnings)
        assert any(detail in w for w in warnings), warnings
        assert f"{path}: " in caplog.text and detail in caplog.text
    assert sdk.validate(path) == [w[len(f"{path}: ") :] for w in warnings]

    preview = sdk.test(_NAME, input_text=_SAMPLE)["output_preview"]
    operations = old.operations
    try:
        old_preview, _ = v1_35._apply_operations(_SAMPLE, operations)
    except (TypeError, ValueError, OverflowError, re.error):
        old_preview = None
    if kind == "same":
        assert preview == old_preview
    elif kind == "skipped":
        assert old_preview is None
        assert any("Local previews skip this operation" in w for w in warnings)
        assert preview == v1_35._apply_operations(_SAMPLE, operations[:1])[0]
    else:
        assert old_preview is None and preview == detail
    assert sdk.benchmark(_NAME, samples=[_SAMPLE], runs=1)["recipe"] == _NAME


def test_v1_35_copy_matches_the_tag():
    """The fixture is the v1.35.0 source; check it when git can read the tag."""
    import ast
    import subprocess

    root = Path(__file__).resolve().parents[1]

    def definitions(source):
        tree = ast.parse(source)
        found = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                found[node.name] = ast.get_source_segment(source, node, padded=True)
                found[f"{node.name}@"] = [ast.unparse(d) for d in node.decorator_list]
                for sub in getattr(node, "body", []):
                    if isinstance(sub, ast.FunctionDef):
                        found[f"{node.name}.{sub.name}"] = ast.get_source_segment(
                            source, sub, padded=True
                        )
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if isinstance(target, ast.Name):
                    found[target.id] = ast.get_source_segment(source, node, padded=True)
        return found

    fixture = definitions(
        (Path(__file__).parent / "fixtures" / "recipe_v1_35_0.py").read_text(encoding="utf-8")
    )
    wanted = {
        "tokenpak/compression/recipe_sdk.py": [
            "RECIPE_SCHEMA",
            "RecipeValidationError",
            "RecipeSDK.validate",
            "_apply_operations",
        ],
        "tokenpak/compression/recipes.py": [
            "CompressionRecipe",
            "CompressionRecipe@",
            "CompressionRecipeEngine.__init__",
            "CompressionRecipeEngine.load_from_dir",
        ],
    }
    for source_path, names in wanted.items():
        try:
            shown = subprocess.run(
                ["git", "show", f"v1.35.0:{source_path}"],
                cwd=root,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pytest.skip("git is not available")
        if shown.returncode != 0:
            pytest.skip("this checkout has no v1.35.0 tag")
        tagged = definitions(shown.stdout.decode("utf-8").replace("\r\n", "\n"))
        for name in names:
            assert fixture[name] == tagged[name], name


_FILLER = "gen-filler-phrase-removal"
_TAIL = b"category: general\ndescription: x\npattern:\n  match: any\naction:\n  operations: [{type: collapse_whitespace}]\n"


@pytest.mark.parametrize(
    ("content", "blocked"),
    [
        # A name before a YAML error, an invalid escape or bytes UTF-8 cannot read.
        (b"name: " + _FILLER.encode() + b'\npattern: "\\s+"\n', _FILLER),
        (b"name: " + _FILLER.encode() + b"\ndescription: \xff\n", _FILLER),
        (b"name: '" + _FILLER.encode() + b"'  # note\nbroken: [\n", _FILLER),
        (b'"name": "' + _FILLER.encode() + b'"\nbroken: [\n', _FILLER),
        (b"name: other\nname: " + _FILLER.encode() + b"\nbroken: [\n", _FILLER),
        (b'name: "' + _FILLER.encode() + b'\\q"\nbroken: [\n', _FILLER + "\\q"),
        # A name that is not text is reported and blocked as written.
        (b"name: 2024\n" + _TAIL, "2024"),
        (b"name: 0x10  # hex\n" + _TAIL, "0x10"),
        (b"name: [1]\n" + _TAIL, "[1]"),
        (b"name: yes\n" + _TAIL, "yes"),
        # No name can be read: the file stem is used.
        (b"name:\nbroken: [\n", "summary"),
        (b"name: ~\nbroken: [\n", "summary"),
        (b"name: [\n", "summary"),
        (b"  name: " + _FILLER.encode() + b"\nbroken: [\n", "summary"),
        (b"# name: " + _FILLER.encode() + b"\nbroken: [\n", "summary"),
        (b"name: \xff\xfe\nbroken: [\n", "summary"),
        (b'name: "\\ud800"\n' + _TAIL, "summary"),
    ],
)
def test_an_invalid_file_blocks_the_name_it_declares(sdk, tmp_path, monkeypatch, content, blocked):
    from tokenpak.compression.recipes import get_oss_engine
    from tokenpak.services.optimization.route_recipe_policy import RoutePolicy, select_recipes

    overlay = _isolated(tmp_path, monkeypatch)
    (overlay / "summary.yaml").write_bytes(content)
    engine = get_oss_engine()
    assert list(engine.invalid_recipes()) == [blocked]
    assert "summary.yaml" in engine.invalid_recipes()[blocked]
    assert engine.get_recipe(blocked) is None
    with pytest.raises(RecipeValidationError, match="summary.yaml"):
        sdk.validate(blocked)
    policy = RoutePolicy(route_class="test", recipe_names=(blocked, _FILLER))
    selected = [r.name for r in select_recipes(policy)]
    assert selected == ([] if blocked == _FILLER else [_FILLER])


def test_a_repaired_override_clears_its_unavailable_report(tmp_path):
    from tokenpak.compression.recipes import CompressionRecipeEngine

    overlay = tmp_path / "recipes"
    overlay.mkdir()
    engine = CompressionRecipeEngine()
    engine.load_from_dir()
    (overlay / "override.yaml").write_bytes(b"name: " + _NAME.encode() + b"\nbroken: [\n")
    engine.load_from_dir(overlay, override_existing=True)
    assert list(engine.invalid_recipes()) == [_NAME] and engine.get_recipe(_NAME) is None
    # Loading the packaged recipes again does not bring the name back.
    engine.load_from_dir()
    assert engine.get_recipe(_NAME) is None and list(engine.invalid_recipes()) == [_NAME]
    _recipe(overlay, name=_NAME).replace(overlay / "override.yaml")
    engine.load_from_dir(overlay, override_existing=True)
    assert engine.invalid_recipes() == {}
    assert engine.get_recipe(_NAME).category == "logs"
    # A valid and an invalid file of one name in the same load still block it.
    (overlay / "z-broken.yaml").write_bytes(b"name: " + _NAME.encode() + b"\nbroken: [\n")
    engine.load_from_dir(overlay, override_existing=True)
    assert engine.get_recipe(_NAME) is None
    assert "z-broken.yaml" in engine.invalid_recipes()[_NAME]
    (overlay / "z-broken.yaml").unlink()
    engine.load_from_dir(overlay, override_existing=True)
    assert engine.invalid_recipes() == {} and engine.get_recipe(_NAME).category == "logs"
    assert _NAME in engine.list_recipes()


@pytest.mark.parametrize(
    "runs", ["1.5", "abc", "", " ", "nan", "1e3", "0", "-1", "True", "9" * 30, "1" * 5000]
)
def test_benchmark_run_counts_are_checked_by_the_command(tmp_path, monkeypatch, capsys, runs):
    _isolated(tmp_path, monkeypatch)
    for extra in (("--json",), ()):
        out, err = _cli(
            monkeypatch, capsys, "benchmark", _NAME, "--runs", runs, *extra, exit_code=1
        )
        if extra:
            error = json.loads(out)
            assert error["valid"] is False and "runs" in error["error"]
        else:
            assert "runs" in err


@pytest.mark.parametrize(("runs", "count"), [("2", 2), (" 3 ", 3), ("1_0", 10)])
def test_benchmark_run_counts_accept_integers(tmp_path, monkeypatch, capsys, runs, count):
    _isolated(tmp_path, monkeypatch)
    out, _ = _cli(monkeypatch, capsys, "benchmark", _NAME, "--runs", runs, "--json")
    assert json.loads(out)["runs_per_sample"] == count
