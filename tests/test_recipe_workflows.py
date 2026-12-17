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


@pytest.mark.parametrize("field", ["name", "category", "description"])
@pytest.mark.parametrize("bad", [None, [], {}, False, 0.25, "\ud800"])
def test_metadata_needs_utf8_strings(sdk, tmp_path, field, bad):
    with pytest.raises(RecipeValidationError, match=field):
        sdk.validate(_recipe(tmp_path, **{field: bad}))


@pytest.mark.parametrize(
    "pattern",
    [
        {"match": "extension", "extensions": ".py"},
        {"match": "extension", "extensions": [None]},
        {"match": "filename", "filenames": []},
        {"match": "filename", "filenames": [""]},
        {"match": "content", "keywords": [False]},
        {"match": "content", "keywords": ["\ud800"]},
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
def test_invalid_operations_fail_before_execution(sdk, tmp_path, op):
    with pytest.raises(RecipeValidationError, match=r"action.operations\[0\]"):
        sdk.validate(_recipe(tmp_path, action={"operations": [op]}))


@pytest.mark.parametrize(
    "hint",
    [True, -0.5, None, [], {}, "nan", ".inf", float("inf"), float("nan"), 10**400, b"0.4"],
)
def test_invalid_hints_are_reported(sdk, tmp_path, hint):
    with pytest.raises(RecipeValidationError, match="compression_hint"):
        sdk.validate(_recipe(tmp_path, action={"operations": [], "compression_hint": hint}))


def test_declared_regex_flags_and_hint_reach_preview(sdk, tmp_path):
    action = {
        "operations": [
            {"type": "regex_replace", "pattern": "^debug:.*$", "flags": ["ignorecase", "M"]},
            {
                "type": "regex_replace",
                "pattern": "ok",
                "replacement": "done",
                "flags": "ignorecase",
            },
        ],
        "compression_hint": "0.2",
    }
    path = _recipe(tmp_path, action=action)
    result = sdk.test(path, input_text="OK\nDEBUG: discard")
    assert result["output_preview"] == "done\n"
    assert result["compression_hint"] == 0.2
    assert sdk.benchmark(path, samples=["ok"])["hint_vs_actual"]["hint"] == 0.2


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
    markdown = sdk.test(shipped / "gen-markdown-formatting-normalization.yaml", input_text="#Title")
    assert markdown["output_preview"] == "# Title"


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
        ({"type": "regex_replace", "pattern": "\ud800"}, False),
        ({"type": "keyword_filter", "keep_keywords": [""]}, False),
        ({"type": "keyword_filter", "keep_keywords": ["\t"]}, True),
        ({"type": "keyword_filter", "keep_keywords": [" ", "x"]}, True),
    ],
)
def test_only_empty_text_counts_as_missing(sdk, tmp_path, op, valid):
    path = _recipe(tmp_path, action={"operations": [op]})
    if valid:
        assert sdk.validate(path) == []
    else:
        with pytest.raises(RecipeValidationError, match=r"action.operations\[0\]"):
            sdk.validate(path)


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
    if valid:
        assert sdk.validate(path) == []
    else:
        with pytest.raises(RecipeValidationError, match="pattern"):
            sdk.validate(path)


_NAME = "gen-whitespace-normalization"
_INVALID_OVERRIDES = {
    "invalid operation": (
        "override.yaml",
        yaml.safe_dump(
            {
                "name": _NAME,
                "category": "logs",
                "description": "x",
                "pattern": {"match": "any"},
                "action": {"operations": [{"type": "truncate_lines", "max_length": 0}]},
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
    "unreadable name": (f"{_NAME}.yaml", b"name: [1]\ncategory: logs\n"),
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
