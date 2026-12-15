# SPDX-License-Identifier: Apache-2.0
"""TokenPak Protocol v1.0 Validator.

Validates TokenPak JSON files against the v1.0 schema and protocol rules.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from tokenpak.core._limits import check_text

# ── Schema location ──────────────────────────────────────────────────────────

_SCHEMA_DIR = Path(__file__).parent.parent / "schemas"
_SCHEMA_PATH = _SCHEMA_DIR / "tokenpak-v1.0.json"


# ── Result types ─────────────────────────────────────────────────────────────


class ValidationIssue:
    """A single validation error or warning."""

    def __init__(self, level: str, field: str, message: str) -> None:
        self.level = level  # "error" | "warning" | "info"
        self.field = field  # JSON path, e.g. "header.version"
        self.message = message

    def __str__(self) -> str:
        icon = {"error": "✗", "warning": "⚠", "info": "ℹ"}.get(self.level, "?")
        return f"  {icon} [{self.field}] {self.message}"

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "field": self.field, "message": self.message}


class ValidationResult:
    """Complete result of a pack validation."""

    def __init__(self) -> None:
        self.issues: list[ValidationIssue] = []
        self._valid: bool | None = None

    def error(self, field: str, message: str) -> None:
        self.issues.append(ValidationIssue("error", field, message))

    def warning(self, field: str, message: str) -> None:
        self.issues.append(ValidationIssue("warning", field, message))

    def info(self, field: str, message: str) -> None:
        self.issues.append(ValidationIssue("info", field, message))

    @property
    def valid(self) -> bool:
        return not any(i.level == "error" for i in self.issues)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "warning"]

    def summary(self) -> str:
        e = len(self.errors)
        w = len(self.warnings)
        status = "✓ VALID" if self.valid else "✗ INVALID"
        return f"{status} — {e} error(s), {w} warning(s)"

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "issues": [i.to_dict() for i in self.issues],
        }


# ── Validator ─────────────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _schema() -> dict[str, Any]:
    """Read the packaged schema once. References resolve within this document."""
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _json_value(value: Any, ancestors: set[int]) -> bool:
    """Check unconstrained tool arguments without coercing unsupported values."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        try:
            check_text(value, "value")
        except ValueError:
            return False
        return True
    if isinstance(value, (list, dict)):
        if id(value) in ancestors:
            return False
        ancestors.add(id(value))
        if isinstance(value, list):
            valid = all(_json_value(child, ancestors) for child in value)
        else:
            valid = all(
                isinstance(k, str) and _json_value(k, ancestors) and _json_value(v, ancestors)
                for k, v in value.items()
            )
        ancestors.remove(id(value))
        return valid
    return _number(value)


