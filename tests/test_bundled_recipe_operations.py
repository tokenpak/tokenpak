"""Exercise a positive match and a real transformation for every shipped YAML."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tokenpak.compression import recipe_sdk
from tokenpak.compression.recipe_sdk import RecipeSDK

ROOT = Path(recipe_sdk.__file__).resolve().parents[1] / "recipes_oss"
REPEATED = (
    "Read the current working directory before choosing any paths for the generated documentation."
)
OBJECT = '{"id":42,"detail":"' + "complex " * 9 + '"}'
# Each fixture gives input, a fragment to retain, and a fragment to remove.
CASES = {
    "cfg-cicd-compression": (
        "# build\nsteps:\n  - run: |\n      one\n      two\n      three\n      fourth\n",
        "three",
        "fourth",
    ),
    "cfg-docker-trimming": (
        "# explanation\nFROM busybox\nRUN true\n",
        "FROM busybox",
        "# explanation",
    ),
    "cfg-env-dedup": ("# a comment\nMODE=old\nPORT=8000\nMODE=last\n", "MODE=last", "MODE=old"),
    "cfg-json-whitespace-normalization": ('{ "price": 12 }', '{"price":12}', '": '),
    "cfg-lockfile-trimming": ('{"integrity":"sha512-' + "x" * 90 + '"}', "sha512-", "x" * 64),
    "cfg-toml-comment-stripping": ("# summary\n[settings]\nport = 44", "port = 44", "# summary"),
    "cfg-yaml-comment-stripping": ('service:\n    name: "user #1" # note\n', "user #1", "# note"),
    "cp-ansi-escape-stripping": ("\x1b[31merror\x1b[0m", "error", "\x1b"),
    "cp-api-response-trimming": (
        '{"items":[1,2,3,4999],"note":"' + "α" * 230 + '"}',
        "_truncated",
        "4999",
    ),
    "cp-base64-truncation": ('"' + "Q" * 96 + '"', "Q" * 64 + "...", "Q" * 65),
    "cp-csv-sample-only": ("a,b\n1,x\n2,x\n3,x\n4,x\n5,x\n6,omit\n", "5,x", "6,omit"),
    "cp-git-diff-compression": (
        "diff --git a/a b/a\n@@ -1,6 +1,6 @@\n first\n middle\n discard\n near\n last\n-old\n+new\n",
        "+new",
        " discard",
    ),
    "cp-html-to-text": ("<SCRIPT>discard()</SCRIPT><p>keep</p>", "keep", "discard()"),
    "cp-log-output-compression": ("INFO ok\n" * 4 + "ERROR retry\n", "×4", "INFO ok\nINFO ok"),
    "cp-notebook-output-stripping": (
        '{"image/png": "' + "Q" * 90 + '", "source":"hello"}',
        "hello",
        "Q" * 64,
    ),
    "cp-repeated-json-dedup": ("[" + OBJECT + "," + OBJECT + "]", "_deduped", '},{"id":42'),
    "cp-shell-script-comment-stripping": (
        "#!/bin/sh\n# remove me\necho hi\n",
        "#!/bin/sh",
        "remove me",
    ),
    "cp-sql-normalization": (
        "select 'a--b' from events -- remove me\n where id = 3",
        "SELECT 'a--b' FROM",
        "remove me",
    ),
    "cp-stack-trace-trimming": (
        "Traceback (most recent call last):\n"
        + "".join(f'  File "f{i}.py", line 5\n    invoke()\n' for i in range(7))
        + "ValueError: details\n",
        "ValueError: details",
        "f6.py",
    ),
    "cp-xml-attribute-pruning": ('<a style="red" name="keep"/>', 'name="keep"', "style="),
    "gen-boilerplate-removal": (
        "# Copyright 2025\n# project notes\n\nanswer = 42\n",
        "answer = 42",
        "Copyright",
    ),
    "gen-duplicate-line-removal": ("alpha\n alpha \nsecond\n", "second", " alpha "),
    "gen-empty-block-pruning": ("alpha\n \n\t\nbeta", "beta", "\t"),
    "gen-excessive-newline-collapsing": ("hi\n\n\nthere", "\n\n", "\n\n\n"),
    "gen-filler-phrase-removal": (
        "Please note that the queue exists.",
        "queue exists",
        "Please note",
    ),
    "gen-long-url-shortening": ("see https://example.test/" + "x" * 135, "[URL]", "x" * 90),
    "gen-markdown-formatting-normalization": ("#Title\n## Valid\n", "# Title", "##Valid"),
    "gen-repeated-instruction-dedup": (
        REPEATED + "\n\n" + REPEATED + "\n\nLast",
        "Last",
        REPEATED + "\n\n" + REPEATED,
    ),
    "gen-trailing-context-truncation": (
        "The answer.\n---\nGenerated footer\n",
        "The answer.",
        "Generated footer",
    ),
    "gen-whitespace-normalization": ("hello   world   \nmore", "hello world\n", "   "),
    "go-comment-density-reduction": ("var x = 12  // note\n", "var x = 12", "// note"),
    "js-async-await-compression": (
        "async function load(){try { const x = await fetch(url); return x; } catch (err) { verbose(err); }}",
        "await fetch",
        "verbose(err)",
    ),
    "js-console-log-removal": ("const a = 1;\nconsole.log(a);\nuse(a);", "use(a)", "console.log"),
    "js-css-in-js-extraction": (
        "const Box = styled.div" + chr(96) + "color: red; " * 15 + chr(96),
        "styled.div",
        "color: red;",
    ),
    "js-import-dedup": (
        "import a from 'a';\nimport a from 'a';\nrun();\n",
        "import a",
        "'a';\nimport a",
    ),
    "js-jsx-component-signature": (
        "export function Card({user}) { return <b>{user}</b>; }\nconst Row = ({id}) => { return <span>{id}</span>; };",
        "Card({user})",
        "<b>",
    ),
    "js-package-json-trimming": ('{"name":"demo","scripts":{},"cache":"large"}', '"demo"', "large"),
    "js-react-prop-types-compression": (
        "Box.propTypes = {" + "title: PropTypes.string, " * 12 + "};",
        "Box.propTypes",
        "PropTypes.string",
    ),
    "js-require-dedup": (
        "const config = require('a');\nconst config = require('a');\nrun();",
        "require('a')",
        "');\nconst config",
    ),
    "js-test-skeleton": (
        "describe('group', () => { it('saves', () => { assertSaved(); }); });",
        "'saves'",
        "assertSaved",
    ),
    "md-bullet-list-dedup": ("- apple\n- pear\n- apple\n", "- pear", "pear\n- apple"),
    "md-code-block-compression": (
        "~~~py\n" + "".join(f"sample{i}\n" for i in range(55)) + "~~~\n",
        "sample19",
        "sample20",
    ),
    "md-heading-hierarchy-normalization": ("# Topic\n#### Child\n", "## Child", "#### Child"),
    "md-link-reference-consolidation": (
        "[read](https://example.test/guide) and [again](https://example.test/guide)",
        "https://example.test/guide",
        "](https://",
    ),
    "md-table-compression": (
        "| Keep | Gone | Size |\n| --- | :---: | ---: |\n| A | | 1 |\n",
        "Size",
        "Gone",
    ),
    "py-class-hierarchy-flatten": (
        "class Worker(Base):\n    def process(self):\n        return complicated()\n",
        "process(self)",
        "complicated()",
    ),
    "py-comment-density-reduction": ("x = 42  # comment\n", "x = 42", "# comment"),
    "py-decorator-body-removal": (
        "@cached\ndef count(x: int) -> int:\n    return x * 200\n",
        "@cached",
        "x * 200",
    ),
    "py-docstring-to-signature": (
        'def f():\n    """Public.\n    Long details."""\n    return 42\n',
        "Public.",
        "Long details",
    ),
    "py-exception-handler-compression": (
        "try:\n    read()\nexcept ValueError:\n    log()\n    cleanup()\n",
        "log()",
        "cleanup()",
    ),
    "py-fstring-simplification": ('print(f"hello {name}")', "{name}", 'f"'),
    "py-import-dedup-sort": (
        "import appcore\nimport os\nimport os\n",
        "import os\nimport appcore",
        "import os\nimport os",
    ),
    "py-init-dedup": ('__all__ = ["A", "B", "A"]\n', "__all__", '"B", "A"'),
    "py-test-skeleton": ("def test_write():\n    assert written()\n", "test_write()", "written()"),
    "py-type-hint-body-removal": (
        "def scale(x: int) -> int:\n    return x * 3\n",
        "x: int",
        "x * 3",
    ),
    "rs-comment-density-reduction": ("/// keep\n// remove\nfn run() {}", "/// keep", "// remove"),
    "ts-interface-extraction": (
        "export interface Task { name: string }\nexport function run() { doWork(); }\n",
        "interface Task",
        "doWork()",
    ),
}


def test_every_bundled_recipe_has_a_behavior_example():
    assert {p.stem for p in ROOT.glob("*.yaml")} == set(CASES)


@pytest.mark.parametrize("name", sorted(CASES))
def test_bundled_operation_matches_and_changes_a_real_sample(name):
    path = ROOT / (name + ".yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    pattern = data["pattern"]
    mode = pattern["match"]
    hint = "sample"
    if mode == "extension":
        hint += pattern["extensions"][0]
    elif mode == "filename":
        hint = pattern["filenames"][0]
    elif mode == "path_pattern":
        hint = ".github/workflows/build.yml"
    text, keep, remove = CASES[name]
    result = RecipeSDK().test(path, filename_hint=hint, input_text=text)
    assert result["pattern_match"]
    assert not result["warnings"]
    assert result["ops_applied"] == [op["type"] for op in data["action"]["operations"]]
    out = result["output_preview"]
    assert out != text
    assert keep in out
    assert remove not in out
    assert result["input_chars"] == len(text) and result["output_chars"] == len(out)
    if name in {
        "cp-api-response-trimming",
        "cp-repeated-json-dedup",
        "js-package-json-trimming",
        "cp-notebook-output-stripping",
    }:
        json.loads(out)


# The nine recipes whose YAML this change rewrote: flags became lists,
# replacement_fn went away and cp-sql-normalization uses SQL options.
CHANGED = (
    "cp-base64-truncation",
    "cp-html-to-text",
    "cp-sql-normalization",
    "gen-markdown-formatting-normalization",
    "gen-whitespace-normalization",
    "js-console-log-removal",
    "js-css-in-js-extraction",
    "js-react-prop-types-compression",
    "py-fstring-simplification",
)
REPO_COPY = Path(__file__).resolve().parents[1] / "recipes" / "oss"


@pytest.mark.parametrize("root", [ROOT, REPO_COPY], ids=["shipped", "repo-copy"])
def test_every_runtime_reader_accepts_the_shipped_recipe_shape(root):
    from tokenpak.compression.recipes import CompressionRecipeEngine
    from tokenpak.services.optimization.route_recipe_policy import (
        FidelityTier,
        RoutePolicy,
        _operations_safe_for_route,
        apply_policy,
        select_recipes,
    )

    engine = CompressionRecipeEngine()
    engine.load_from_dir(root)
    assert len(engine.list_recipes()) == len(CASES)
    sample = "SELECT 1;  -- x\n\n\n\nconsole.log(1);\n#Head\n" + "Q" * 90 + "\n"
    assert {r.name for r in engine.recipes_for_file("q.sql", sample)} >= {"cp-sql-normalization"}
    for name in engine.list_recipes():
        recipe = engine.get_recipe(name)
        assert 0 <= recipe.compression_hint <= 1
        for op in recipe.operations:
            assert isinstance(op["type"], str) and "replacement_fn" not in op
            assert isinstance(op.get("flags", []), list)
        assert isinstance(recipe.matches("x.sql", sample), bool)
        for lossless in (False, True):
            policy = RoutePolicy(
                route_class="probe",
                fidelity=FidelityTier.LOSSLESS_REQUIRED if lossless else FidelityTier.SEMANTIC_SAFE,
                recipe_names=(name,),
                lossless_required=lossless,
                max_lossless_hint=1.0,
            )
            assert [r.name for r in select_recipes(policy, engine=engine)] == [name]
            assert isinstance(apply_policy(sample, policy, engine=engine).text, str)
            if name in CHANGED:
                # Live routes run only their whitelist; none of these steps is on it,
                # before or after the rewrite, so the proxy output is unchanged.
                assert _operations_safe_for_route(recipe, lossless) == []


def test_changed_recipes_load_through_the_cli_and_the_proxy_preload(monkeypatch, capsys, tmp_path):
    import sys

    from tokenpak.cli import main
    from tokenpak.compression import recipes as recipes_module

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(recipes_module, "_oss_engine", None)
    engine = recipes_module.get_oss_engine()  # The proxy's startup preload.
    assert set(CHANGED) <= set(engine.list_recipes())
    assert "cp-sql-normalization" in {r.name for r in engine.recipes_for_file("q.sql")}
    for name in CHANGED:
        monkeypatch.setattr(sys, "argv", ["tokenpak", "demo", "--recipe", name])
        main()
        out = capsys.readouterr().out
        assert f"Recipe: {name}" in out and "Operations" in out
    sql = engine.get_recipe("cp-sql-normalization").operations
    assert sql == [
        {"type": "sql_uppercase_keywords", "strip_comments": True, "collapse_whitespace": True}
    ]
