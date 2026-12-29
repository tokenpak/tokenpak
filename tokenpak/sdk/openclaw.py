"""tokenpak.sdk.openclaw — OpenClaw gateway adapter.

OpenClaw sends its requests to the TokenPak proxy, which forwards them to the
provider (compression, caching and deduplication as for other clients).
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import time
from pathlib import Path
from typing import TypedDict, cast

from tokenpak.sdk.base import TokenPakAdapter, TokenPakAdapterError


class _ModelConfig(TypedDict, total=False):
    id: str
    name: str
    cost: dict[str, float | int]


class _ProviderConfig(TypedDict, total=False):
    baseUrl: str
    api: str
    models: list[_ModelConfig]
    headers: dict[str, str]


class _SetupResult(TypedDict, total=False):
    path: str
    backup_path: str
    providers_added: list[str]
    providers_updated: list[str]
    providers_removed: list[str]
    models_source: str
    error: str


class OpenClawAdapter(TokenPakAdapter):
    """Adapter for OpenClaw gateway environments."""

    provider_name = "openclaw"

    def __init__(self, base_url: str = "", api_key: str = "openclaw") -> None:
        url = base_url or os.environ.get("OPENCLAW_GATEWAY_URL", "http://localhost:18789")
        super().__init__(base_url=url, api_key=api_key)

    def prepare_request(self, request: dict[str, object]) -> dict[str, object]:
        return request

    def parse_response(self, response: dict[str, object]) -> dict[str, object]:
        return response

    def extract_tokens(self, response: dict[str, object]) -> dict[str, object]:
        usage = cast(dict[str, int], response.get("usage", {}))
        return {
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cache_read": usage.get("cache_read_input_tokens", 0),
            "cache_write": usage.get("cache_creation_input_tokens", 0),
            "total": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        }

    def send(self, prepared_request: dict[str, object]) -> dict[str, object]:
        """Send the request over HTTP."""
        import httpx

        headers = {"content-type": "application/json"}
        resp = httpx.post(
            f"{self.base_url}/v1/messages",
            json=prepared_request,
            headers=headers,
            timeout=120.0,
            follow_redirects=False,  # Another address must not get the request.
        )
        if 300 <= resp.status_code < 400:
            raise TokenPakAdapterError(
                f"OpenClawAdapter.send: gateway returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )
        return cast(dict[str, object], resp.json())


# ═══════════════════════════════════════════════════════════════════════
# Setup — configure openclaw.json to route through tokenpak
# ═══════════════════════════════════════════════════════════════════════


def discover_openclaw_configs() -> list[Path]:
    """Find every openclaw.json on this host.

    Precedence (highest first — each layer short-circuits if it produces
    at least one valid path):

      1. ``OPENCLAW_CONFIG_PATH`` env var (what systemd units set per
         instance — e.g. ``~/.openclaw-governor/openclaw.json``
         for the governor). Honored as a single-target override.
      2. Glob ``$HOME/.openclaw*/openclaw.json`` — picks up ``main``,
         ``governor``, and any future siblings without code changes.
      3. Legacy singleton ``$HOME/.openclaw/openclaw.json`` — safety net
         in case neither env var nor glob matched.

    Returns an empty list when nothing exists (caller handles).
    """
    env_path = os.environ.get("OPENCLAW_CONFIG_PATH")
    if env_path:
        p = Path(env_path).expanduser()
        if p.is_file():
            return [p]
        # Env var set but file missing — surface nothing, let caller report.
        return []

    home = Path.home()
    hits: list[Path] = []
    seen: set[Path] = set()
    for p in sorted(home.glob(".openclaw*/openclaw.json")):
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        hits.append(p)

    if hits:
        return hits

    legacy = home / ".openclaw" / "openclaw.json"
    return [legacy] if legacy.is_file() else []


def _fetch_models_from_proxy(
    proxy_url: str,
    provider: str,
) -> list[_ModelConfig] | None:
    """Query /tpk/v1/models?provider=<provider> for the living model list.

    Returns a list of openclaw-shaped dicts ({id, name, cost}) or None
    when the proxy isn't reachable (caller falls back to the static
    template list).
    """
    try:
        import urllib.request

        url = proxy_url.rstrip("/") + f"/tpk/v1/models?provider={provider}"
        with urllib.request.urlopen(url, timeout=3.0) as resp:
            if resp.status != 200:
                return None
            import json as _json

            data = cast(dict[str, object], _json.loads(resp.read().decode("utf-8")))
    except Exception:
        return None

    out: list[_ModelConfig] = []
    models = cast(list[dict[str, object]], data.get("models", []))
    for m in models:
        mid = cast(str, m.get("id") or "")
        if not mid:
            continue
        # Display name: humanize "claude-opus-4-7" -> "Opus 4.7" for anthropic
        display = _humanize_model_name(mid, provider)
        out.append(
            {
                "id": mid,
                "name": display,
                "cost": {
                    "input": float(cast(float | int | str, m.get("input_per_mtok", 0) or 0)),
                    "output": float(cast(float | int | str, m.get("output_per_mtok", 0) or 0)),
                    "cacheRead": float(
                        cast(float | int | str, m.get("cache_read_per_mtok", 0) or 0)
                    ),
                    "cacheWrite": float(
                        cast(float | int | str, m.get("cache_write_per_mtok", 0) or 0)
                    ),
                },
            }
        )
    # Reverse-alpha so the newest naming (opus-4-7) floats above older (opus-4-6)
    out.sort(key=lambda m: m["id"], reverse=True)
    return out


def _humanize_model_name(model_id: str, provider: str) -> str:
    """Convert 'claude-opus-4-7' → 'Opus 4.7', 'gemini-2.5-pro' → 'Gemini 2.5 Pro'."""
    if provider == "anthropic":
        # claude-opus-4-7 -> ["claude", "opus", "4", "7"] -> "Opus 4.7"
        parts = model_id.replace("claude-", "").split("-")
        if len(parts) >= 3 and parts[0] in ("opus", "sonnet", "haiku"):
            tier = parts[0].title()
            ver_parts = parts[1:]
            # Handle dated versions like "4-5-20251022"
            if len(ver_parts) > 2 and ver_parts[-1].isdigit() and len(ver_parts[-1]) == 8:
                ver_parts = ver_parts[:-1]
            return f"{tier} {'.'.join(ver_parts)}"
    if provider == "google":
        # gemini-2.5-pro -> "Gemini 2.5 Pro"
        return " ".join(p.title() if not p[0:1].isdigit() else p for p in model_id.split("-"))
    return model_id


# Provider templates — static fallback when the proxy REST API is
# unreachable. Dynamic path (_fetch_models_from_proxy) is preferred so
# models Anthropic ships after this code was written (opus-4-7,
# sonnet-4-7, etc.) auto-appear without a tokenpak release.
_PROVIDER_TEMPLATES: dict[str, _ProviderConfig] = {
    "tokenpak-anthropic": {
        "baseUrl": "http://localhost:8766",
        "api": "anthropic-messages",
        "models": [
            {
                "id": "claude-opus-4-6",
                "name": "Opus 4.6",
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            },
            {
                "id": "claude-sonnet-4-6",
                "name": "Sonnet 4.6",
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            },
            {
                "id": "claude-haiku-4-5",
                "name": "Haiku 4.5",
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            },
        ],
    },
    # Note: tokenpak-openai-codex is NOT templated here — it uses
    # openai-codex-responses format with custom model IDs (gpt-5.x-codex)
    # that the user configures. We only update its baseUrl, never inject
    # models because chat-completions models break codex-responses format.
    "tokenpak-gemini": {
        "baseUrl": "http://localhost:8766",
        "api": "google-generative-ai",
        "models": [
            {
                "id": "gemini-2.5-flash",
                "name": "Gemini 2.5 Flash",
                "cost": {"input": 0, "output": 0},
            },
            {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro", "cost": {"input": 0, "output": 0}},
        ],
    },
}


def detect_openclaw() -> bool:
    """True when at least one openclaw.json is present on this host."""
    return bool(discover_openclaw_configs())


def _remove_claude_code_provider(config: dict[str, object]) -> bool:
    """Remove the provider for the old claude-code backend, which answers 410 now.

    Only the entry that TokenPak wrote goes, with its sign-in and its models in
    the list of allowed models. An agent that uses one of these models keeps its
    setting, because only the user can choose another one.
    """
    name = "tokenpak-claude-code"

    def part(*path: str) -> dict[str, object]:
        value: object = config
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, dict) else {}

    if part("models", "providers", name, "headers").get("X-TokenPak-Backend") != "claude-code":
        return False
    del part("models", "providers")[name]
    part("auth", "profiles").pop(f"{name}:manual", None)
    part("auth", "order").pop(name, None)
    allowed = part("agents", "defaults", "models")
    for model in [model for model in allowed if model.startswith(f"{name}/")]:
        del allowed[model]
    return True


def _backup_openclaw_config(config_path: Path) -> Path:
    """Write an exclusive timestamped backup beside *config_path* before editing."""
    timestamp = time.time_ns()
    while True:
        backup = config_path.with_name(f"{config_path.name}.bak.{timestamp}")
        try:
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            timestamp += 1
        else:
            break
    try:
        with os.fdopen(fd, "wb") as dst, config_path.open("rb") as src:
            shutil.copyfileobj(src, dst)
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup


def _setup_single_openclaw(
    config_path: Path,
    proxy_url: str,
) -> _SetupResult:
    """Configure a single openclaw.json. Returns a result dict.

    Factored out of setup_openclaw() so the multi-config orchestrator
    can iterate every discovered install. Preserves user-created custom
    providers, skips no-op writes, and writes an exclusive timestamped
    backup before replacing an existing file.
    """
    result: _SetupResult = {
        "path": str(config_path),
        "providers_added": [],
        "providers_updated": [],
        "providers_removed": [],
    }

    if not config_path.exists():
        result["error"] = f"OpenClaw config not found at {config_path}"
        return result

    config = cast(dict[str, object], json.loads(config_path.read_text(encoding="utf-8")))
    original = copy.deepcopy(config)

    # Ensure models.providers exists
    if "models" not in config:
        config["models"] = {"mode": "merge", "providers": {}}
    models_config = cast(dict[str, object], config["models"])
    if "providers" not in models_config:
        models_config["providers"] = {}

    providers = cast(dict[str, _ProviderConfig], models_config["providers"])

    # Per-provider which "family" to query from /tpk/v1/models
    _PROVIDER_FAMILY: dict[str, str] = {
        "tokenpak-anthropic": "anthropic",
        "tokenpak-gemini": "google",
    }

    # Add/update tokenpak providers. Prefer the proxy's live model list
    # over the static template so newly-released models (opus-4-7, etc.)
    # flow into the OpenClaw selector automatically.
    live_models = None
    for name, template in _PROVIDER_TEMPLATES.items():
        live_models = None
        family = _PROVIDER_FAMILY.get(name)
        if family:
            live_models = _fetch_models_from_proxy(proxy_url, family)

        models_to_use = live_models if live_models else template["models"]

        if name in providers:
            # Existing provider — refresh baseUrl + sync models
            providers[name]["baseUrl"] = proxy_url
            existing_ids = {m.get("id") for m in providers[name].get("models", [])}
            new_ids = {m["id"] for m in models_to_use}
            if existing_ids != new_ids:
                providers[name]["models"] = models_to_use
            result["providers_updated"].append(name)
        else:
            # New provider — add with live (or template fallback) models
            provider_data = cast(_ProviderConfig, dict(template))
            provider_data["baseUrl"] = proxy_url
            provider_data["models"] = models_to_use
            providers[name] = provider_data
            result["providers_added"].append(name)

    result["models_source"] = (
        "live-proxy-registry" if live_models is not None else "static-template"
    )

    if _remove_claude_code_provider(config):
        result["providers_removed"].append("tokenpak-claude-code")

    # Ensure auth profiles exist for tokenpak providers
    if "auth" not in config:
        config["auth"] = {"profiles": {}, "order": {}}
    auth = cast(dict[str, object], config["auth"])
    if "profiles" not in auth:
        auth["profiles"] = {}
    if "order" not in auth:
        auth["order"] = {}

    profiles = cast(dict[str, object], auth["profiles"])
    order = cast(dict[str, object], auth["order"])
    for name in _PROVIDER_TEMPLATES:
        profile_key = f"{name}:manual"
        if profile_key not in profiles:
            profiles[profile_key] = {
                "provider": name,
                "mode": "oauth",
            }
        if name not in order:
            order[name] = [profile_key]

    if config == original:
        return result

    backup = _backup_openclaw_config(config_path)
    result["backup_path"] = str(backup)
    # Atomic write
    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
    os.replace(tmp, config_path)

    return result


def setup_openclaw(
    proxy_url: str = "http://localhost:8766",
    config_path: Path | None = None,
) -> dict[str, object]:
    """Configure OpenClaw to route through tokenpak.

    Adds/updates tokenpak-* provider entries in every openclaw.json on
    the host. Preserves all existing non-tokenpak and user-created custom
    configuration and is idempotent — safe to run repeatedly.

    Args:
        proxy_url: TokenPak proxy URL (default: http://localhost:8766).
        config_path: Optional explicit openclaw.json to target. When
            None (the default), iterates every install returned by
            ``discover_openclaw_configs()`` so sibling instances like
            a governor at ``~/.openclaw-governor/`` stay in sync.

    Returns:
        {
          "configs": [
            {"path": str, "providers_added": [...], "providers_updated": [...],
             "providers_removed": [...], "models_source": str},
            ...
          ],
          "total_added": int,
          "total_updated": int,
        }
        Per-config entries may carry an "error" key if that instance
        couldn't be updated.
    """
    if config_path is not None:
        targets = [Path(config_path).expanduser()]
    else:
        targets = discover_openclaw_configs()

    if not targets:
        return {"error": "No OpenClaw install detected on this host"}

    per_config: list[_SetupResult] = [_setup_single_openclaw(t, proxy_url) for t in targets]

    total_added = sum(len(c.get("providers_added", [])) for c in per_config)
    total_updated = sum(len(c.get("providers_updated", [])) for c in per_config)

    return {
        "configs": per_config,
        "total_added": total_added,
        "total_updated": total_updated,
    }


__all__ = [
    "OpenClawAdapter",
    "detect_openclaw",
    "discover_openclaw_configs",
    "setup_openclaw",
]
