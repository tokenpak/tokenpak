# SPDX-License-Identifier: Apache-2.0
"""Per-agent context with a shared ceiling on the rendered buffers."""

import math
import threading

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import check_rate


class TokenPakContext:
    def __init__(self, total_budget=8000, avg_tokens_per_char=0.25):
        check_count(total_budget, "total_budget")
        check_rate(avg_tokens_per_char)
        self.total_budget = total_budget
        self.avg_tokens_per_char = avg_tokens_per_char
        self._agent_budgets: dict[str, int] = {}
        self._agent_context: dict[str, list[str]] = {}
        self._chars: dict[str, int] = {}
        self._total_used = 0
        self._lock = threading.Lock()

    def register_agent(self, agent_name, budget):
        check_count(budget, "budget")
        with self._lock:
            if budget < self._agent_tokens_used(agent_name):
                raise ValueError("budget is smaller than this agent's stored context")
            self._agent_budgets[agent_name] = budget

    def _agent_tokens_used(self, agent_name):
        return math.ceil(self._chars.get(agent_name, 0) * self.avg_tokens_per_char)

    def _budget(self, agent_name):
        return min(self.total_budget, self._agent_budgets.get(agent_name, 1000))

    def add_context(self, agent_name, content):
        check_text(content, "content")
        with self._lock:
            chars = self._chars.get(agent_name, 0) + len(content)
            if self._agent_context.get(agent_name):
                chars += 2  # separator
            used = math.ceil(chars * self.avg_tokens_per_char)
            total = self._total_used + used - self._agent_tokens_used(agent_name)
            if used > self._budget(agent_name) or total > self.total_budget:
                return False
            self._agent_context.setdefault(agent_name, []).append(content)
            self._chars[agent_name] = chars
            self._total_used = total
            return True

    def get_context(self, agent_name):
        with self._lock:
            return "\n\n".join(self._agent_context.get(agent_name, []))

    def get_usage(self, agent_name):
        with self._lock:
            budget = self._budget(agent_name)
            used = self._agent_tokens_used(agent_name)
            remaining = min(budget - used, self.total_budget - self._total_used)
            return {"budget": budget, "used": used, "remaining": max(0, remaining)}


__all__ = ["TokenPakContext"]
