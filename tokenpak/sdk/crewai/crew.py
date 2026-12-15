import inspect as _inspect
from collections.abc import Callable as _Callable
from collections.abc import Mapping as _Mapping
from typing import Any as _Any

from tokenpak.core._limits import check_text as _check_text

from .context import TokenPakContext
from .handoff import TokenPakHandoff


def _check_names(values: _Mapping[_Any, _Any], field: str) -> None:
    """Check what this helper reads: names and top-level text.

    Names become keyword arguments or template keys, so they must be text.
    Top-level text reaches the prompt as written, so it must be valid UTF-8.
    Every other value, such as a CrewAI checkpoint setting or a file object,
    goes to the method unchanged; CrewAI checks what it interpolates and
    escapes text nested in lists and objects when it writes them as JSON.
    """
    for key, value in values.items():
        if not isinstance(key, str):
            raise ValueError(f"{field} names must be text.")
        _check_text(key, f"{field} name")
        if isinstance(value, str):
            _check_text(value, f"{field} {key!r}")


def _kickoff_args(method: _Callable[..., _Any], values: _Mapping[str, _Any]) -> dict[str, _Any]:
    """Adapt named template variables to native CrewAI or a custom ``**kwargs`` method.

    crewai-tokenpak and tokenpak-agents call this. Inspect before dispatch so
    that a TypeError raised by the crew never repeats a task. ``TokenPakCrew``
    below keeps its own behavior.
    """
    if not isinstance(values, _Mapping):
        raise ValueError("kickoff values must be an object of named variables.")
    values = dict(values)
    _check_names(values, "kickoff variable")
    try:
        params = _inspect.signature(method).parameters
    except (TypeError, ValueError):
        return values
    field = params.get("inputs")
    if field is None or field.kind == _inspect.Parameter.VAR_KEYWORD:
        # Every name, ``inputs`` included, is a keyword of the method.
        return values
    if "inputs" in values:
        inputs = values["inputs"]
        if inputs is not None:
            if not isinstance(inputs, _Mapping):
                raise ValueError("kickoff inputs must be an object of named variables or null.")
            _check_names(inputs, "kickoff input")
        # Explicit inputs: any other name must be a parameter of the method
        # unless it takes ``**`` options, or the call would fail with a
        # TypeError that adapters take as a signature mismatch.
        takes_options = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in params.values())
        extra = [] if takes_options else sorted(k for k in values if k not in params)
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
