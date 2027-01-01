# SPDX-License-Identifier: Apache-2.0
"""The secret check before a commit is the secret scan of CI."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _check(config: dict) -> None:
    scan = yaml.safe_load((ROOT / ".github/workflows/secret-scan.yml").read_text(encoding="utf-8"))
    (install,) = [
        s for s in scan["jobs"]["gitleaks"]["steps"] if s.get("name") == "Install gitleaks"
    ]
    (repo,) = [repo for repo in config["repos"] if repo["repo"].endswith("/gitleaks/gitleaks")]
    assert repo["rev"] == "v" + install["env"]["GITLEAKS_VERSION"]
    # No arguments and no exceptions of its own: gitleaks then reads .gitleaks.toml.
    assert repo["hooks"] == [{"id": "gitleaks", "name": "Detect secrets"}]
    for repo in config["repos"]:
        for hook in repo["hooks"]:
            args = hook.get("args", [])
            if "--baseline" in args:
                assert (ROOT / args[args.index("--baseline") + 1]).is_file(), hook["id"]


def _config() -> dict:
    return yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))


def test_the_secret_check_is_the_one_of_ci() -> None:
    _check(_config())


@pytest.mark.parametrize(
    "change",
    [
        lambda repo: repo.update(rev="v8.0.0"),
        lambda repo: repo["hooks"][0].update(args=["--config", "other.toml"]),
        lambda repo: repo["hooks"][0].update(exclude="tests/"),
        lambda repo: repo["hooks"][0].update(stages=["manual"]),
        lambda repo: repo["hooks"].clear(),
        lambda repo: repo["hooks"].append({"id": "x", "args": ["--baseline", ".none.baseline"]}),
    ],
)
def test_a_weaker_secret_check_is_found(change) -> None:
    config = _config()
    change(next(repo for repo in config["repos"] if repo["repo"].endswith("/gitleaks/gitleaks")))
    with pytest.raises(AssertionError):
        _check(config)
