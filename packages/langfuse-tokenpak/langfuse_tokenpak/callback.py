"""TokenPak compile, LangChain and LlamaIndex callback bridges."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from .analytics import TokenPakAnalytics
from .tracer import TokenPakTracer, _read

try:
    from langchain_core.callbacks import BaseCallbackHandler
except ImportError:

    class BaseCallbackHandler:  # type: ignore[no-redef]
        """Optional protocol fallback when LangChain is absent."""


class TokenPakCallbackHandler:
    def __init__(
        self,
        langfuse: Any,
        *,
        trace_name: str = "tokenpak_compile",
        analytics: TokenPakAnalytics | None = None,
    ) -> None:
        self.trace_name = trace_name
        self.tracer = TokenPakTracer(langfuse, analytics=analytics)
        self.analytics = self.tracer.analytics

    def on_tokenpak_compile(self, pack: Any, compiled: Any) -> None:
        """Prefer the compiler receipt over independently summed block estimates."""
        meta = self.tracer._measure(compiled, budget=_read(pack, "budget"))
        payload = {"type": "tokenpak_compile", "tokenpak": meta}
        with self.tracer._observe(self.trace_name, payload, ["tokenpak", "compile"]):
            pass


class TokenPakLangChainCallback(BaseCallbackHandler):
    """Associate one pack with the next chain started in the same task."""

    run_inline = True

    def __init__(
        self,
        langfuse_handler: Any = None,
        *,
        trace_blocks: bool = True,
        trace_compression: bool = True,
        analytics: TokenPakAnalytics | None = None,
    ) -> None:
        self.langfuse_handler = langfuse_handler
        self.trace_blocks = trace_blocks
        self.trace_compression = trace_compression
        self.tracer = TokenPakTracer(
            None,
            trace_blocks=trace_blocks,
            trace_compression=trace_compression,
            analytics=analytics,
        )
        self.analytics = self.tracer.analytics
        self._pending: ContextVar[dict[str, Any] | None] = ContextVar("tokenpak_meta", default=None)

    @property
    def _current_pack_meta(self) -> dict[str, Any] | None:
        return self._pending.get()

    def on_tokenpak_pack(self, pack: Any, **kwargs: Any) -> None:
        self._pending.set(None)
        self._pending.set(self.tracer._measure(pack))

    def on_chain_start(self, serialized: Any, inputs: Any, **kwargs: Any) -> None:
        meta = self._pending.get()
        self._pending.set(None)
        if self.langfuse_handler and hasattr(self.langfuse_handler, "on_chain_start"):
            if meta is not None:
                data = dict(inputs) if isinstance(inputs, dict) else {"input": inputs}
                inputs = {**data, "_tokenpak": meta}
            self.langfuse_handler.on_chain_start(serialized, inputs, **kwargs)

    def on_chain_end(self, outputs: Any, **kwargs: Any) -> None:
        self._pending.set(None)
        if self.langfuse_handler and hasattr(self.langfuse_handler, "on_chain_end"):
            self.langfuse_handler.on_chain_end(outputs, **kwargs)

    def on_chain_error(self, error: BaseException, **kwargs: Any) -> None:
        self._pending.set(None)
        if self.langfuse_handler and hasattr(self.langfuse_handler, "on_chain_error"):
            self.langfuse_handler.on_chain_error(error, **kwargs)

    def on_llm_start(self, serialized: Any, prompts: list[str], **kwargs: Any) -> None:
        if self.langfuse_handler and hasattr(self.langfuse_handler, "on_llm_start"):
            self.langfuse_handler.on_llm_start(serialized, prompts, **kwargs)

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        if self.langfuse_handler and hasattr(self.langfuse_handler, "on_llm_end"):
            self.langfuse_handler.on_llm_end(response, **kwargs)


class TokenPakLlamaIndexCallback:
    """Track metadata between paired framework events, scoped to a trace."""

    def __init__(
        self,
        langfuse: Any,
        *,
        event_starts_to_ignore: list[str] | None = None,
        event_ends_to_ignore: list[str] | None = None,
        analytics: TokenPakAnalytics | None = None,
    ) -> None:
        self.tracer = TokenPakTracer(langfuse, analytics=analytics)
        self.analytics = self.tracer.analytics
        self.event_starts_to_ignore = event_starts_to_ignore or []
        self.event_ends_to_ignore = event_ends_to_ignore or []
        self._events: ContextVar[dict[str, Any] | None] = ContextVar(
            "tokenpak_events", default=None
        )

    @property
    def _active_packs(self) -> dict[str, Any]:
        return self._events.get() or {}

    def on_event_start(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        event_id: str = "",
        **kwargs: Any,
    ) -> str:
        if event_type not in self.event_starts_to_ignore and payload and "tokenpak_pack" in payload:
            meta = self.tracer._measure(payload["tokenpak_pack"])
            self._events.set({**self._active_packs, event_id: meta})
        return event_id

    def on_event_end(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        event_id: str = "",
        **kwargs: Any,
    ) -> None:
        if event_id not in self._active_packs:
            return
        current = self._active_packs.copy()
        meta = current.pop(event_id)
        self._events.set(current)
        if event_type in self.event_ends_to_ignore:
            return
        data = {"type": "tokenpak_pack", "tokenpak": meta}
        with self.tracer._observe(f"llamaindex_{event_type}", data, ["tokenpak", "llamaindex"]):
            pass

    def start_trace(self, trace_id: str | None = None) -> None:
        self._events.set({})

    def end_trace(
        self, trace_id: str | None = None, trace_map: dict[str, Any] | None = None
    ) -> None:
        self._events.set(None)
