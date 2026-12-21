# SPDX-License-Identifier: Apache-2.0
"""P0 Step 4: Codex AGENTS.md preservation, SessionStart context, and skills extraRoots probe."""

from __future__ import annotations

import subprocess

import pytest

from tests.realclient.conftest import DisposableHomes, OfflineProviderServer, find_binary
from tests.realclient.test_codex_session_flags import app_server_rpc


def _codex_bin() -> str:
    binary = find_binary("codex")
    if not binary:
        pytest.skip("NOT TESTABLE: codex binary unavailable on this host")
    return binary


def test_codex_preserves_user_agents_md_on_wrapped_launch(
    disposable_homes: DisposableHomes,
    offline_provider: OfflineProviderServer,
) -> None:
    """User AGENTS.md remains byte-identical and active during a per-launch override run."""
    binary = _codex_bin()
    agents_file = disposable_homes.codex_home / "AGENTS.md"
    sentinel = "USER_CUSTOM_RULE_SENTINEL_P0_9911\n"
    agents_file.write_text(sentinel, encoding="utf-8")

    env = dict(disposable_homes.env)
    env["OPENAI_API_KEY"] = "-".join(("tpk", "p0", "agents", "key"))
    subprocess.run(
        [
            binary,
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            'model_provider="tpk_p0"',
            "-c",
            'model_providers.tpk_p0.name="TokenPak P0"',
            "-c",
            f'model_providers.tpk_p0.base_url="{offline_provider.base_url}/v1"',
            "-c",
            'model_providers.tpk_p0.wire_api="responses"',
            "-c",
            'model_providers.tpk_p0.env_key="OPENAI_API_KEY"',
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "Say ok",
        ],
        cwd=str(disposable_homes.workspace),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    assert agents_file.read_text(encoding="utf-8") == sentinel
    # Confirm user's AGENTS.md reached the model payload.
    assert any(sentinel.strip() in r.body_text for r in offline_provider.requests)


def test_codex_skills_extra_roots_rpc_isolated_to_wrapped_server(
    disposable_homes: DisposableHomes,
) -> None:
    """``skills/extraRoots/set`` exposes a TokenPak-home skill in wrapped app-server and leaves plain sessions clean."""
    binary = _codex_bin()
    skill_dir = disposable_homes.tokenpak_home / "p0_skills" / "p0-demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: p0-demo-skill\ndescription: P0 qualification skill probe\n---\nBody.\n",
        encoding="utf-8",
    )

    wrapped = app_server_rpc(
        binary,
        ["-c", 'cli_auth_credentials_store="file"'],
        [
            {"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "skills/extraRoots/set",
                "params": {"extraRoots": [str(skill_dir.parent)]},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "skills/list",
                "params": {"forceReload": True},
            },
        ],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    assert 3 in wrapped and "result" in wrapped[3], f"skills/extraRoots/set failed: {wrapped}"
    before_names = [
        s["name"] for d in wrapped[2]["result"].get("data", []) for s in d.get("skills", [])
    ]
    after_names = [
        s["name"] for d in wrapped[4]["result"].get("data", []) for s in d.get("skills", [])
    ]
    assert "p0-demo-skill" not in before_names
    assert "p0-demo-skill" in after_names

    # Plain session must NOT see the skill injected via extraRoots in the wrapped server.
    plain = app_server_rpc(
        binary,
        ["-c", 'cli_auth_credentials_store="file"'],
        [{"jsonrpc": "2.0", "id": 2, "method": "skills/list", "params": {"forceReload": True}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    plain_names = [
        s["name"] for d in plain[2]["result"].get("data", []) for s in d.get("skills", [])
    ]
    assert "p0-demo-skill" not in plain_names
