"""Integration tests that resolve route-class compression policies against the
recipes that TokenPak ships.
"""

from __future__ import annotations

import pytest

from tokenpak.compression.recipes import CompressionRecipeEngine
from tokenpak.services.optimization.route_recipe_policy import (
    DEFAULT_POLICIES,
    RouteClass,
    apply_policy,
    select_recipes,
)


@pytest.fixture(autouse=True)
def _no_user_recipes(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))


@pytest.mark.parametrize(
    "route", [RouteClass.STATUS_CHECK, RouteClass.SUMMARIZATION, RouteClass.RESEARCH]
)
def test_prose_routes_resolve_the_filler_recipe(route):
    recipes = select_recipes(DEFAULT_POLICIES[route], engine=CompressionRecipeEngine())
    assert [r.name for r in recipes] == ["gen-filler-phrase-removal"]


@pytest.mark.parametrize(
    "route",
    [
        RouteClass.GIT_DIFF_REVIEW,
        RouteClass.CODE_REVIEW,
        RouteClass.DEBUGGING,
        RouteClass.TEST_FAILURE,
        RouteClass.LOG_ANALYSIS,
        RouteClass.SHELL_COMMAND_ANALYSIS,
        RouteClass.CONFIGURATION_INSPECTION,
        RouteClass.DOCUMENTATION_GENERATION,
    ],
)
def test_routes_without_a_shipped_recipe_leave_the_text_unchanged(route):
    """The recipes for these routes used operations that nothing carries out."""
    text = "# Title  \n\n\n\n2024-01-01 INFO a\n2024-01-01 INFO a\n@@ -1 +1 @@\n+ x\n"
    engine = CompressionRecipeEngine()
    assert select_recipes(DEFAULT_POLICIES[route], content_sample=text, engine=engine) == []
    assert apply_policy(text, route_class=route, engine=engine).text == text


def test_every_default_policy_recipe_is_bundled():
    engine = CompressionRecipeEngine()
    engine.load_from_dir()  # only the bundled recipes
    bundled = set(engine.list_recipes())
    missing = {
        route: sorted(set(policy.recipe_names) - bundled)
        for route, policy in DEFAULT_POLICIES.items()
        if set(policy.recipe_names) - bundled
    }
    assert not missing, f"policies name recipes that are not bundled: {missing}"


def test_no_optimize_returns_empty_for_unknown_route():
    policy = DEFAULT_POLICIES[RouteClass.UNKNOWN]
    assert select_recipes(policy, content_sample="") == []
