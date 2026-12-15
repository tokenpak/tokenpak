# SPDX-License-Identifier: Apache-2.0
"""Budgeter — token allocation and trim policy.

Enforces a total token budget while preserving state and the newest turn.
The percentages in budget_config.yaml describe targets. Only the total cap
and trim thresholds determine which text is removed.

Trim order (lower priority trimmed first):
  1. older_history       — keep last N turns, drop earlier
  2. low_score_evidence  — drop bottom 20% by score
  3. verbose_evidence    — shorten spans to max_tokens
  4. nonessential_skills — replace tool schemas with refs
  5. prose_background    — remove older turns before the current one

Usage:
    budgeter = Budgeter()  # loads budget_config.yaml if available
    trimmed = budgeter.allocate(components)

    # components: {
    #   'state':    {'text': '...', 'priority': 'critical'},
    #   'recent':   {'text': '...', 'priority': 'high'},
    #   'evidence': {'items': [...], 'priority': 'medium'},
    #   'tools':    {'text': '...', 'priority': 'variable'},
    # }
"""

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_fraction, check_text
from tokenpak.core.tokens import count_tokens as _count_tokens
from tokenpak.core.tokens import truncate_to_tokens


def _truncate_tokens(text: str, max_tokens: int) -> str:
    return truncate_to_tokens(text, max_tokens)[0]


# Default config (used when budget_config.yaml is unavailable)
_DEFAULT_CONFIG: Dict[str, Any] = {
    "total_tokens": 12000,
    "buckets": {
        "state": {"min_pct": 8, "max_pct": 15, "priority": "critical"},
        "recent": {"min_pct": 10, "max_pct": 20, "priority": "high"},
        "evidence": {"min_pct": 50, "max_pct": 70, "priority": "medium"},
        "tools": {"min_pct": 0, "max_pct": 25, "priority": "variable"},
    },
    "trim_order": [
        "older_history",
        "low_score_evidence",
        "verbose_evidence",
        "nonessential_skills",
        "prose_background",
    ],
    "thresholds": {
        "evidence_keep_pct": 0.80,
        "evidence_max_span_tokens": 30,
        "recent_keep_turns": 5,
    },
}


def _load_config(config_path: str) -> Dict[str, Any]:
    """Load budget config. Supports YAML (if pyyaml installed) or JSON."""
    path = Path(config_path)
    if not path.exists():
        return _DEFAULT_CONFIG

    text = path.read_text(encoding="utf-8")

    # Try JSON first (faster, no dep)
    try:
        from typing import cast as _cast_t

        return _cast_t(Dict[str, Any], json.loads(text))
    except json.JSONDecodeError:
        pass

    # Try YAML if pyyaml is available
    try:
        from typing import cast as _cast_t

        import yaml

        return _cast_t(Dict[str, Any], yaml.safe_load(text))
    except ImportError:
        pass

    # Parse simple YAML manually for key: value and list items
    return _parse_simple_yaml(text)


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    """
    Minimal YAML parser for our specific config shape.
    Handles:
      - top-level key: value (int, float, str)
      - nested key:\n  sub_key: value
      - list items: - item
    Falls back to default config on parse error.
    """
    try:
        result = {}
        current_section = None
        current_sub = None
        lines = text.splitlines()

        for raw_line in lines:
            line = raw_line.rstrip()
            if not line or line.lstrip().startswith("#"):
                continue

            indent = len(line) - len(line.lstrip())
            stripped = line.strip()

            if stripped.startswith("- "):
                # List item (strip inline comment)
                value = stripped[2:].strip()
                if "  #" in value:
                    value = value[: value.index("  #")].strip()
                if current_section and current_sub and indent >= 4:
                    section = result.setdefault(current_section, {})
                    sub = section.setdefault(current_sub, [])
                    if isinstance(sub, list):
                        sub.append(value)
                elif current_section and indent == 2:
                    target = result.setdefault(current_section, [])
                    if isinstance(target, list):
                        target.append(value)
                continue

            if ":" not in stripped:
                continue

            key, _, val = stripped.partition(":")
            key = key.strip()
            val = val.strip()
            # Strip inline comments (  # comment)
            if "  #" in val:
                val = val[: val.index("  #")].strip()

            if indent == 0:
                if not val:
                    current_section = key
                    current_sub = None
                else:
                    result[key] = _cast(val)
                    current_section = None
            elif indent == 2:
                if not val:
                    current_sub = key
                    if current_section:
                        result.setdefault(current_section, {})
                else:
                    if current_section:
                        result.setdefault(current_section, {})[key] = _cast(val)
            elif indent >= 4:
                if current_section and current_sub:
                    sec = result.setdefault(current_section, {})
                    sub = sec.setdefault(current_sub, {})
                    if isinstance(sub, dict):
                        sub[key] = _cast(val)

        return result if result else _DEFAULT_CONFIG
    except Exception:
        return _DEFAULT_CONFIG


