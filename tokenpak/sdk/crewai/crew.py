import inspect as _inspect
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from typing import Any as _Any

from .context import TokenPakContext
from .handoff import TokenPakHandoff


def _kickoff_args(method: _Callable[..., _Any], values: _Mapping[str, _Any]) -> dict[str, _Any]:
    """Adapt named template variables to native CrewAI or a custom ``**kwargs`` method.

    crewai-tokenpak and tokenpak-agents call this. Inspect before dispatch so
    that a TypeError raised by the crew never repeats a task. ``TokenPakCrew``
    below keeps its own behavior.
    """
    if not isinstance(values, _Mapping):
        raise ValueError("kickoff values must be an object of named variables.")
    values = dict(values)
    if "inputs" in values:
        return values
    try:
        params = _inspect.signature(method).parameters
    except (TypeError, ValueError):
        return values
    field = params.get("inputs")
    if field is None or field.kind == _inspect.Parameter.VAR_KEYWORD:
        return values
    controls = {k: v for k, v in values.items() if k in params}
    variables = {k: v for k, v in values.items() if k not in params}
    if variables or field.default is _inspect.Parameter.empty:
        controls["inputs"] = variables
    return controls


class TokenPakCrew:
    def __init__(self, crew, total_budget=8000):
        self.crew = crew
        self.total_budget = total_budget
        self.context = TokenPakContext(total_budget=total_budget)
        self.handoff = TokenPakHandoff(budget=total_budget // 4)

    def kickoff(self, inputs=None):
        kwargs = {"inputs": inputs} if inputs else {}
        try:
            return self.crew.kickoff(**kwargs)
        except TypeError:
            return self.crew.kickoff()

    @property
    def budget_status(self):
        return {
            "total_budget": self.total_budget,
            "handoff_budget": self.handoff.budget,
        }
