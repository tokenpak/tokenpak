"""TokenPak Crew wrapper for CrewAI."""

import asyncio
import warnings
from typing import Any, List

from tokenpak.core._limits import check_count
from tokenpak.sdk.crewai.crew import _kickoff_args


class TokenPakCrew:
    """Crew-like object with TokenPak-friendly API surface."""

    def __init__(
        self, agents: List[Any], tasks: List[Any], budget: int = 8000, *, crew: Any = None, **kwargs
    ):
        check_count(budget, "budget")
        self.crew = crew
        self.agents = agents
        self.tasks = tasks
        self.budget = budget
        self.kwargs = kwargs

    def kickoff(self, **inputs) -> Any:
        """Delegate to an existing crew or return an explicitly labelled offline preview."""
        if self.crew is not None:
            method = self.crew.kickoff
            return method(**_kickoff_args(method, inputs))
        warnings.warn(
            "Offline simulation only. Pass crew= to run a crew.", RuntimeWarning, stacklevel=2
        )
        return {
            "simulated": True,
            "output": "Crew execution result",
            "inputs": inputs,
            "agent_count": len(self.agents),
            "task_count": len(self.tasks),
            "budget": self.budget,
        }

    async def akickoff(self, **inputs) -> Any:
        """Use a native async entry point, falling back to a worker for sync crews."""
        if self.crew is None:
            return self.kickoff(**inputs)
        method = getattr(self.crew, "akickoff", None) or getattr(self.crew, "kickoff_async", None)
        if method is not None:
            return await method(**_kickoff_args(method, inputs))
        return await asyncio.to_thread(self.kickoff, **inputs)
