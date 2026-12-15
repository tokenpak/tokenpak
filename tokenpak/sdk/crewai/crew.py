import inspect as _inspect
import math as _math
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from typing import Any as _Any

from tokenpak.core._limits import check_text as _check_text

from .context import TokenPakContext
from .handoff import TokenPakHandoff


def _check_variables(values: dict[str, _Any]) -> None:
    """Accept the value types that CrewAI interpolates, with finite numbers and UTF-8 text.

    That is null, a boolean, an integer, a finite float, text, a list or an
    object with text keys, nested to any depth but not containing itself.
    Everything else is refused.
    """
    # Entries are (field, value, container id to leave the current path, or None).
    stack: list[tuple[str, _Any, int | None]] = []
    for key, value in values.items():
        if not isinstance(key, str):
            raise ValueError("kickoff variable names must be text.")
        _check_text(key, "kickoff variable name")
        stack.append((f"kickoff variable {key!r}", value, None))
    path: set[int] = set()
    while stack:
        field, value, leave = stack.pop()
        if leave is not None:
            path.discard(leave)
            continue
        if value is None or isinstance(value, (bool, int)):
            continue
        if isinstance(value, float):
            if not _math.isfinite(value):
                raise ValueError(f"{field} must be a finite number.")
            continue
        if isinstance(value, str):
            _check_text(value, field)
            continue
        if not isinstance(value, (list, dict)):
            raise ValueError(
                f"{field} must be null, a boolean, a number, text, a list or an object."
            )
        if id(value) in path:
            raise ValueError(f"{field} must not contain itself.")
        path.add(id(value))
        stack.append((field, None, id(value)))
        if isinstance(value, list):
            stack.extend((field, item, None) for item in value)
            continue
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{field} keys must be text.")
            _check_text(key, f"{field} key")
            stack.append((field, item, None))


def _kickoff_args(method: _Callable[..., _Any], values: _Mapping[str, _Any]) -> dict[str, _Any]:
    """Adapt named template variables to native CrewAI or a custom ``**kwargs`` method.

    crewai-tokenpak and tokenpak-agents call this. Inspect before dispatch so
    that a TypeError raised by the crew never repeats a task. ``TokenPakCrew``
    below keeps its own behavior.
    """
    if not isinstance(values, _Mapping):
        raise ValueError("kickoff values must be an object of named variables.")
    values = dict(values)
    _check_variables(values)
    if "inputs" in values and not (values["inputs"] is None or isinstance(values["inputs"], dict)):
        raise ValueError("kickoff inputs must be an object of named variables or null.")
    try:
        params = _inspect.signature(method).parameters
    except (TypeError, ValueError):
        return values
    field = params.get("inputs")
    if field is None or field.kind == _inspect.Parameter.VAR_KEYWORD:
        return values
    if "inputs" in values:
        # Explicit inputs: any other name must be a parameter of the method,
        # or the call would fail with a TypeError that adapters take as a
        # signature mismatch.
        extra = sorted(k for k in values if k not in params)
        if extra:
            raise ValueError(
                "Pass template variables in inputs or as names, not both: "
                + ", ".join(repr(k) for k in extra)
            )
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
