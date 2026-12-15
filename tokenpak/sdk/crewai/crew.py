# SPDX-License-Identifier: Apache-2.0
from inspect import Parameter, signature

from .context import TokenPakContext
from .handoff import TokenPakHandoff


def _kickoff_args(method, values):
    """Adapt named template variables to native CrewAI or a custom **kwargs method.

    Inspect before dispatch so a TypeError raised by the crew never repeats a task.
    """
    if "inputs" in values:
        return values
    try:
        params = signature(method).parameters
    except (TypeError, ValueError):
        return values
    field = params.get("inputs")
    if field is None or field.kind == Parameter.VAR_KEYWORD:
        return values
    controls = {k: v for k, v in values.items() if k in params}
    variables = {k: v for k, v in values.items() if k not in params}
    if variables or field.default is Parameter.empty:
        controls["inputs"] = variables
    return controls


class TokenPakCrew:
    def __init__(self, crew, total_budget=8000):
        self.crew = crew
        self.total_budget = total_budget
        self.context = TokenPakContext(total_budget=total_budget)
        self.handoff = TokenPakHandoff(budget=total_budget // 4)

    def kickoff(self, inputs=None, **variables):
        """Run once with explicit inputs or named template variables."""
        method = self.crew.kickoff
        if inputs is not None:
            variables["inputs"] = inputs
        return method(**_kickoff_args(method, variables))

    @property
    def budget_status(self):
        return {
            "total_budget": self.total_budget,
            "handoff_budget": self.handoff.budget,
        }
