"""Tests for OSS compression recipes (YAML) and CompressionRecipeEngine.

Covers: loading, schema validation, category counts, file matching,
and per-category sample recipe content checks.

The recipes under test are the ones the package ships, in
``tokenpak/recipes_oss/``: that directory is what the loader reads and what
``pyproject.toml`` packages, so it is what ``tokenpak recipe list`` counts. A
second copy of the same files sits in ``recipes/oss/`` at the repository root.
It is not packaged, and one test below keeps it identical to the shipped copy.
"""

from __future__ import annotations

# Allow running from project root
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from tokenpak import _cli_core
from tokenpak.compression import recipes
from tokenpak.compression.recipe_sdk import RecipeSDK, RecipeValidationError, _apply_operations
from tokenpak.compression.recipes import (
    _OSS_RECIPES_DIR,
    _REMOVED_RECIPES,
    CompressionRecipe,
    CompressionRecipeEngine,
)

# The shipped recipes: the directory the loader reads and the wheel packages.
RECIPES_DIR = Path(__file__).parent.parent / "tokenpak" / "recipes_oss"
# A second copy at the repository root. It is not packaged.
REPO_ROOT_RECIPES_DIR = Path(__file__).parent.parent / "recipes" / "oss"


# ─── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def engine() -> CompressionRecipeEngine:
    eng = CompressionRecipeEngine()
    eng.load_from_dir(RECIPES_DIR)
    return eng


# ─── Schema / loading tests ──────────────────────────────────────────────────


def test_recipes_dir_exists():
    assert RECIPES_DIR.exists(), f"shipped recipes dir missing: {RECIPES_DIR}"


def test_recipes_dir_is_the_directory_the_loader_reads():
    """The directory these tests count is the one the loader packages and reads."""
    assert RECIPES_DIR.resolve() == Path(_OSS_RECIPES_DIR).resolve()


def test_shipped_yaml_file_count():
    files = list(RECIPES_DIR.glob("*.yaml")) + list(RECIPES_DIR.glob("*.yml"))
    assert len(files) == 21, f"Expected 21 recipe files, found {len(files)}"


def test_engine_loads_all_shipped_recipes(engine):
    assert len(engine.list_recipes()) == 21


def _recipe_bytes(root: Path) -> dict[str, bytes]:
    return {
        f.name: f.read_bytes() for f in sorted(list(root.glob("*.yaml")) + list(root.glob("*.yml")))
    }


def test_repo_root_copy_is_identical_to_the_shipped_recipes():
    """``recipes/oss/`` must not drift from ``tokenpak/recipes_oss/``.

    Only the shipped directory reaches users, so a recipe added to one tree and
    not the other would change what the repository shows without changing the
    package (or the reverse).
    """
    if not REPO_ROOT_RECIPES_DIR.is_dir():
        pytest.skip(f"no repository-root recipe copy at {REPO_ROOT_RECIPES_DIR}")
    shipped = _recipe_bytes(RECIPES_DIR)
    copy = _recipe_bytes(REPO_ROOT_RECIPES_DIR)
    only_shipped = sorted(set(shipped) - set(copy))
    only_copy = sorted(set(copy) - set(shipped))
    different = sorted(n for n in set(shipped) & set(copy) if shipped[n] != copy[n])
    assert not (only_shipped or only_copy or different), (
        f"recipes/oss/ differs from tokenpak/recipes_oss/: "
        f"only shipped={only_shipped}, only repo-root={only_copy}, different={different}"
    )


def test_each_yaml_is_valid_schema():
    """Every YAML must parse into a valid CompressionRecipe without error."""
    errors = []
    for f in sorted(RECIPES_DIR.glob("*.yaml")):
        with f.open() as fh:
            data = yaml.safe_load(fh)
        try:
            CompressionRecipe.from_dict(data, source=str(f))
        except (ValueError, TypeError) as exc:
            errors.append(f"{f.name}: {exc}")
    assert not errors, "Schema errors:\n" + "\n".join(errors)


def test_no_duplicate_names(engine):
    names = engine.list_recipes()
    assert len(names) == len(set(names)), "Duplicate recipe names found"


