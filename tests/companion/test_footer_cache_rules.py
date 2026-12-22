# SPDX-License-Identifier: Apache-2.0
"""Comprehensive provider cache-window and Sub/API connection badge tests (PR-C4d)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from tokenpak.companion import _footer
from tokenpak.companion.codex import _statusline as codex_sl
from tokenpak.status import _footer_config as cfg


def _claude_payload(
    *,
    sid: str = "c4d-claude-1",
    input_tokens: int = 10_000,
    cache_read: int = 80_000,
    cache_create: int = 0,
    cost: float = 0.42,
    rate_limits: dict | None = None,
    prompt_cache: dict | None = None,
) -> dict:
    payload: dict = {
        "session_id": sid,
        "context_window": {
            "used_percentage": 35.0,
            "current_usage": {
                "input_tokens": input_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
        },
        "cost": {"total_cost_usd": cost},
    }
    if rate_limits is not None:
        payload["rate_limits"] = rate_limits
    if prompt_cache is not None:
        payload["prompt_cache"] = prompt_cache
    return payload


def test_connection_badge_is_on_by_default_in_all_presets() -> None:
    for name, items in cfg.PRESETS.items():
        assert "connection" in items, f"preset {name!r} missing 'connection' widget"


def test_claude_prompt_cache_warm_cold_and_not_observed(tmp_path: Path) -> None:
    t0 = 1_800_000_000.0
    warm = _footer.format_footer(
        _claude_payload(
            rate_limits={"five_hour": {"used_percentage": 20.0}},
            prompt_cache={
                "ttl": "1h",
                "expires_at": t0 + 3500.0,
                "warm": True,
                "caching_observed": True,
            },
        ),
        client="claude",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "Sub" in warm
    assert "API-equiv $0.4200" in warm
    assert "Hot 58m20s" in warm

    cold = _footer.format_footer(
        _claude_payload(
            rate_limits={"five_hour": {"used_percentage": 20.0}},
            prompt_cache={"ttl": "1h", "expires_at": None, "warm": False, "caching_observed": True},
        ),
        client="claude",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "Expired (cold start)" in cold

    none_obs = _footer.format_footer(
        _claude_payload(
            rate_limits={"five_hour": {"used_percentage": 20.0}},
            prompt_cache={
                "ttl": "5m",
                "expires_at": None,
                "warm": False,
                "caching_observed": False,
            },
        ),
        client="claude",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "no cache seen" in none_obs


def test_claude_sub_credits_bedrock_and_env_precedence(tmp_path: Path) -> None:
    t0 = 1_800_000_000.0
    # Sub·credits when 5h plan hits 100% -> drops to 5m
    credits = _footer.format_footer(
        _claude_payload(
            sid="c4d-cred",
            rate_limits={"five_hour": {"used_percentage": 100.0}},
        ),
        client="claude",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "Sub·credits" in credits
    assert "~5m00s" in credits

    # API·Bedrock
    bedrock = _footer.format_footer(
        _claude_payload(sid="c4d-bed"),
        client="claude",
        environ={"CLAUDE_CODE_USE_BEDROCK": "1"},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "API·Bedrock" in bedrock
    assert "API-equiv" not in bedrock
    assert "~5m00s" in bedrock

    # Env override precedence: FORCE_PROMPT_CACHING_5M > CLAUDE_CODE_PROMPT_CACHE_TTL > ENABLE_PROMPT_CACHING_1H
    forced_5m = _footer.format_footer(
        _claude_payload(sid="c4d-f5", rate_limits={"five_hour": {"used_percentage": 10.0}}),
        client="claude",
        environ={"FORCE_PROMPT_CACHING_5M": "1", "ENABLE_PROMPT_CACHING_1H": "1"},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "~5m00s" in forced_5m

    # TOKENPAK_CACHE_TTL labels itself as an override
    override = _footer.format_footer(
        _claude_payload(sid="c4d-ovr"),
        client="claude",
        environ={"TOKENPAK_CACHE_TTL": "15m", "TOKENPAK_CONNECTION": "api"},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "(override)" in override


def test_gemini_cli_data_driven_2027_01_12_and_invalidation(tmp_path: Path) -> None:
    secret_val = "-".join(("AIza", "synthetic", "never", "logged", "999"))
    env_api = {"GEMINI_API_KEY": secret_val}
    pre_2027 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp()
    post_2027 = datetime(2027, 1, 12, 0, 5, tzinfo=timezone.utc).timestamp()

    base_payload = {
        "session_id": "gem-cli-1",
        "model": "gemini-4-neon",
        "context_window": {
            "used_percentage": 20.0,
            "current_usage": {"input_tokens": 5000, "cache_read_input_tokens": 10000},
        },
        "cost": {"total_usd": 0.15},
    }

    # Before 2027-01-12: best effort, no countdown, secret never leaked
    before_line = _footer.format_footer(
        base_payload,
        client="gemini-cli",
        environ=env_api,
        session_dir=tmp_path,
        now_epoch=pre_2027,
    )
    assert "API" in before_line
    assert "best effort" in before_line
    assert secret_val not in before_line

    # From 2027-01-12 on Gemini 4: >=5m minimum countdown (fresh session so 22 days did not elapse)
    after_line = _footer.format_footer(
        {**base_payload, "session_id": "gem-cli-2"},
        client="gemini-cli",
        environ=env_api,
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "API" in after_line
    assert "≥~5m00s" in after_line or "Hot ≥" in after_line

    # Older / unidentified / unrecognized-prefix / invalid-calendar-date Gemini API models
    # do NOT inherit Gemini 4's dated 5m window
    for sid, mod in (
        ("gem-old", "gemini-3.8-flash"),
        ("gem-nomodel", ""),
        ("gem-prefix", "gemini-4-neon-custom-experimental"),
        ("gem-baddate", "gemini-4-neon-20270231"),
    ):
        payload_other = {**base_payload, "session_id": sid}
        if mod:
            payload_other["model"] = mod
        else:
            payload_other.pop("model", None)
        other_line = _footer.format_footer(
            payload_other,
            client="gemini-cli",
            environ=env_api,
            session_dir=tmp_path,
            now_epoch=post_2027,
        )
        assert "best effort" in other_line
        assert "≥~5m" not in other_line

    # Gemini post-cutoff labels refresh as (implied)
    assert "(implied)" in after_line

    # STOP rule: TOKENPAK_CACHE_TTL override MUST NOT synthesize a countdown on
    # pre-cutoff Gemini CLI (no documented window).
    pre_override = _footer.format_footer(
        {**base_payload, "session_id": "gem-pre-ovr"},
        client="gemini-cli",
        environ={**env_api, "TOKENPAK_CACHE_TTL": "15m"},
        session_dir=tmp_path,
        now_epoch=pre_2027,
    )
    assert "best effort" in pre_override
    assert "15m" not in pre_override

    # Production gemini._statusline.format_status routes Gemini CLI payloads cleanly.
    from tokenpak.companion.gemini import _statusline as gem_sl

    prod_line = gem_sl.format_status(
        {**base_payload, "session_id": "gem-prod", "auth_type": "gemini-api-key"},
        environ={},
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "API" in prod_line
    assert "(implied)" in prod_line

    # Presence-only proof without overriding __contains__ (matches Python 3.10 os.environ
    # where Mapping.__contains__ calls __getitem__): iterating keys NEVER reads the value.
    from collections.abc import Mapping

    class _NoReadEnv(Mapping[str, str]):
        def __init__(self, keys: set[str]) -> None:
            self._keys = keys

        def __getitem__(self, key: str) -> str:
            if key == "GEMINI_API_KEY":
                raise AssertionError("GEMINI_API_KEY value must never be read")
            raise KeyError(key)

        def __iter__(self):
            return iter(self._keys)

        def __len__(self) -> int:
            return len(self._keys)

    conn, detail = _footer._gemini_cli_connection({}, _NoReadEnv({"GEMINI_API_KEY"}))
    assert (conn, detail) == ("api", "")

    # Plan-% rate-limit widgets are suppressed on API connections (never mixed with API).
    from tokenpak.status._footer_engine import (
        FooterInput,
        FooterLayout,
        LimitWindow,
        build_footer_model,
        render_text,
    )

    api_with_limits = render_text(
        build_footer_model(
            FooterInput(
                now=post_2027,
                connection="api",
                cost_usd=0.25,
                limits=(LimitWindow("5h", "5h", 85.0),),
            ),
            FooterLayout((("connection", "rate-5h", "session-cost"),), {}),
            100,
        )
    )
    assert "API" in api_with_limits
    assert "85%" not in api_with_limits

    # Turn adding < 2050 tokens -> no cache (not Hot)
    small_turn = _footer.format_footer(
        {**base_payload, "session_id": "gem-small", "turn_added_tokens": 1000},
        client="gemini-cli",
        environ=env_api,
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "no cache" in small_turn
    assert "Hot" not in small_turn

    # thinking_level change -> Expired (cold start)
    cold_turn = _footer.format_footer(
        {**base_payload, "session_id": "gem-cold", "thinking_level_changed": True},
        client="gemini-cli",
        environ=env_api,
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "Expired" in cold_turn

    # Vertex and Google sign-in show unknown (no countdown)
    vertex_line = _footer.format_footer(
        {**base_payload, "session_id": "gem-vtx"},
        client="gemini-cli",
        environ={"GOOGLE_GENAI_USE_VERTEXAI": "1"},
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "API·Vertex" in vertex_line
    assert "unknown" in vertex_line

    sub_line = _footer.format_footer(
        {**base_payload, "session_id": "gem-sub", "auth_type": "oauth-personal"},
        client="gemini-cli",
        environ={},
        session_dir=tmp_path,
        now_epoch=post_2027,
    )
    assert "Sub" in sub_line
    assert "unknown" in sub_line


def test_antigravity_and_below_minimum_prefix_and_unknown_mode(tmp_path: Path) -> None:
    t0 = 1_800_000_000.0
    # Antigravity -> unknown (no countdown)
    agy = _footer.format_footer(
        {
            "conversation_id": "agy-c4d-1",
            "context_window": {
                "used_percentage": 15.0,
                "current_usage": {"input_tokens": 5000, "cache_read_input_tokens": 5000},
            },
            "quota": {"gemini-weekly": {"remaining_fraction": 0.8}},
        },
        client="antigravity",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "Sub" in agy
    assert "unknown" in agy

    # Below Claude 512 minimum prefix -> no cache
    tiny = _footer.format_footer(
        _claude_payload(sid="c4d-tiny", input_tokens=200, cache_read=0, cache_create=0),
        client="claude",
        environ={"TOKENPAK_CONNECTION": "api"},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "no cache" in tiny

    # Unknown Claude mode shows ? and unknown (never guesses 5m or 1h)
    unk = _footer.format_footer(
        _claude_payload(sid="c4d-unk"),
        client="claude",
        environ={},
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "?" in unk
    assert "unknown" in unk


def test_codex_chatgpt_has_no_countdown_and_api_has_minimum_window() -> None:
    # ChatGPT sign-in has no documented expiry (window_seconds is None) even with override
    sub_rule = codex_sl._rule("subscription", lifetime=1800.0, is_override=True)
    assert sub_rule.window_seconds is None
    assert "no documented expiry" in sub_rule.label

    # API key uses minimum window (30m default, 12h when requested) + 1024-token min prefix
    api_30m = codex_sl._rule("api", lifetime=1800.0)
    assert api_30m.window_seconds == 1800.0
    assert api_30m.is_minimum is True
    assert api_30m.is_override is False
    assert api_30m.min_prefix_tokens == 1024

    api_12h = codex_sl._rule("api", lifetime=43200.0)
    assert api_12h.window_seconds == 43200.0
    assert api_12h.is_minimum is True
    assert api_12h.is_override is False
    assert api_12h.min_prefix_tokens == 1024

    # Any TOKENPAK_CACHE_TTL override on Codex API — including 30m and 12h — carries is_override=True
    for ttl_s in (900.0, 1800.0, 43200.0):
        api_ovr = codex_sl._rule("api", lifetime=ttl_s, is_override=True)
        assert api_ovr.is_override is True
        assert api_ovr.min_prefix_tokens == 1024


def test_r5_stop_rule_proxy_ttl_ignored_and_api_spend_limit_preserved(tmp_path: Path) -> None:
    """Covers Claude R4 P1/P2 findings through production footer entrypoints:
    - Proxy snapshot ttl_seconds is ignored on ALL undocumented-window modes (Gemini
      pre-cutoff/Vertex/Google sign-in, Codex ChatGPT sign-in, Antigravity), BOTH
      with AND without 'connection' in layout.items.
    - API connections suppress subscription plan-% (rate-5h/rate-7d) while keeping
      gateway spend limits (rate-other).
    - Codex API TOKENPAK_CACHE_TTL=30m and 12h show '(override)'.
    """
    import json

    from tokenpak.companion.gemini import _statusline as agy_sl
    from tokenpak.status import _footer_config as fcfg

    t0 = 1_798_000_000.0  # 2026-12-23 UTC (pre-cutoff for Gemini 4)
    status_dir = tmp_path / "status"
    status_dir.mkdir(parents=True, exist_ok=True)

    def _seed_proxy_ttl(sid: str, ttl_val: int = 300) -> None:
        (status_dir / f"{sid}.json").write_text(
            json.dumps(
                {
                    "session_id": sid,
                    "generated_at": t0,
                    "expires_at": t0 + 60,
                    "ttl_seconds": ttl_val,
                    "session_economics": {
                        "as_of": "2026-12-23T00:00:00Z",
                        "state": {
                            "cache_ttl_seconds": {"state": "observed", "value": ttl_val},
                            "idle_seconds": {"state": "observed", "value": 5},
                            "cache_state": "warm",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    # 1. Gemini pre-cutoff, Vertex, and Google sign-in ignore proxy ttl_seconds
    #    even when connection badge is omitted (items="cache-ttl").
    for sid, auth_type, expected_label in (
        ("gem-pre-ttl", "gemini-api-key", "best effort"),
        ("gem-vtx-ttl", "vertex-ai", "unknown"),
        ("gem-sub-ttl", "oauth-personal", "unknown"),
    ):
        _seed_proxy_ttl(sid, 300)
        payload = {
            "session_id": sid,
            "model": {"id": "gemini-4-neon"},
            "auth_type": auth_type,
            "context_window": {
                "context_window_size": 1_000_000,
                "used_percentage": 5,
                "current_usage": {
                    "input_tokens": 5_000,
                    "cache_read_input_tokens": 20_000,
                    "cache_creation_input_tokens": 0,
                },
            },
        }
        for items in ("connection,cache-ttl", "cache-ttl"):
            out = agy_sl.format_status(
                payload,
                environ={fcfg.ITEMS_ENV: items, "TOKENPAK_CACHE_TTL": "5m"},
                session_dir=tmp_path,
                now_epoch=t0,
            )
            assert f"Cache {expected_label}" in out
            assert "Hot" not in out and "Warm" not in out and "exp " not in out

    # 2. Antigravity ignores proxy ttl_seconds & TOKENPAK_CACHE_TTL with or without badge.
    _seed_proxy_ttl("agy-stop-1", 300)
    _footer.touch_cache_clock(tmp_path, "agy-stop-1", now_epoch=t0 - 10)
    agy_payload = {
        "conversation_id": "agy-stop-1",
        "model": {"id": "gemini-4-neon"},
        "quota": {"buckets": [{"label": "5h", "used_percentage": 10}]},
        "context_window": {"context_window_size": 200_000, "used_percentage": 10},
    }
    for items in ("connection,cache-ttl", "cache-ttl"):
        out_agy = agy_sl.format_status(
            agy_payload,
            environ={fcfg.ITEMS_ENV: items, "TOKENPAK_CACHE_TTL": "5m"},
            session_dir=tmp_path,
            now_epoch=t0,
        )
        assert "Cache unknown" in out_agy
        assert "Cache exp" not in out_agy

    # 3. Codex ChatGPT sign-in ignores proxy ttl_seconds & TOKENPAK_CACHE_TTL with or without badge.
    _seed_proxy_ttl("codex-sub-1", 300)
    for items in ("connection,cache-ttl", "cache-ttl"):
        cf = codex_sl.CodexFooter()
        env = {
            fcfg.ITEMS_ENV: items,
            "TOKENPAK_COMPANION_SESSION_DIR": str(tmp_path),
            "TOKENPAK_CACHE_TTL": "5m",
        }
        base_state = {
            "account": {
                "rate_limits": [
                    {
                        "limit_id": "codex",
                        "primary_limit": {"used_percent": 15, "window_minutes": 300},
                    }
                ]
            },
            "thread": {
                "id": "codex-sub-1",
                "model": {"id": "gpt-6-sol", "display_name": "GPT-6-Sol"},
                "workspace": {"cwd": "/tmp"},
                "usage": {
                    "total": {
                        "total_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_write_input_tokens": 0,
                        "other_input_tokens": 0,
                        "output_tokens": 0,
                    }
                },
            },
        }
        cf.render(base_state, environ=env, now=t0)
        warm_state = json.loads(json.dumps(base_state))
        warm_state["thread"]["usage"]["total"] = {
            "total_input_tokens": 5_000,
            "cache_read_input_tokens": 4_000,
            "cache_write_input_tokens": 0,
            "other_input_tokens": 1_000,
            "output_tokens": 100,
        }
        tree = cf.render(warm_state, environ=env, now=t0 + 5)
        rendered_text = json.dumps(tree)
        assert "Cache no documented expiry" in rendered_text
        assert "Hot" not in rendered_text

    # 4. Codex API TOKENPAK_CACHE_TTL=30m and 12h BOTH display '(override)'.
    for ttl_val in ("30m", "12h"):
        cf_api = codex_sl.CodexFooter()
        env_api = {
            fcfg.ITEMS_ENV: "connection,cache-ttl",
            "TOKENPAK_CONNECTION": "api",
            "TOKENPAK_CACHE_TTL": ttl_val,
        }
        st0 = {
            "account": {},
            "thread": {
                "id": f"codex-api-{ttl_val}",
                "model": {"id": "gpt-6-sol", "display_name": "GPT-6-Sol"},
                "workspace": {"cwd": "/tmp"},
                "usage": {
                    "total": {
                        "total_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_write_input_tokens": 0,
                        "other_input_tokens": 0,
                        "output_tokens": 0,
                    }
                },
            },
        }
        cf_api.render(st0, environ=env_api, now=t0)
        st1 = json.loads(json.dumps(st0))
        st1["thread"]["usage"]["total"] = {
            "total_input_tokens": 5_000,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 4_000,
            "other_input_tokens": 1_000,
            "output_tokens": 100,
        }
        rendered_api = json.dumps(cf_api.render(st1, environ=env_api, now=t0 + 5))
        assert "(override)" in rendered_api

    # 5. API connection hides rate-5h/rate-7d plan-% buckets while keeping gateway spend_limit (rate-other).
    api_limits_payload = _claude_payload(sid="c4d-api-limits")
    api_limits_payload["rate_limits"] = {
        "five_hour": {"used_percentage": 92},
        "seven_day": {"used_percentage": 88},
        "spend_limit": {"used_percentage": 113, "period": "monthly"},
    }
    api_line = _footer.format_footer(
        api_limits_payload,
        client="claude",
        environ={
            "TOKENPAK_CONNECTION": "api",
            fcfg.ITEMS_ENV: "connection,rate-5h,rate-7d,rate-other",
        },
        session_dir=tmp_path,
        now_epoch=t0,
    )
    assert "API" in api_line
    assert "monthly spend 113%" in api_line
    assert "5h 92%" not in api_line
    assert "7d 88%" not in api_line
