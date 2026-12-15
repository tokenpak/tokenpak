"""TokenPakGroupChat for AutoGen-style group conversations."""

from copy import deepcopy
from typing import Any, Dict, List

from tokenpak.core._limits import check_count

from .message import budget_history


class TokenPakGroupChat:
    """Group chat container with optional budget-based compression."""

    def __init__(self, agents: List[Any], budget: int = 8000, **kwargs):
        check_count(budget, "budget")
        self.agents = agents
        self.budget = budget
        self.kwargs = kwargs
        self.messages: List[Dict[str, Any]] = []

    def add_message(self, message: Dict[str, Any]) -> None:
        """Append a message dict to history."""
        self.messages.append(deepcopy(message))

    def _compress_history(self) -> List[Dict[str, Any]]:
        """Return history compressed to current budget."""
        return budget_history(self.messages, self.budget)