def test_summary_total(engine):
    s = engine.summary()
    assert s["total"] == 21


def _write_user_recipe(path: Path, *, name: str, ext: str = ".user") -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "name": name,
                "category": "user",
                "description": f"User recipe {name}",
                "pattern": {"match": "extension", "extensions": [ext]},
                "action": {
                    "compression_hint": 0.42,
                    "operations": [{"type": "remove_lines_matching", "pattern": "^DEBUG"}],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_default_engine_loads_tokenpak_home_recipes(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    user_dir = tmp_path / "recipes"
    user_dir.mkdir()
    _write_user_recipe(user_dir / "zz-user-local.yaml", name="zz-user-local", ext=".zz")

    eng = CompressionRecipeEngine()

    assert "zz-user-local" in eng.list_recipes()
    assert len(eng.list_recipes()) == 22
    assert "zz-user-local" in [r.name for r in eng.recipes_for_file("sample.zz")]


def test_user_recipes_shadow_packaged_names(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    user_dir = tmp_path / "recipes"
    user_dir.mkdir()
    _write_user_recipe(
        user_dir / "py-docstring-to-signature.yaml",
        name="py-docstring-to-signature",
        ext=".zz",
    )

    eng = CompressionRecipeEngine()
    recipe = eng.get_recipe("py-docstring-to-signature")

    assert recipe is not None
    assert recipe.category == "user"
    assert recipe.matches(filename="sample.zz")
    assert not recipe.matches(filename="models.py")


# ─── Category count tests ─────────────────────────────────────────────────────


def test_category_general_count(engine):
    assert len(engine.by_category("general")) == 5


def test_category_python_count(engine):
    assert len(engine.by_category("python")) == 3


def test_category_javascript_count(engine):
    assert len(engine.by_category("javascript")) == 3


def test_category_config_count(engine):
    assert len(engine.by_category("config")) == 2


def test_category_common_patterns_count(engine):
    assert len(engine.by_category("common_patterns")) == 6


def test_category_go_count(engine):
    assert len(engine.by_category("go")) == 1


def test_category_rust_count(engine):
    assert len(engine.by_category("rust")) == 1


def test_categories_cover_every_shipped_recipe(engine):
    assert engine.categories() == [
        "common_patterns",
        "config",
        "general",
        "go",
        "javascript",
        "python",
        "rust",
    ]


# ─── GENERAL recipes ─────────────────────────────────────────────────────────


def test_gen_whitespace_normalization_exists(engine):
    r = engine.get_recipe("gen-whitespace-normalization")
    assert r is not None
    assert r.match_mode == "any"


def test_gen_filler_phrase_removal_has_operation(engine):
    r = engine.get_recipe("gen-filler-phrase-removal")
    assert r is not None
    ops = r.operations
    assert any(op.get("type") == "regex_replace" for op in ops)


# ─── PYTHON recipes ──────────────────────────────────────────────────────────


def test_py_docstring_to_signature_matches_py(engine):
    r = engine.get_recipe("py-docstring-to-signature")
    assert r is not None
    assert r.matches(filename="models.py")
    assert not r.matches(filename="index.html")


# ─── JAVASCRIPT recipes ───────────────────────────────────────────────────────


# ─── CONFIG recipes ───────────────────────────────────────────────────────────


# ─── COMMON PATTERNS recipes ─────────────────────────────────────────────────


def test_cp_html_to_text_matches_html(engine):
    r = engine.get_recipe("cp-html-to-text")
    assert r is not None
    assert r.matches(filename="index.html")
    assert r.matches(filename="page.htm")


def test_js_console_log_removal_matches_js_ts(engine):
    r = engine.get_recipe("js-console-log-removal")
    assert r is not None
    assert r.matches(filename="app.js")
    assert r.matches(filename="app.ts")
    assert not r.matches(filename="app.py")


def test_cfg_toml_matches_toml(engine):
    r = engine.get_recipe("cfg-toml-comment-stripping")
    assert r is not None
    assert r.matches(filename="config.toml")
    assert not r.matches(filename="config.yaml")


# ─── Operations and removed recipes ──────────────────────────────────────────


def test_every_shipped_operation_is_carried_out(engine):
    """A bundled recipe may only use operations that the recipe code runs."""
    not_run = [
        f"{name}: {op.get('type')}"
        for name in engine.list_recipes()
        for op in engine.get_recipe(name).operations
        # An operation that runs reports its type; some need valid JSON input.
        if not any(op.get("type") in _apply_operations(text, [op])[1] for text in ("a\n", "{}"))
    ]
    assert not not_run, f"operations that nothing carries out: {not_run}"


def test_removed_recipes_are_not_shipped(engine):
    assert len(_REMOVED_RECIPES) == 36
    assert not _REMOVED_RECIPES & set(engine.list_recipes())


def test_demo_explains_a_removed_recipe(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr(recipes, "_oss_engine", None)
    for name, expected in (
        ("cp-git-diff-compression", "no longer included in TokenPak"),
        ("no-such-recipe", "Recipe 'no-such-recipe' not found."),
    ):
        args = _cli_core.build_parser().parse_args(["demo", "--recipe", name])
        args.func(args)
        assert expected in capsys.readouterr().out


@pytest.mark.parametrize("action", ["validate", "test", "benchmark"])
def test_sdk_explains_a_removed_recipe_file(action):
    with pytest.raises(RecipeValidationError, match="File not found.*no longer included"):
        getattr(RecipeSDK(), action)(RECIPES_DIR / "cp-git-diff-compression.yaml")


def test_own_recipe_may_use_a_removed_name(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    (tmp_path / "recipes").mkdir()
    name = "cp-git-diff-compression"
    _write_user_recipe(tmp_path / "recipes" / f"{name}.yaml", name=name)
    recipe = CompressionRecipeEngine().get_recipe(name)
    assert recipe is not None and recipe.category == "user"


# ─── recipes_for_file ordering ───────────────────────────────────────────────


def test_recipes_for_file_sorted_by_hint_desc(engine):
    recipes = engine.recipes_for_file("data.csv")
    if len(recipes) >= 2:
        hints = [r.compression_hint for r in recipes]
        assert hints == sorted(hints, reverse=True)


def test_recipes_for_file_python(engine):
    recipes = engine.recipes_for_file("utils.py")
    names = [r.name for r in recipes]
    assert "py-docstring-to-signature" in names
    assert "py-comment-density-reduction" in names


def test_recipes_for_file_html(engine):
    recipes = engine.recipes_for_file("index.html")
    names = [r.name for r in recipes]
    assert "cp-html-to-text" in names


# ─── No executable code in recipe files ──────────────────────────────────────


def test_no_executable_code_in_yamls():
    """Recipes must be purely declarative — no Python/JS snippets."""
    dangerous = ["exec(", "eval(", "import os", "subprocess", "__import__"]
    violations = []
    for f in RECIPES_DIR.glob("*.yaml"):
        text = f.read_text()
        for d in dangerous:
            if d in text:
                violations.append(f"{f.name}: contains '{d}'")
    assert not violations, "Executable code found:\n" + "\n".join(violations)


# ─── CompressionRecipe.from_dict validation ───────────────────────────────────


def test_from_dict_missing_field_raises():
    with pytest.raises(ValueError, match="missing field"):
        CompressionRecipe.from_dict(
            {"name": "x", "category": "general", "description": "d"},
            source="test",
        )


def test_from_dict_empty_name_raises():
    with pytest.raises(ValueError, match="empty name"):
        CompressionRecipe.from_dict(
            {
                "name": "  ",
                "category": "general",
                "description": "d",
                "pattern": {"match": "any"},
                "action": {"operations": []},
            },
            source="test",
        )


def test_from_dict_valid():
    r = CompressionRecipe.from_dict(
        {
            "name": "my-recipe",
            "category": "general",
            "description": "A test recipe",
            "pattern": {"match": "any"},
            "action": {
                "operations": [{"type": "regex_replace", "pattern": r"\s+", "replacement": " "}]
            },
        },
        source="test",
    )
    assert r.name == "my-recipe"
    assert r.match_mode == "any"
    assert len(r.operations) == 1