class TokenPakValidator:
    """Validates TokenPak packs against the v1.0 protocol spec."""

    SUPPORTED_VERSIONS = {"1.0"}
    BLOCK_TYPES = {
        "instructions",
        "code",
        "knowledge",
        "memory",
        "conversation",
        "evidence",
        "system",
    }
    PRIORITY_VALUES = {"critical", "high", "medium", "low", "internal"}
    TRUST_LEVELS = {"verified", "unverified", "generated"}
    TRANSFORM_TYPES = {"merge", "compact", "filter", "enrich", "sign"}
    COMPACTION_MODES = {"lossless", "balanced", "aggressive", "semantic"}
    WORKFLOW_STATUSES = {"not_started", "in_progress", "done", "failed"}
    BLOCK_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-\.]+$")

    def validate(
        self, pack: Mapping[str, object], verbose: bool = False, *, strict: bool = False
    ) -> ValidationResult:
        """Use strict mode before exchanging v1.0 packs with other implementations.

        Compatibility mode preserves warnings for extensions, duplicate tags
        and unfamiliar transforms. Malformed values still produce field errors.
        """
        result = ValidationResult()
        if not isinstance(pack, Mapping):
            result.error("pack", "Pack root must be a JSON object with string keys.")
            return result
        try:
            self._check(pack, _schema(), "", result, strict)
        except RecursionError:
            result.error("pack", "Pack nesting exceeds the supported depth.")
            return result
        self._check_references(pack, result)
        if verbose:
            self._check_quality_hints(pack, result)
        return result

    def validate_file(
        self, path: str | Path, verbose: bool = False, *, strict: bool = False
    ) -> ValidationResult:
        """Read a UTF-8 JSON pack and return file failures as validation issues."""
        result = ValidationResult()
        try:
            decoded = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            result.error("file", f"File not found: {path}")
        except (ValueError, RecursionError) as exc:
            result.error("file", f"Invalid JSON: {exc}")
        except OSError as exc:
            result.error("file", f"Cannot read pack: {exc}")
        else:
            if not isinstance(decoded, dict):
                result.error("file", "Pack root must be a JSON object with string keys.")
            else:
                return self.validate(decoded, verbose=verbose, strict=strict)
        return result

    def _check(
        self, value: Any, rule: dict[str, Any], path: str, result: ValidationResult, strict: bool
    ) -> None:
        """Apply the subset of JSON Schema keywords used by the bundled protocol."""
        if "$ref" in rule:
            rule = _schema()["definitions"][rule["$ref"].rsplit("/", 1)[1]]
        kind = rule.get("type")
        compatibility = result.error if strict else result.warning
        if kind == "object":
            if not isinstance(value, Mapping):
                result.error(
                    path,
                    "Each block must be an object."
                    if path.startswith("blocks[")
                    else "Must be an object.",
                )
                return
            prefix = path + "." if path else ""
            for name in rule.get("required", ()):
                if name not in value:
                    unit = "field" if path else "section"
                    result.error(prefix + name, f"Missing required {unit} '{name}'.")
            props = rule.get("properties", {})
            extra = rule.get("additionalProperties", True)
            for name, item in value.items():
                if not isinstance(name, str) or not _json_value(name, set()):
                    result.error(path or "pack", "Object keys must be valid UTF-8 strings.")
                    continue
                child = prefix + name
                subrule = props.get(name, extra)
                if isinstance(subrule, dict):
                    self._check(item, subrule, child, result, strict)
                elif not _json_value(item, set()):
                    result.error(child, "Must be a JSON value.")
                elif subrule is False:
                    compatibility(child, "Unknown field in the v1.0 schema.")
        elif kind == "array":
            if not isinstance(value, list):
                result.error(path, "Must be an array.")
                return
            if len(value) < rule.get("minItems", 0):
                result.error(path, "At least one block is required.")
            if len(value) > rule.get("maxItems", math.inf):
                result.error(path, "Too many items.")
            if rule.get("uniqueItems") and all(isinstance(x, str) for x in value):
                if len(set(value)) != len(value):
                    compatibility(path, "Duplicate tags found.")
            for i, item in enumerate(value):
                self._check(item, rule["items"], f"{path}[{i}]", result, strict)
        elif kind == "string":
            self._check_string(value, rule, path, result, strict)
        elif kind in ("integer", "number"):
            if (
                not _number(value)
                or (kind == "integer" and (int(value) != value or abs(value) >= 2**53))
                or not rule.get("minimum", -math.inf) <= value <= rule.get("maximum", math.inf)
            ):
                result.error(path, f"Invalid {kind} or value outside the allowed range.")
        elif kind == "boolean" and not isinstance(value, bool):
            result.error(path, "Must be a boolean.")

    def _check_string(
        self, value: Any, rule: dict[str, Any], path: str, result: ValidationResult, strict: bool
    ) -> None:
        if not isinstance(value, str):
            result.error(path, "Must be a string.")
            return
        try:
            check_text(value, path)
        except ValueError as exc:
            result.error(path, str(exc))
            return
        if not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", math.inf):
            result.error(path, "Invalid string length.")
        if path in ("metadata.task", "metadata.source") and not value.strip():
            result.error(path, "Must be a non-empty string.")
        if "enum" in rule and value not in rule["enum"]:
            if not strict and path.startswith("provenance.transforms["):
                result.warning(path, "Unknown transform type.")
            elif path.startswith("blocks[") and path.endswith(".type"):
                result.error(path, f"Unknown block type. Expected one of {rule['enum']}.")
            else:
                result.error(path, f"Expected one of {rule['enum']}.")
        if "pattern" in rule and not re.fullmatch(rule["pattern"], value, re.ASCII):
            if path == "header.version":
                result.error(
                    path, "Invalid version format or unsupported major version. Expected 1.x."
                )
            else:
                result.error(path, "Invalid format.")
        elif path == "header.version" and value not in self.SUPPORTED_VERSIONS:
            result.warning(path, f"Unknown minor version '{value}'.")
        if rule.get("format") == "date-time":
            self._check_iso8601(path, value, result, check_future=path == "metadata.expires")
        if rule.get("format") == "uri":
            try:
                parsed = urlsplit(value)
                if not parsed.scheme or any(c.isspace() for c in value):
                    raise ValueError
                if parsed.scheme in ("http", "https") and not parsed.hostname:
                    raise ValueError
                _ = parsed.port
            except ValueError:
                result.error(path, "Invalid URI.")

    def _check_references(self, pack: Mapping[str, object], result: ValidationResult) -> None:
        ids: set[str] = set()
        blocks = pack.get("blocks")
        if isinstance(blocks, list):
            for i, block in enumerate(blocks):
                if isinstance(block, dict) and isinstance(block.get("id"), str):
                    bid = block["id"]
                    if bid in ids:
                        result.error(f"blocks[{i}].id", f"Duplicate block id '{bid}'.")
                    ids.add(bid)
        emb = pack.get("embeddings")
        vectors = emb.get("block_vectors") if isinstance(emb, dict) else None
        if isinstance(vectors, dict):
            for vid in vectors:
                if isinstance(vid, str) and vid not in ids:
                    result.warning(
                        f"embeddings.block_vectors.{vid}", "Vector references unknown block id."
                    )
        policies = pack.get("policies")
        budget = policies.get("budget") if isinstance(policies, dict) else None
        if isinstance(budget, dict):
            total, cap = budget.get("total"), budget.get("per_block_max")
            if isinstance(total, int) and isinstance(cap, int) and cap > total:
                result.warning(
                    "policies.budget.per_block_max", "per_block_max exceeds total budget."
                )

    def _check_quality_hints(self, pack: Mapping[str, object], result: ValidationResult) -> None:
        """Non-fatal quality checks shown in verbose mode."""
        m = pack.get("metadata", {})
        if not isinstance(m, dict):
            return
        if not m.get("target"):
            result.info("metadata.target", "No target specified. Pack may be broadcast.")
        if not m.get("tags"):
            result.info(
                "metadata.tags", "No tags specified. Tags improve routing and searchability."
            )
        if not m.get("expires"):
            result.info(
                "metadata.expires", "No expiry set. Consider adding TTL for time-sensitive packs."
            )
        blocks = pack.get("blocks", [])
        if not isinstance(blocks, list):
            return
        typed_blocks = [b for b in blocks if isinstance(b, dict)]
        if not any(b.get("type") == "instructions" for b in typed_blocks):
            result.info(
                "blocks", "No 'instructions' block found. Consider adding one for agent context."
            )
        has_evidence = any(b.get("type") == "evidence" for b in typed_blocks)
        if has_evidence and "provenance" not in pack:
            result.info(
                "provenance",
                "Pack has evidence blocks but no provenance section. Consider adding trust_level.",
            )

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _check_iso8601(
        self,
        field: str,
        value: object,
        result: ValidationResult,
        check_future: bool = False,
    ) -> None:
        if not isinstance(value, str):
            result.error(field, "Must be an ISO 8601 string.")
            return
        try:
            if not re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
                value,
                re.ASCII | re.IGNORECASE,
            ):
                raise ValueError
            # Python 3.10 only accepts fractional seconds with 3 or 6 digits.
            normalized = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), value.upper())
            dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
            if check_future:
                now = datetime.now(timezone.utc)
                if dt < now:
                    result.warning(
                        field, f"Timestamp '{value}' is in the past. Pack may be expired."
                    )
        except ValueError:
            result.error(field, f"Invalid ISO 8601 timestamp: '{value}'.")


