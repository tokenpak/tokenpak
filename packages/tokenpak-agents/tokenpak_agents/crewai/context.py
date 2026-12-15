"""TokenPakContext for CrewAI workflows."""

from typing import Dict, Optional


class TokenPakContext:
    """Manage token budgets and usage accounting for CrewAI agents."""

    def __init__(self, total_budget: int = 8000, per_agent_budget: Optional[int] = None):
        if per_agent_budget is None:
            per_agent_budget = max(1, total_budget // 4)
        for value in (total_budget, per_agent_budget):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
                raise ValueError("budget must be a non-negative integer")
        self.total_budget = total_budget
        self.per_agent_budget = per_agent_budget
        self._used = 0
        self._agent_tokens: Dict[str, int] = {}

    def allocate_budget(self, agent_id: str) -> int:
        """Return budget assigned to an agent."""
        free = self.total_budget - self._used + self._agent_tokens.get(agent_id, 0)
        return min(max(0, free), self.per_agent_budget)

    def record_usage(self, agent_id: str, tokens_used: int) -> None:
        """Record usage for one agent."""
        if (
            isinstance(tokens_used, bool)
            or not isinstance(tokens_used, int)
            or tokens_used >= 2**53
        ):
            raise ValueError("tokens_used must be an integer below 2**53")
        amount = max(0, tokens_used)
        self._used += amount - self._agent_tokens.get(agent_id, 0)
        self._agent_tokens[agent_id] = amount

    def get_usage(self) -> Dict[str, int]:
        """Get usage snapshot."""
        return self._agent_tokens.copy()

    def remaining_budget(self) -> int:
        """Return remaining global budget after recorded usage."""
        return max(0, self.total_budget - self._used)

    def reset_usage(self) -> None:
        """Clear all usage records."""
        self._agent_tokens.clear()
        self._used = 0
