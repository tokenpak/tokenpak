"""Optional Langfuse export with local analytics even when transport fails."""

from __future__ import annotations

import contextlib
from typing import Any, Generator

from .analytics import TokenPakAnalytics
from .visualization import ascii_block_summary, blocks_to_metadata


def _read(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


class TokenPakTracer:
    """Trace receipts, packs or block lists without serializing prompt content."""

    def __init__(
        self,
        langfuse: Any,
        *,
        trace_blocks: bool = True,
        trace_compression: bool = True,
        trace_ascii_summary: bool = False,
        analytics: TokenPakAnalytics | None = None,
    ) -> None:
        self._langfuse = langfuse
        self.trace_blocks = trace_blocks
        self.trace_compression = trace_compression
        self.trace_ascii_summary = trace_ascii_summary
        self.analytics = analytics or TokenPakAnalytics()
        self.last_error: str | None = None

    def _measure(
        self,
        pack: Any,
        *,
        raw_tokens: int | None = None,
        budget: int | None = None,
    ) -> dict[str, Any]:
        """Record native compiler decisions, exported JSON or external block objects."""
        report = _read(pack, "report", pack)
        summary = _read(report, "summary", report)
        decisions = _read(report, "decisions")
        if decisions is not None:
            blocks = []
            for decision in decisions:
                action = _read(decision, "action")
                if getattr(action, "value", action) != "removed":
                    blocks.append(decision)
        elif isinstance(pack, (list, tuple)):
            blocks = list(pack)
        elif callable(getattr(pack, "get_blocks", None)):
            blocks = list(pack.get_blocks())
        else:
            blocks = list(_read(pack, "blocks", _read(pack, "_blocks", [])))
        budget = _read(summary, "budget", _read(pack, "token_budget", budget))
        delivered = _read(summary, "output_tokens", _read(pack, "total_tokens"))
        if raw_tokens is None:
            raw_tokens = _read(summary, "input_tokens", _read(pack, "raw_tokens"))
        meta = blocks_to_metadata(blocks, budget, delivered_tokens=delivered)
        self.analytics._record(meta, raw_tokens)
        if not self.trace_blocks:
            meta.pop("blocks", None)
        if not self.trace_compression:
            meta.pop("compacted_blocks", None)
            for block in meta.get("blocks", []):
                block.pop("compacted", None)
        elif raw_tokens is not None:
            meta["raw_tokens"] = raw_tokens
            meta["tokens_saved"] = max(0, raw_tokens - meta["total_tokens"])
            meta["compression_ratio"] = (
                round(meta["total_tokens"] / raw_tokens, 3) if raw_tokens else 1.0
            )
        elif _read(pack, "compression_ratio") is not None:
            meta["compression_ratio"] = _read(pack, "compression_ratio")
        return meta

    @contextlib.contextmanager
    def _observe(
        self,
        name: str,
        payload: dict[str, Any],
        tags: list[str],
        *,
        user_id: str | None = None,
        session_id: str | None = None,
    ) -> Generator[Any, None, None]:
        """Support classic trace clients and explicitly closed observation clients."""
        trace = None
        self.last_error = None
        meta = payload["tokenpak"]
        context = {k: v for k, v in (("user_id", user_id), ("session_id", session_id)) if v}
        metadata = {"tokenpak_version": "1.0", "total_tokens": meta["total_tokens"]}
        if "compression_ratio" in meta:
            metadata["compression_ratio"] = meta["compression_ratio"]
        modern = not callable(getattr(self._langfuse, "trace", None))
        try:
            if modern:
                trace = self._langfuse.start_observation(
                    name=name, input=payload, metadata={**metadata, "tags": tags, **context}
                )
            else:
                trace = self._langfuse.trace(
                    name=name, input=payload, metadata=metadata, tags=tags, **context
                )
        except Exception as exc:
            self.last_error = type(exc).__name__
        # Keep the caller outside the export error handler. A failed model
        # request must reach the application, even if ending the span fails.
        try:
            yield trace
        finally:
            if modern and trace is not None:
                try:
                    trace.end()
                except Exception as exc:
                    self.last_error = type(exc).__name__

    @contextlib.contextmanager
    def trace_pack(
        self,
        pack: Any,
        *,
        name: str = "tokenpak_pack",
        user_id: str | None = None,
        session_id: str | None = None,
        raw_tokens: int | None = None,
        tags: list[str] | None = None,
    ) -> Generator[Any, None, None]:
        """Use the compiled result to include the final rendered token measurement."""
        meta = self._measure(pack, raw_tokens=raw_tokens)
        payload = {"type": "tokenpak_pack", "tokenpak": meta}
        if self.trace_ascii_summary and self.trace_blocks:
            payload["ascii_summary"] = ascii_block_summary(meta["blocks"], meta.get("budget"))
        with self._observe(
            name,
            payload,
            tags if tags is not None else ["tokenpak"],
            user_id=user_id,
            session_id=session_id,
        ) as trace:
            yield trace

    def record_output(
        self, trace: Any, output: Any, *, usage: dict[str, Any] | None = None
    ) -> None:
        """Explicitly include model output in this trace when requested by the caller."""
        if trace is None:
            return
        text = output
        if hasattr(output, "text"):
            text = output.text
        elif hasattr(output, "content"):
            text = output.content
        elif hasattr(output, "choices"):
            try:
                text = output.choices[0].message.content
            except (AttributeError, IndexError, TypeError):
                text = str(output)
        try:
            fields = {"output": text}
            if usage:
                if callable(getattr(self._langfuse, "trace", None)):
                    fields["usage"] = usage
                else:
                    fields["metadata"] = {"usage": usage}
            trace.update(**fields)
        except Exception as exc:
            self.last_error = type(exc).__name__

    def flush(self) -> None:
        """Flush the caller's client. Failed exports leave local analytics available."""
        try:
            self._langfuse.flush()
        except Exception as exc:
            self.last_error = type(exc).__name__

    def get_analytics(self) -> dict[str, Any]:
        return self.analytics.get_report()