# ── Test vectors ──────────────────────────────────────────────────────────────

VALID_PACK_MINIMAL = {
    "header": {"version": "1.0", "id": "pak_test001", "created": "2026-03-07T00:00:00Z"},
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [{"type": "knowledge", "id": "ctx", "content": "test content"}],
}

INVALID_PACK_MISSING_HEADER = {
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [{"type": "knowledge", "id": "ctx", "content": "test"}],
}

INVALID_PACK_BAD_VERSION = {
    "header": {"version": "2.0", "id": "pak_test002", "created": "2026-03-07T00:00:00Z"},
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [{"type": "knowledge", "id": "ctx", "content": "test"}],
}

INVALID_PACK_NO_BLOCKS = {
    "header": {"version": "1.0", "id": "pak_test003", "created": "2026-03-07T00:00:00Z"},
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [],
}

INVALID_PACK_BAD_BLOCK_TYPE = {
    "header": {"version": "1.0", "id": "pak_test004", "created": "2026-03-07T00:00:00Z"},
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [{"type": "unknown_type", "id": "ctx", "content": "test"}],
}

INVALID_PACK_DUPLICATE_BLOCK_IDS = {
    "header": {"version": "1.0", "id": "pak_test005", "created": "2026-03-07T00:00:00Z"},
    "metadata": {"task": "test", "source": "agent:test"},
    "blocks": [
        {"type": "knowledge", "id": "same_id", "content": "block 1"},
        {"type": "knowledge", "id": "same_id", "content": "block 2"},
    ],
}


__all__ = [
    "INVALID_PACK_BAD_BLOCK_TYPE",
    "INVALID_PACK_BAD_VERSION",
    "INVALID_PACK_DUPLICATE_BLOCK_IDS",
    "INVALID_PACK_MISSING_HEADER",
    "INVALID_PACK_NO_BLOCKS",
    "TokenPakValidator",
    "VALID_PACK_MINIMAL",
    "ValidationIssue",
    "ValidationResult",
]
