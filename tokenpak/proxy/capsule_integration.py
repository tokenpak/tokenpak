"""
tokenpak.proxy.capsule_integration
========================================

Wire the CapsuleBuilder into the proxy request pipeline.

This module provides a request hook that invokes the capsule builder on
incoming request bodies. Supported provider conversation turns are
role-bearing and remain byte-preserved; only legacy role-less narrative blocks
are eligible for the builder's shortening transform.

Feature Flag
------------
- Env: ``TOKENPAK_CAPSULE_BUILDER=1`` to enable (default: off)
- Can also be set via ``tokenpak config set capsule_builder.enabled true``

Usage
-----
::

    from tokenpak.proxy.capsule_integration import get_capsule_request_hook
    from tokenpak.proxy.server import start_proxy

    # Get the capsule-enabled request hook
    hook = get_capsule_request_hook()

    # Or wrap an existing hook
    hook = get_capsule_request_hook(base_hook=my_existing_hook)

    start_proxy(request_hook=hook)
"""

from __future__ import annotations

__all__ = (
    "TYPE_CHECKING",
    "capsule_request_hook",
    "clear_cache",
    "get_capsule_request_hook",
)


import contextvars
import logging
from typing import TYPE_CHECKING, Optional, Protocol, Tuple

from tokenpak.core import shared_json

_SKIP_TOOL_SCHEMA_NORMALIZE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tokenpak_skip_tool_schema_normalize", default=False
)
_ACTIVE_ROUTE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tokenpak_capsule_active_route", default="sdk"
)
_BYTE_EXACT_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tokenpak_capsule_byte_exact", default=False
)

if TYPE_CHECKING:
    from .server import PipelineTrace, StageTrace

logger = logging.getLogger(__name__)


class RequestHook(Protocol):
    """Compression hook shape accepted by the proxy request pipeline."""

    def __call__(
        self,
        body: bytes,
        model: str,
        trace: Optional["PipelineTrace"] = None,
    ) -> tuple[bytes, int, int, int]: ...


# Feature flag (env var takes precedence, then config file)
_CAPSULE_BUILDER_ENABLED: Optional[bool] = None


def _is_capsule_enabled() -> bool:
    """Check if capsule builder is enabled via env or config."""
    global _CAPSULE_BUILDER_ENABLED

    # Cached for performance (checked on every request)
    if _CAPSULE_BUILDER_ENABLED is not None:
        return _CAPSULE_BUILDER_ENABLED

    # Env var takes precedence, then the active profile.
    from tokenpak.proxy.config import env_or_profile as _env_or_profile

    env_val = _env_or_profile("TOKENPAK_CAPSULE_BUILDER", "")
    if env_val:
        from tokenpak.core.config_loader import _bool_env

        _CAPSULE_BUILDER_ENABLED = _bool_env(env_val)
        return _CAPSULE_BUILDER_ENABLED

    # Check config file
    try:
        from tokenpak.core.config import load_config

        config = load_config()
        capsule_cfg = config.get("capsule_builder", {})
        _CAPSULE_BUILDER_ENABLED = capsule_cfg.get("enabled", False)
    except Exception:
        _CAPSULE_BUILDER_ENABLED = False

    return _CAPSULE_BUILDER_ENABLED


def _create_stage_trace(name: str, enabled: bool = True) -> "StageTrace":
    """Create a StageTrace object (import deferred to avoid circular imports)."""
    from .server import StageTrace

    return StageTrace(name=name, enabled=enabled)


