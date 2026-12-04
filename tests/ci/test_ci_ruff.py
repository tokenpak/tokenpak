"""Keep the pre-push wrapper's arguments in sync with the CI lint job."""

from collections import Counter

import yaml

from scripts import ci_ruff


def test_wrapper_checks_match_ci_lint_commands() -> None:
    workflow = yaml.load(ci_ruff.WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    (step,) = (
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if step["name"] == "Lint and format with pinned Ruff"
    )
    # CI and the wrapper run the checks in different orders. Compare complete
    # lines so omitted paths, extra flags, and shell suffixes are visible.
    ci_commands = Counter(line.strip() for line in step["run"].splitlines() if line.strip())
    wrapper_commands = Counter(" ".join(("ruff", *check)) for check in ci_ruff.CHECKS)
    assert wrapper_commands == ci_commands