def _cast(val: str) -> Any:
    """Cast string to int, float, or string."""
    if val.lower() in ("true", "yes"):
        return True
    if val.lower() in ("false", "no"):
        return False
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        pass
    return val


def _score(item: Any) -> float:
    value = item.score if hasattr(item, "score") else item.get("score", 0)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not -(2**53) < value < 2**53
    ):
        raise ValueError("items.score must be a finite number within the safe range.")
    return float(value)


class Budgeter:
    """
    Token budget allocator and trim controller.

    Hard limit: components will be trimmed until total_tokens is met.
    Never trims: STATE_JSON, output contract, CANON refs, current turn.
    """

    def __init__(self, config_path: Optional[str] = None) -> None:
        if config_path is None:
            default = Path(__file__).parent.parent / "budget_config.yaml"
            config_path = str(default)

        config = _load_config(config_path)
        if not isinstance(config, dict):
            raise ValueError("budget config must be an object.")
        self.config = copy.deepcopy(config)
        self.total_tokens: int = self.config.get("total_tokens", 12000)
        check_count(self.total_tokens, "total_tokens")
        order = self.config.get("trim_order", _DEFAULT_CONFIG["trim_order"])
        if not isinstance(order, list) or any(
            k not in _DEFAULT_CONFIG["trim_order"] for k in order
        ):
            raise ValueError("trim_order must be a list of known trim actions.")
        self.trim_order: List[str] = list(order)
        thresholds = self.config.get("thresholds", {})
        if not isinstance(thresholds, dict):
            raise ValueError("thresholds must be an object.")
        self.thresholds: Dict[str, Any] = {**_DEFAULT_CONFIG["thresholds"], **thresholds}
        check_count(self.thresholds["recent_keep_turns"], "recent_keep_turns")
        check_count(self.thresholds["evidence_max_span_tokens"], "evidence_max_span_tokens")
        check_fraction(self.thresholds["evidence_keep_pct"], "evidence_keep_pct")

    # ── Token counting ───────────────────────────────────────────────────────

    def _component_tokens(self, comp: Dict[str, Any]) -> int:
        """Count tokens in a component dict."""
        text = comp.get("text", "")
        check_text(text, "text")
        used = _count_tokens(text)
        for item in comp.get("items", []):
            span = item.text if hasattr(item, "text") else item.get("text", "")
            check_text(span, "items.text")
            used += _count_tokens(span)
        return used

    def _total_used(self, components: Dict[str, Any]) -> int:
        return sum(self._component_tokens(c) for c in components.values())

    # ── Trim actions ─────────────────────────────────────────────────────────

    def _trim_history(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Keep last N recent turns, drop earlier."""
        keep_turns = max(1, self.thresholds["recent_keep_turns"])
        recent_comp = components.get("recent")
        if not recent_comp:
            return components

        text = recent_comp.get("text", "")
        # Assume turns separated by double-newline
        turns = [t for t in text.split("\n\n") if t.strip()]
        if len(turns) > keep_turns:
            kept = turns[-keep_turns:]
            components["recent"] = {**recent_comp, "text": "\n\n".join(kept)}
        return components

    def _trim_evidence_by_score(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Drop lowest-scoring evidence items (keep top keep_pct)."""
        evidence = components.get("evidence")
        if not evidence or not evidence.get("items"):
            return components

        keep_pct = float(self.thresholds.get("evidence_keep_pct", 0.80))
        items = list(evidence["items"])
        items.sort(key=_score, reverse=True)
        keep_count = max(int(keep_pct > 0), int(len(items) * keep_pct))
        components["evidence"] = {**evidence, "items": items[:keep_count]}
        return components

    def _trim_evidence_verbosity(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Truncate each evidence span to max_span_tokens."""
        evidence = components.get("evidence")
        if not evidence or not evidence.get("items"):
            return components

        max_span = int(self.thresholds.get("evidence_max_span_tokens", 30))
        # allocate() already deep-copied the items. Keep any framework
        # metadata attached to an excerpt and its concrete type.
        for item in evidence["items"]:
            if hasattr(item, "text"):
                item.text = _truncate_tokens(item.text, max_span)
            else:
                item["text"] = _truncate_tokens(item.get("text", ""), max_span)
        return components

    def _trim_skills(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Replace tool/skill schemas with ref-only placeholders."""
        tools = components.get("tools")
        if not tools:
            return components

        text = tools.get("text", "")
        if not text:
            return components

        # Replace verbose JSON schemas with a one-liner stub
        # Heuristic: schemas contain { and are > 200 tokens
        if _count_tokens(text) > 200:
            components["tools"] = {
                **tools,
                "text": "[tool schemas omitted — send ref only; request full schemas if needed]",
            }
        return components

    def _trim_prose_background(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Keep the most recent non-empty turn intact."""
        recent = components.get("recent")
        if recent:
            text = recent.get("text", "").rstrip()
            recent["text"] = text.rsplit("\n\n", 1)[-1]
        return components

    def _fit_remaining(self, editable: Dict[str, Any], available: int) -> None:
        """Retain as many of the best evidence spans as the hard cap permits."""
        self._trim_prose_background(editable)
        remaining = available - self._component_tokens(editable.get("recent", {}))
        if remaining < 0:
            raise ValueError("The required state and current turn exceed total_tokens.")
        tools = editable.get("tools")
        if tools and self._component_tokens(tools) > remaining:
            if "text" in tools:
                tools["text"] = ""
            if "items" in tools:
                tools["items"] = []
        if tools:
            remaining -= self._component_tokens(tools)
        evidence = editable.get("evidence")
        if not evidence:
            return
        if "text" in evidence:
            evidence["text"], used = truncate_to_tokens(evidence["text"], remaining)
            remaining -= used
        if "items" in evidence:
            kept = []
            for item in sorted(evidence["items"], key=_score, reverse=True):
                if remaining <= 0:
                    break
                source = item.text if hasattr(item, "text") else item.get("text", "")
                excerpt, used = truncate_to_tokens(source, remaining)
                if not excerpt:
                    continue
                if hasattr(item, "text"):
                    item.text = excerpt
                else:
                    item["text"] = excerpt
                kept.append(item)
                remaining -= used
            evidence["items"] = kept

    # ── Main allocate API ────────────────────────────────────────────────────

    def allocate(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """
        Allocate token budget across components, trimming as needed.

        Args:
            components: {
                'state':    {'text': ..., 'priority': 'critical'},
                'recent':   {'text': ..., 'priority': 'high'},
                'evidence': {'items': [...], 'priority': 'medium'},
                'tools':    {'text': ..., 'priority': 'variable'},
            }

        Returns:
            Trimmed components that fit within total_tokens budget.
        """
        check_count(self.total_tokens, "total_tokens")
        # Deep copy to avoid mutating caller's data
        components = copy.deepcopy(components)
        total_used = self._total_used(components)

        if total_used <= self.total_tokens:
            return components  # Already within budget

        editable = {
            k: v
            for k, v in components.items()
            if k in ("recent", "tools", "evidence") and v.get("priority") != "critical"
        }
        required = total_used - self._total_used(editable)
        if required > self.total_tokens:
            raise ValueError("The required context exceeds total_tokens.")

        import logging as _logging

        _log = _logging.getLogger("tokenpak.telemetry.budgeter")
        _log.info(
            "Over budget: %d/%d tokens. Applying trim policy...",
            total_used,
            self.total_tokens,
        )

        trim_actions = {
            "older_history": self._trim_history,
            "low_score_evidence": self._trim_evidence_by_score,
            "verbose_evidence": self._trim_evidence_verbosity,
            "nonessential_skills": self._trim_skills,
            "prose_background": self._trim_prose_background,
        }

        for action_name in self.trim_order:
            if total_used <= self.total_tokens:
                break

            action = trim_actions.get(action_name)
            if action:
                before = total_used
                action(editable)
                total_used = required + self._total_used(editable)
                saved = before - total_used
                if saved > 0:
                    _log.info(
                        "  %s: saved %d tokens (now %d/%d)",
                        action_name,
                        saved,
                        total_used,
                        self.total_tokens,
                    )

        if total_used > self.total_tokens:
            self._fit_remaining(editable, self.total_tokens - required)
        components.update(editable)
        return components

    # ── Stats ────────────────────────────────────────────────────────────────

    def budget_report(self, components: Dict[str, Any]) -> Dict[str, Any]:
        """Return token usage per bucket."""
        report = {}
        total = 0
        for key, comp in components.items():
            used = self._component_tokens(comp)
            total += used
            report[key] = {
                "tokens": used,
                "pct": round(used / self.total_tokens * 100, 1) if self.total_tokens else 0,
            }
        report["_total"] = {"tokens": total, "budget": self.total_tokens}
        return report

    def __repr__(self) -> str:
        return f"<Budgeter total_tokens={self.total_tokens}>"


__all__ = ["Budgeter"]