def capsule_request_hook(
    body: bytes,
    model: str,
    trace: Optional["PipelineTrace"] = None,
    *,
    base_hook: Optional[RequestHook] = None,
) -> Tuple[bytes, int, int, int]:
    """
    Request hook that applies capsule compression.

    Parameters
    ----------
    body : bytes
        Raw request body (JSON).
    model : str
        Model name being requested.
    trace : PipelineTrace, optional
        Pipeline trace for logging/debugging.
    base_hook : callable, optional
        Another request hook to chain after capsule building.

    Returns
    -------
    (body, sent_tokens, raw_tokens, protected_tokens)
        Modified body and token counts.
    """
    import time

    raw_tokens = _estimate_tokens(body)
    sent_tokens = raw_tokens
    protected_tokens = 0

    # Check feature flag
    if not _is_capsule_enabled():
        if trace:
            stage = _create_stage_trace("capsule_builder", enabled=False)
            stage.details["skip_reason"] = "disabled"
            trace.stages.append(stage)

        # ── Tool schema normalization (skipped when server.py gates it independently
        #    or when the caller classified the request as byte-exact) ──
        if not _SKIP_TOOL_SCHEMA_NORMALIZE.get() and not _BYTE_EXACT_REQUEST.get():
            try:
                from . import _sdk_transforms

                body, _schema_changed = _sdk_transforms.normalize(
                    body, _sdk_transforms.configured(_ACTIVE_ROUTE.get())
                )
            except Exception as _exc:
                logger.debug("tool_schema_registry: normalization skipped (%s)", _exc)

        # Chain to base hook if present
        if base_hook:
            return base_hook(body, model, trace)
        return body, sent_tokens, raw_tokens, protected_tokens

    # Run capsule builder
    t0 = time.monotonic()
    try:
        from tokenpak.companion.capsules.builder import CapsuleBuilder

        builder = CapsuleBuilder(enabled=True)
        new_body, stats = builder.process(body)

        duration_ms = (time.monotonic() - t0) * 1000

        # Log at INFO level when capsules are created
        if stats.get("blocks_capsulized", 0) > 0:
            logger.info(
                "Capsule builder: %d blocks compressed, ratio=%.2f, duration=%.1fms",
                stats["blocks_capsulized"],
                stats["ratio"],
                duration_ms,
            )

        # Update trace if provided
        if trace:
            stage = _create_stage_trace("capsule_builder", enabled=True)
            stage.input_tokens = stats.get("chars_in", 0) // 4  # rough estimate
            stage.output_tokens = stats.get("chars_out", 0) // 4
            stage.tokens_delta = stage.input_tokens - stage.output_tokens
            stage.duration_ms = round(duration_ms, 3)
            stage.details = {
                "blocks_capsulized": stats.get("blocks_capsulized", 0),
                "ratio": stats.get("ratio", 1.0),
                "skip_reason": stats.get("skip_reason"),
            }
            trace.stages.append(stage)

        # Update body if modified
        if not stats.get("skipped", True):
            body = new_body
            sent_tokens = _estimate_tokens(body)

    except Exception as exc:
        logger.warning("Capsule builder error (falling back to original): %s", exc)
        if trace:
            stage = _create_stage_trace("capsule_builder", enabled=True)
            stage.details = {"error": str(exc)}
            trace.stages.append(stage)

    # ── Tool schema normalization (Poison 3: freeze schemas for cache stability) ──
    # Normalize tool schemas to bit-for-byte identical bytes on every request
    # unless the caller gates Transform.TOOL_SCHEMA_NORMALIZE independently or
    # classified the request as byte-exact (Claude Code / OAuth / transparent).
    if not _SKIP_TOOL_SCHEMA_NORMALIZE.get() and not _BYTE_EXACT_REQUEST.get():
        try:
            from . import _sdk_transforms

            body, _schema_changed = _sdk_transforms.normalize(
                body, _sdk_transforms.configured(_ACTIVE_ROUTE.get())
            )
            if _schema_changed:
                sent_tokens = _estimate_tokens(body)
        except Exception as _exc:
            logger.debug("tool_schema_registry: normalization skipped (%s)", _exc)

    # Chain to base hook if present
    if base_hook:
        return base_hook(body, model, trace)

    return body, sent_tokens, raw_tokens, protected_tokens


def get_capsule_request_hook(
    base_hook: Optional[RequestHook] = None,
) -> RequestHook:
    """
    Get a request hook with capsule builder integration.

    Parameters
    ----------
    base_hook : callable, optional
        Another request hook to chain after capsule building.

    Returns
    -------
    callable
        Request hook suitable for ProxyServer.request_hook.
    """

    def hook(
        body: bytes, model: str, trace: Optional["PipelineTrace"] = None
    ) -> tuple[bytes, int, int, int]:
        return capsule_request_hook(body, model, trace, base_hook=base_hook)

    return hook


def _estimate_tokens(body: bytes) -> int:
    """Rough token estimate (chars / 4)."""
    try:
        data = shared_json.read(body)
        if not isinstance(data, dict):
            return len(body) // 4
        total_chars = 0
        messages = data.get("messages")
        if not isinstance(messages, list):
            messages = data.get("input")
        if not isinstance(messages, list):
            messages = data.get("contents")
            sys_inst = data.get("systemInstruction")
            if isinstance(sys_inst, str):
                total_chars += len(sys_inst)
            elif isinstance(sys_inst, dict):
                sys_parts = sys_inst.get("parts")
                if isinstance(sys_parts, list):
                    for part in sys_parts:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            total_chars += len(part["text"])
        if not isinstance(messages, list):
            messages = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if content is None and "parts" in msg:
                content = msg.get("parts")
            if isinstance(content, str):
                total_chars += len(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        total_chars += len(part["text"])
        return total_chars // 4
    except Exception:
        return len(body) // 4


def clear_cache() -> None:
    """Clear the cached feature flag state (for testing)."""
    global _CAPSULE_BUILDER_ENABLED
    _CAPSULE_BUILDER_ENABLED = None
