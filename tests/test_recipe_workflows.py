"""Custom recipes: ``create`` keeps user files, and bad input gets a clear error."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tokenpak.compression import recipe_sdk, recipes
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError
from tokenpak.compression.recipes import CompressionRecipe, CompressionRecipeEngine


@pytest.fixture
def sdk():
    return RecipeSDK()


@pytest.fixture
def cli(monkeypatch, capsys, tmp_path):
    from tokenpak.cli import main

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["tokenpak", "recipe", *map(str, args)])
        code = 0
        try:
            main()
        except SystemExit as exc:
            code = exc.code
        return code, capsys.readouterr().out

    return run


def _recipe(root: Path, **fields) -> Path:
    data = {
        "name": "logs",
        "category": "logs",
        "description": "test log compression",
        "pattern": {"match": "any"},
        "action": {"operations": [{"type": "collapse_whitespace"}]},
        **fields,
    }
    path = root / "logs.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _with_op(root: Path, **op) -> Path:
    return _recipe(root, action={"operations": [op]})


# ── create ───────────────────────────────────────────────────────────────────


def test_create_keeps_an_existing_file(sdk, cli, tmp_path):
    path = sdk.create("my recipe", output_dir=tmp_path)
    path.write_text("local edits", encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="already exists"):
        sdk.create("My-recipe", output_dir=tmp_path)
    code, out = cli("create", "my-recipe", "--output-dir", tmp_path)
    assert code == 1 and "already exists" in out
    assert path.read_bytes() == b"local edits"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("target_exists", [True, False])
def test_create_never_writes_through_a_link(sdk, tmp_path, target_exists):
    folder = tmp_path / "recipes"
    folder.mkdir()
    target = tmp_path / "outside.yaml"
    if target_exists:
        target.write_text("outside", encoding="utf-8")
    try:
        (folder / "logs.yaml").symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    with pytest.raises(RecipeValidationError, match="already exists"):
        sdk.create("logs", output_dir=folder)
    assert (folder / "logs.yaml").is_symlink()
    assert target.exists() is target_exists
    if target_exists:
        assert target.read_text(encoding="utf-8") == "outside"


def test_create_without_hard_links_keeps_an_existing_file(sdk, tmp_path, monkeypatch):
    def no_link(*args):
        raise PermissionError("hard links are not supported")

    names = ("open", "close", "replace", "O_CREAT", "O_EXCL", "O_WRONLY")
    fake = SimpleNamespace(name="posix", link=no_link, **{n: getattr(os, n) for n in names})
    monkeypatch.setattr(recipe_sdk, "os", fake)
    path = sdk.create("logs", output_dir=tmp_path)
    assert sdk.validate(path) == []
    path.write_text("local edits", encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="already exists"):
        sdk.create("logs", output_dir=tmp_path)
    assert path.read_text(encoding="utf-8") == "local edits"
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize(
    "options",
    [
        {"name": "..."},
        {"name": "a", "ext": "..."},
        {"name": "a", "match_mode": "glob"},
        {"name": "a", "domain_example": "unknown"},
        {"name": "a", "domain_example": "legal", "match_mode": "glob"},
    ],
)
def test_create_refuses_unusable_options_before_writing(sdk, tmp_path, options):
    with pytest.raises(RecipeValidationError):
        sdk.create(output_dir=tmp_path, **options)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("ext", ["a/b", "a\\b", "*.py", "p?", "", " "])
def test_create_refuses_an_unusable_extension(cli, tmp_path, ext):
    folder = tmp_path / "out"
    code, out = cli("create", "a", "--ext", ext, "--output-dir", folder)
    assert code == 1 and "File extension" in out
    assert not folder.exists()


@pytest.mark.parametrize("ext", ["py", ".py", "tar.gz", "c++"])
def test_create_keeps_a_usable_extension(cli, tmp_path, ext):
    assert cli("create", "a", "--ext", ext, "--output-dir", tmp_path)[0] == 0
    raw = yaml.safe_load((tmp_path / "a.yaml").read_text(encoding="utf-8"))
    assert raw["pattern"]["extensions"] == ["." + ext.lstrip(".")]


@pytest.mark.parametrize(
    ("mode", "filename", "content"),
    [
        ("extension", "dir/report.md", ""),
        ("filename", "dir/example.md", ""),
        ("any", "anything", ""),
        ("content", "notes.txt", "replace-me"),
        ("path_pattern", "dir/report.md", ""),
    ],
)
def test_created_recipe_is_valid_in_every_match_mode(sdk, tmp_path, mode, filename, content):
    description = 'Check: "quotation" \\d # café 音 😀\nsecond line'
    path = sdk.create(
        "2024",
        output_dir=tmp_path,
        category="team: a",
        match_mode=mode,
        ext=".md",
        description=description,
    )
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (raw["name"], raw["category"], raw["description"]) == ("2024", "team: a", description)
    assert len(sdk.validate(path)) == 1  # the unknown category
    assert CompressionRecipe.from_dict(raw, source="test").matches(filename, content)


def test_domain_example_uses_the_requested_name(sdk, tmp_path):
    path = sdk.create("my-legal", output_dir=tmp_path, domain_example="legal")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["name"] == "my-legal"
    assert sdk.validate(path) == []


# ── validate ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("content", [b"name: [\n", b"\xff", b"name: 2024-13-45\n"])
def test_unreadable_recipe_is_a_validation_error(cli, tmp_path, content):
    path = tmp_path / "broken.yaml"
    path.write_bytes(content)
    code, out = cli("validate", path)
    assert code == 1 and "broken.yaml" in out


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"name": None}, "name"),
        ({"category": None}, "category"),
        ({"category": ["python", "markdown"]}, "category"),
        ({"category": {"python": 1}}, "category"),
        ({"pattern": {"match": "extension", "extensions": None}}, "extensions"),
        ({"pattern": {"match": "extension", "extensions": [1]}}, "extensions"),
        ({"pattern": {"match": "content", "keywords": 5}}, "keywords"),
        ({"pattern": {"match": "path_pattern", "path_patterns": ["("]}}, "path_patterns"),
        ({"action": {"operations": [], "compression_hint": None}}, "compression_hint"),
        ({"action": {"operations": [], "compression_hint": 10**400}}, "compression_hint"),
    ],
)
def test_fields_that_cannot_be_used_are_errors(sdk, tmp_path, fields, message):
    with pytest.raises(RecipeValidationError, match=message):
        sdk.validate(_recipe(tmp_path, **fields))


@pytest.mark.parametrize(
    "op",
    [
        {"type": "regex_replace", "pattern": "a", "replacement": r"\g<missing>"},
        {"type": "regex_replace", "pattern": "a", "replacement": r"\2"},
        {"type": "regex_replace", "pattern": "a", "replacement": r"\q"},
        {"type": "regex_replace", "pattern": "a # (b)", "replacement": r"\1", "flags": "VERBOSE"},
        {"type": "regex_replace", "pattern": "a", "replacement": None},
        {"type": "regex_replace", "pattern": "a", "flags": None},
        {"type": "regex_replace", "pattern": "a", "flags": ["LOCALE"]},
        {"type": "truncate_lines", "max_length": None},
        {"type": "remove_empty_lines", "max_consecutive": "many"},
        {"type": "keyword_filter", "keep_keywords": [1]},
    ],
)
def test_operation_settings_that_cannot_run_are_errors(sdk, tmp_path, op):
    with pytest.raises(RecipeValidationError, match=r"action\.operations\[0\]"):
        sdk.validate(_with_op(tmp_path, **op))


@pytest.mark.parametrize(
    "op",
    [
        {"type": "regex_replace", "pattern": "["},
        {"type": "regex_replace", "pattern": "(#a)", "replacement": r"\g<b>", "flags": ["VERBOSE"]},
        {"type": "regex_replace", "pattern": "a", "flags": ["ignorecase"]},
        {"type": "truncate_lines", "max_length": -2},
        {"type": "remove_empty_lines", "max_consecutive": -1},
        {"type": "keyword_filter"},
    ],
)
def test_operation_settings_without_the_expected_effect_warn(sdk, tmp_path, op):
    path = _with_op(tmp_path, **op)
    (warning,) = sdk.validate(path)
    assert warning.startswith("action.operations[0]")
    assert sdk.test(path, input_text="a\n\nb")["valid"]


@pytest.mark.parametrize(
    "pattern",
    [
        {"match": "extension", "extensions": ".py"},
        {"match": "extension", "extensions": []},
        {"match": "content", "keywords": [""]},
        {"match": "filename", "filenames": [1]},
    ],
)
def test_matchers_that_do_not_match_as_written_warn(sdk, tmp_path, pattern):
    (warning,) = sdk.validate(_recipe(tmp_path, pattern=pattern))
    assert warning.startswith("pattern.")


@pytest.mark.parametrize("flags", ["MULTILINE", ["MULTILINE"]])
def test_documented_flag_forms_work(sdk, tmp_path, flags):
    path = _with_op(tmp_path, type="regex_replace", pattern="^b", replacement="c", flags=flags)
    assert sdk.validate(path) == []
    assert sdk.test(path, input_text="a\nb")["output_preview"] == "a\nc"


def test_hint_given_as_text_reaches_the_reports(cli, tmp_path):
    path = _recipe(tmp_path, action={"operations": [], "compression_hint": "0.4"})
    for command in ("test", "benchmark"):
        code, out = cli(command, path)
        assert code == 0 and "40.0%" in out


def test_shipped_recipes_and_examples_stay_valid(sdk):
    root = Path(recipe_sdk.__file__).resolve().parents[1]
    files = sorted((root / "recipes_oss").glob("*.yaml"))
    files += sorted((root.parent / "recipes" / "custom-examples").glob("*.yaml"))
    assert len(files) >= 10
    for path in files:
        assert sdk.test(path, input_text="a  b\n")["valid"], path.name


# ── test and benchmark ───────────────────────────────────────────────────────


def test_missing_input_files_are_reported(cli, tmp_path):
    path = _recipe(tmp_path)
    code, out = cli("test", path, "--input-file", tmp_path / "absent.txt")
    assert code == 1 and "absent.txt" in out
    code, out = cli("benchmark", path, "--samples-file", tmp_path / "absent.json")
    assert code == 1 and "absent.json" in out


@pytest.mark.parametrize("text", ["typed", ""])
def test_input_text_and_input_file_together_are_refused(sdk, cli, tmp_path, text):
    path = _recipe(tmp_path)
    sample = tmp_path / "sample.txt"
    sample.write_text("from the file", encoding="utf-8")
    code, out = cli("test", path, "--input-text", text, "--input-file", sample)
    assert code == 1 and "not both" in out
    with pytest.raises(RecipeValidationError, match="not both"):
        sdk.test(path, input_text=text, input_file=sample)
    code, out = cli("test", path, "--input-file", sample)
    assert code == 0 and "from the file" in out


@pytest.mark.parametrize("runs", ["0", "-1"])
def test_benchmark_refuses_run_counts_below_one(cli, tmp_path, runs):
    code, out = cli("benchmark", _recipe(tmp_path), "--runs", runs)
    assert code == 1 and "runs" in out


@pytest.mark.parametrize("content", ["[]", "[null]", '["a", 1]', "["])
def test_benchmark_refuses_unusable_samples(cli, tmp_path, content):
    samples = tmp_path / "samples.json"
    samples.write_text(content, encoding="utf-8")
    code, out = cli("benchmark", _recipe(tmp_path), "--samples-file", samples)
    assert code == 1 and "samples" in out


@pytest.mark.parametrize(
    ("name", "content", "count", "chars"),
    [
        ("samples.json", '["音楽", "b"]', 2, 3),
        ("samples.json", '\ufeff["ab", "c"]', 2, 3),
        ("object.json", '{"a": 1}', 1, 8),
        ("notes.txt", "[draft", 1, 6),
    ],
)
def test_benchmark_reads_samples_as_utf8(cli, tmp_path, name, content, count, chars):
    samples = tmp_path / name
    samples.write_text(content, encoding="utf-8")
    code, out = cli("benchmark", _recipe(tmp_path), "--samples-file", samples)
    assert code == 0
    assert f"Samples tested        : {count}" in out
    assert f"Total chars processed : {chars}" in out


# ── catalog ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("content", [b"name: [\n", b"\xff"])
def test_one_broken_user_file_does_not_hide_the_other_recipes(tmp_path, content):
    (tmp_path / "a-broken.yaml").write_bytes(content)
    _recipe(tmp_path)
    engine = CompressionRecipeEngine()
    engine.load_from_dir(tmp_path)
    assert engine.list_recipes() == ["logs"]


@pytest.mark.parametrize(
    "hint", [None, "high", [0.1], 10**400, float("nan"), float("inf"), True, "1e308"]
)
def test_unusable_hint_in_a_user_file_does_not_stop_the_list(cli, tmp_path, monkeypatch, hint):
    monkeypatch.setattr(recipes, "_oss_engine", None)
    folder = tmp_path / "home" / "recipes"
    folder.mkdir(parents=True)
    _recipe(folder, action={"operations": [], "compression_hint": hint})
    _recipe(tmp_path, name="good", category="general").rename(folder / "good.yaml")
    code, out = cli("list")
    assert code == 0 and "good " in out and "logs" not in out
    assert "good" in [r.name for r in CompressionRecipeEngine().recipes_for_file("a.txt")]
