"""CrewAI hook and wrapper for TokenPak context compression."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from types import MethodType
from typing import Any, Iterator, Mapping, Optional, Protocol, Sequence

from tokenpak.sdk.crewai.crew import _kickoff_args

from .context import AgentContextConfig, TokenPakContext, _fit_text, estimate_tokens

_MISSING = object()


class SupportsRawOutput(Protocol):
    """Minimal protocol for CrewAI-like task outputs."""

    raw: str


@dataclass(frozen=True)
class TokenPakCompressionReport:
    """Compression metadata for one assembled task context."""

    task_name: str
    agent_name: str
    budget: int
    original_tokens: int
    compressed_tokens: int
    was_compressed: bool
    injected_sections: tuple[str, ...]

    @property
    def savings_tokens(self) -> int:
        return max(0, self.original_tokens - self.compressed_tokens)

    @property
    def savings_percent(self) -> float:
        if self.original_tokens == 0:
            return 0.0
        return round((self.savings_tokens / self.original_tokens) * 100, 2)


class CompletionHook:
    """Minimal completion-hook pattern for context assembly interception."""

    def apply_to_crew(self, crew: Any) -> Any:
        raise NotImplementedError


class TokenPakCrewAIHook(CompletionHook):
    """Intercept CrewAI context assembly and apply deterministic compression."""

    def __init__(
        self,
        total_budget: int = 8000,
        per_agent_budget: Optional[int] = None,
        shared_context: Optional[str] = None,
        task_context: Optional[Mapping[str, str]] = None,
        agent_overrides: Optional[Mapping[str, AgentContextConfig]] = None,
        *,
        strict_instructions: bool = False,
    ) -> None:
        self.context_manager = TokenPakContext(
            total_budget=total_budget,
            per_agent_budget=per_agent_budget,
            agent_overrides=agent_overrides,
        )
        self.strict_instructions = strict_instructions
        self.shared_context = shared_context or ""
        self.task_context = dict(task_context or {})
        self.agent_overrides = dict(agent_overrides or {})
        self._reports: list[TokenPakCompressionReport] = []

    @property
    def reports(self) -> list[TokenPakCompressionReport]:
        """Return all reports for the current hook instance."""
        return list(self._reports)

    @property
    def last_report(self) -> Optional[TokenPakCompressionReport]:
        """Return the most recent compression report."""
        if not self._reports:
            return None
        return self._reports[-1]

    def reset_reports(self) -> None:
        """Clear accumulated reports."""
        self._reports.clear()
        self.context_manager.reset_usage()

    def build_context(
        self,
        task: Any,
        task_outputs: Sequence[SupportsRawOutput],
        *,
        base_context: str | None = None,
    ) -> str:
        """Build and compress context for a task."""
        agent_name = self._agent_name(task)
        task_name = self._task_name(task)
        budget = self.context_manager.allocate_budget(agent_name)

        sections: list[tuple[str, str]] = []
        if self.shared_context:
            sections.append(("shared", self.shared_context))

        agent_override = self.agent_overrides.get(agent_name)
        if agent_override and agent_override.prefix:
            sections.append(("agent_prefix", agent_override.prefix))

        if base_context is None:
            base_context = self._resolve_base_context(task, task_outputs)
        if base_context:
            sections.append(("crew_context", base_context))

        injected_task_context = self.task_context.get(task_name)
        if injected_task_context:
            sections.append(("task_context", injected_task_context))

        if agent_override and agent_override.suffix:
            sections.append(("agent_suffix", agent_override.suffix))

        original_chars = sum(len(text) for _, text in sections) + 2 * max(0, len(sections) - 1)
        instructions = [(key, text) for key, text in sections if key != "crew_context"]
        required = "\n\n".join(text for _, text in instructions)
        limit = budget * 4
        if len(required) > limit:
            if self.strict_instructions:
                raise ValueError("Injected instructions exceed the agent budget")
            result = self.context_manager.compress_text(required, budget, preserve_format=True)
            output = result.text
            sections = instructions
        else:
            # Leave both sides of the previous output in place. In particular
            # preserve the task instructions even after a very large log.
            if base_context and original_chars > limit:
                available = max(0, limit - len(required) - (2 if required else 0))
                excerpt = _fit_text(base_context, available)
                sections = [
                    (name, excerpt if name == "crew_context" else content)
                    for name, content in sections
                    if name != "crew_context" or excerpt
                ]
            output = "\n\n".join(text for _, text in sections)
        used = estimate_tokens(output)
        self.context_manager.record_usage(agent_name, used)
        self._reports.append(
            TokenPakCompressionReport(
                task_name=task_name,
                agent_name=agent_name,
                budget=budget,
                original_tokens=(original_chars + 3) // 4,
                compressed_tokens=used,
                was_compressed=len(output) != original_chars,
                injected_sections=tuple(name for name, _ in sections),
            )
        )
        return output

    def compression_report(self) -> dict[str, Any]:
        """Return an aggregate report across all intercepted tasks."""
        original_tokens = sum(report.original_tokens for report in self._reports)
        compressed_tokens = sum(report.compressed_tokens for report in self._reports)
        return {
            "tasks": len(self._reports),
            "original_tokens": original_tokens,
            "compressed_tokens": compressed_tokens,
            "saved_tokens": max(0, original_tokens - compressed_tokens),
            "agents": sorted({report.agent_name for report in self._reports}),
        }

    def apply_to_crew(self, crew: Any) -> Any:
        """Patch one crew instance to use TokenPak during `_get_context`."""
        installed = getattr(crew, "_tokenpak_hook", None)
        if installed is self:
            return crew
        if installed is not None:
            raise ValueError("Restore the existing TokenPak hook first")

        original = getattr(crew, "_get_context", None)
        previous = getattr(crew, "__dict__", {}).get("_get_context", _MISSING)

        def _patched_get_context(
            _: Any, task: Any, task_outputs: Sequence[SupportsRawOutput]
        ) -> str:
            # Delegate selection and formatting to the crew. Empty context is intentional.
            base = None if original is None else (original(task, task_outputs) or "")
            return self.build_context(task, task_outputs, base_context=base)

        crew._tokenpak_hook = self
        try:
            crew._tokenpak_original_get_context = previous
            crew._tokenpak_wrapper = MethodType(_patched_get_context, crew)
            crew._get_context = crew._tokenpak_wrapper
        except Exception:
            if hasattr(crew, "_tokenpak_wrapper"):
                del crew._tokenpak_wrapper
            if hasattr(crew, "_tokenpak_original_get_context"):
                del crew._tokenpak_original_get_context
            del crew._tokenpak_hook
            raise
        return crew

    def restore_crew(self, crew: Any) -> Any:
        """Restore an instance override or reveal the original class method."""
        if getattr(crew, "_tokenpak_hook", None) is self:
            previous = crew._tokenpak_original_get_context
            if getattr(crew, "_get_context", None) is crew._tokenpak_wrapper:
                if previous is _MISSING:
                    del crew._get_context
                else:
                    crew._get_context = previous
            del crew._tokenpak_wrapper
            del crew._tokenpak_original_get_context
            del crew._tokenpak_hook
        return crew

    def _resolve_base_context(
        self,
        task: Any,
        task_outputs: Sequence[SupportsRawOutput],
    ) -> str:
        context_tasks = getattr(task, "context", None)
        if context_tasks is False:
            return ""

        if isinstance(context_tasks, (tuple, list)):
            resolved: list[str] = []
            for context_task in context_tasks:
                output = getattr(context_task, "output", None)
                raw = getattr(output, "raw", "")
                if raw:
                    resolved.append(str(raw))
            return "\n\n".join(chunk for chunk in resolved if chunk)

        return "\n\n".join(
            str(getattr(task_output, "raw", ""))
            for task_output in task_outputs
            if getattr(task_output, "raw", "")
        )

    @staticmethod
    def _agent_name(task: Any) -> str:
        agent = getattr(task, "agent", None)
        for attr in ("role", "name", "id"):
            value = getattr(agent, attr, None)
            if value:
                return str(value)
        return "agent"

    @staticmethod
    def _task_name(task: Any) -> str:
        for attr in ("name", "description", "id"):
            value = getattr(task, attr, None)
            if value:
                return str(value)
        return "task"


class TokenPakCrew:
    """Thin wrapper that applies a TokenPak hook before delegating to a crew."""

    def __init__(self, crew: Any, hook: Optional[TokenPakCrewAIHook] = None) -> None:
        self.crew = crew
        self.hook = hook or TokenPakCrewAIHook()

    @contextmanager
    def _attached(self) -> Iterator[None]:
        """Scope automatic patches to a run. Streamed crews finish in the background."""
        own = getattr(self.crew, "_tokenpak_hook", None) is None
        stream = bool(getattr(self.crew, "stream", False))
        self.hook.apply_to_crew(self.crew)
        self.hook.context_manager.reset_usage()
        started = False
        try:
            yield
            started = True
        finally:
            if own and not (started and stream):
                self.hook.restore_crew(self.crew)

    def kickoff(self, **inputs: Any) -> Any:
        """Accept native inputs= or named template variables."""
        with self._attached():
            method = self.crew.kickoff
            return method(**_kickoff_args(method, inputs))

    async def akickoff(self, **inputs: Any) -> Any:
        """Use the crew's async method when available."""
        method = getattr(self.crew, "akickoff", None) or getattr(self.crew, "kickoff_async", None)
        if method is None:
            return await asyncio.to_thread(self.kickoff, **inputs)
        with self._attached():
            return await method(**_kickoff_args(method, inputs))

    @classmethod
    def create(
        cls,
        *,
        agents: Sequence[Any],
        tasks: Sequence[Any],
        hook: Optional[TokenPakCrewAIHook] = None,
        **crew_kwargs: Any,
    ) -> "TokenPakCrew":
        """Lazily create a real CrewAI `Crew` and wrap it."""
        Crew = _import_crewai_crew()
        crew = Crew(agents=list(agents), tasks=list(tasks), **crew_kwargs)
        return cls(crew=crew, hook=hook)


def _import_crewai_crew() -> Any:
    """Import CrewAI lazily to keep module import safe in constrained envs."""
    from crewai import Crew

    return Crew
