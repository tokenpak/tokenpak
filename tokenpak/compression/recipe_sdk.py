"""
TokenPak Recipe SDK — Custom recipe development tooling.

Provides scaffolding, validation, testing, and benchmarking for
custom compression recipes (YAML-based declarative format).

Usage (CLI layer in cli.py):
    tokenpak recipe create <name>
    tokenpak recipe test   <file>
    tokenpak recipe validate <file>
    tokenpak recipe benchmark <file>

Programmatic usage::

    from tokenpak.compression.recipe_sdk import RecipeSDK
    sdk = RecipeSDK()
    sdk.validate("my_recipe.yaml")
    result = sdk.test("my_recipe.yaml", input_text="...")
    bench  = sdk.benchmark("my_recipe.yaml", samples=[...])
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from typing import TypeGuard as _TypeGuard

import yaml

# ── Schema ────────────────────────────────────────────────────────────────────

RECIPE_SCHEMA: dict[str, Any] = {
    "required_top_level": ["name", "category", "description", "pattern", "action"],
    "pattern_keys": {
        "required": ["match"],
        "match_modes": ["any", "extension", "filename", "content", "path_pattern"],
        "match_mode_keys": {
            "extension": ["extensions"],
            "filename": ["filenames"],
            "content": ["keywords"],
            "path_pattern": ["path_patterns"],
        },
    },
    "action_keys": {
        "required": ["operations"],
        "optional": ["compression_hint"],
        "compression_hint_range": (0.0, 1.0),
    },
    "known_operation_types": [
        "regex_replace",
        "strip_comments",
        "deduplicate_lines",
        "truncate_lines",
        "remove_empty_lines",
        "python_docstring_compress",
        "collapse_whitespace",
        "remove_filler_phrases",
        "json_compact",
        "keyword_filter",
    ],
    "known_categories": [
        "python",
        "javascript",
        "typescript",
        "markdown",
        "yaml",
        "json",
        "sql",
        "html",
        "css",
        "general",
        "common_patterns",
        "legal",
        "medical",
        "config",
        "logs",
        "git",
        "rust",
        "go",
    ],
}

# ── SCAFFOLD TEMPLATE ─────────────────────────────────────────────────────────

_SCAFFOLD_TEMPLATE = """\
# TokenPak custom compression recipe
# Edit the pattern to select files and the operations to change the preview.
# The hint is the expected fraction of characters removed (0 to 1).
# From this directory, run:
#   tokenpak recipe validate {filename}
#   tokenpak recipe test {filename} --input-file sample.txt
#   tokenpak recipe benchmark {filename}

"""

# ── Domain-specific example recipes ──────────────────────────────────────────

DOMAIN_EXAMPLE_RECIPES: dict[str, dict[str, Any]] = {
    "legal": {
        "name": "legal-boilerplate-removal",
        "category": "legal",
        "description": "Remove standard legal boilerplate and recitals to focus on operative clauses.",
        "pattern": {
            "match": "content",
            "keywords": ["WHEREAS", "NOW, THEREFORE", "IN WITNESS WHEREOF", "RECITALS"],
        },
        "action": {
            "compression_hint": 0.35,
            "operations": [
                {
                    "type": "regex_replace",
                    "pattern": r"WHEREAS[^;]+;",
                    "replacement": "[WHEREAS RECITAL OMITTED]",
                    "flags": ["DOTALL"],
                },
                {
                    "type": "regex_replace",
                    "pattern": r"IN WITNESS WHEREOF[^.]+\.",
                    "replacement": "[SIGNATURE BLOCK OMITTED]",
                    "flags": ["DOTALL"],
                },
                {"type": "collapse_whitespace"},
                {"type": "remove_empty_lines", "max_consecutive": 1},
            ],
        },
    },
    "medical": {
        "name": "medical-boilerplate-removal",
        "category": "medical",
        "description": "Strip administrative headers and standard disclaimers from clinical notes.",
        "pattern": {
            "match": "content",
            "keywords": ["PATIENT:", "DOB:", "MRN:", "CONFIDENTIALITY NOTICE"],
        },
        "action": {
            "compression_hint": 0.25,
            "operations": [
                {
                    "type": "regex_replace",
                    "pattern": r"CONFIDENTIALITY NOTICE[^\n]+\n",
                    "replacement": "",
                    "flags": ["MULTILINE"],
                },
                {
                    "type": "regex_replace",
                    "pattern": r"(Patient Name|DOB|MRN|Date of Birth): [^\n]+\n",
                    "replacement": "",
                    "flags": ["MULTILINE", "IGNORECASE"],
                },
                {"type": "collapse_whitespace"},
            ],
        },
    },
}


# ── RecipeSDK ─────────────────────────────────────────────────────────────────


class RecipeValidationError(ValueError):
    """Raised when a recipe file fails schema validation."""


_REGEX_FLAGS = {
    "I": re.I,
    "M": re.M,
    "S": re.S,
    "A": re.A,
    "U": re.U,
    "X": re.X,
    "IGNORECASE": re.I,
    "MULTILINE": re.M,
    "DOTALL": re.S,
    "ASCII": re.A,
    "UNICODE": re.U,
    "VERBOSE": re.X,
}


def _text(value: object, *, allow_empty: bool = False) -> bool:
    """Return whether *value* is UTF-8 text with a visible character.

    Use this for labels such as a name or category, which the catalog strips.
    """
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _literal(value: object) -> _TypeGuard[str]:
    """Return whether *value* is non-empty UTF-8 text, counting whitespace as text.

    Regexes, keywords and other matchers are used as written, so a tab or a
    space is a real pattern. Only the empty string is missing.
    """
    return isinstance(value, str) and value != "" and _text(value, allow_empty=True)


def _strings(value: object) -> _TypeGuard[list[str]]:
    return isinstance(value, list) and bool(value) and all(_literal(v) for v in value)


def _regex_parts(op: dict[str, Any]) -> tuple[re.Pattern[str], str]:
    pattern = op.get("pattern")
    replacement = op.get("replacement", "")
    if not _literal(pattern):
        raise ValueError("pattern must be a non-empty string")
    if "replacement_fn" in op:
        if op["replacement_fn"] != "add_space_after_hash" or "replacement" in op:
            raise ValueError(
                "expected a replacement string or replacement_fn: add_space_after_hash"
            )
        replacement = r"\g<0> "
    if not isinstance(replacement, str) or not _text(replacement, allow_empty=True):
        raise ValueError("replacement must be a string")
    names = op.get("flags", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise ValueError("flags must be a name or list of names")
    flags = 0
    for name in names:
        if not isinstance(name, str) or name.upper() not in _REGEX_FLAGS:
            raise ValueError(f"unknown regex flag {name!r}")
        flags |= _REGEX_FLAGS[name.upper()]
    return re.compile(pattern, flags), replacement


def _check_operation(op: dict[str, Any]) -> None:
    kind = op["type"]
    if kind == "regex_replace":
        regex, replacement = _regex_parts(op)
        # Compile replacement escapes and group references even if no sample matches.
        regex.sub(replacement, "")
    elif kind in ("remove_empty_lines", "truncate_lines"):
        key, minimum = ("max_length", 1) if kind == "truncate_lines" else ("max_consecutive", 0)
        value = op.get(key, minimum)
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} must be an integer >= {minimum}")
    elif kind == "keyword_filter" and not _strings(op.get("keep_keywords")):
        raise ValueError("keep_keywords must be a non-empty list of strings")
    elif kind == "python_docstring_compress" and op.get("mode", "keep_summary") not in (
        "keep_summary",
        "remove",
    ):
        raise ValueError("mode must be keep_summary or remove")


def _read_utf8(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise RecipeValidationError(f"File not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise RecipeValidationError(f"Cannot read {path}: {exc}") from exc


def _looks_like_path(text: str) -> bool:
    """Return whether *text* names a file rather than a catalog recipe."""
    return "/" in text or "\\" in text or Path(text).suffix.lower() in (".yaml", ".yml")


def _load_samples(path: Path) -> list[str]:
    """Accept a JSON string array or a single plain-text sample."""
    raw = _read_utf8(path)
    try:
        samples = json.loads(raw)
    except json.JSONDecodeError as exc:
        if path.suffix.lower() == ".json":
            raise RecipeValidationError(
                f"Invalid JSON in {path} at line {exc.lineno}, column {exc.colno}."
            ) from exc
        return [raw]
    except (ValueError, RecursionError) as exc:
        raise RecipeValidationError(f"Invalid samples file: {path}") from exc
    if isinstance(samples, list):
        return samples
    if path.suffix.lower() != ".json":
        return [raw]
    raise RecipeValidationError(f"{path} must contain a JSON array of sample strings.")


class RecipeSDK:
    """Tooling for developing, testing, and benchmarking custom recipes."""

    # ── Create ────────────────────────────────────────────────────────────────

    def create(
        self,
        name: str,
        *,
        output_dir: str | Path = ".",
        category: str = "general",
        description: str = "",
        match_mode: str = "extension",
        ext: str = "txt",
        domain_example: str | None = None,
    ) -> Path:
        """Scaffold a new recipe YAML file.

        Args:
            name: Recipe name. Existing files are never overwritten.
            output_dir: Directory to write the file into.
            category: Recipe category hint.
            description: Short description for the recipe.
            match_mode: Default pattern match mode.
            ext: File extension hint (for extension match mode).
            domain_example: If "legal" or "medical", emit a domain-specific template.

        Returns:
            Path to the created file.
        """
        # Sanitise name: lowercase, hyphens
        if not _text(name) or not _text(category) or not _text(description, allow_empty=True):
            raise RecipeValidationError(
                "Use a non-empty name and category and a UTF-8 description."
            )
        safe_name = re.sub(r"[\W_]", "-", name.lower()).strip("-")
        if not safe_name:
            raise RecipeValidationError("Recipe name must include a letter or number.")
        if match_mode not in RECIPE_SCHEMA["pattern_keys"]["match_modes"]:
            raise RecipeValidationError(f"Unknown match mode: {match_mode!r}")
        out = Path(output_dir) / f"{safe_name}.yaml"
        if domain_example is not None:
            if not isinstance(domain_example, str) or domain_example not in DOMAIN_EXAMPLE_RECIPES:
                raise RecipeValidationError("Domain example must be legal or medical.")
            recipe = {**DOMAIN_EXAMPLE_RECIPES[domain_example], "name": safe_name}
        else:
            pattern: dict[str, Any] = {"match": match_mode}
            if match_mode == "content":
                pattern["keywords"] = ["hello"]
            elif match_mode != "any":
                if not _text(ext) or not ext.strip().lstrip(".") or "/" in ext or "\\" in ext:
                    raise RecipeValidationError("Use a file extension such as txt or .py.")
                suffix = "." + ext.strip().lstrip(".")
                if match_mode == "extension":
                    pattern["extensions"] = [suffix]
                elif match_mode == "filename":
                    pattern["filenames"] = ["sample" + suffix]
                else:
                    pattern["path_patterns"] = [re.escape(suffix) + "$"]
            recipe = {
                "name": safe_name,
                "category": category,
                "description": description or f"Custom recipe for {safe_name}",
                "pattern": pattern,
                "action": {
                    "compression_hint": 0.2,
                    "operations": [{"type": "strip_comments"}, {"type": "collapse_whitespace"}],
                },
            }
        content = _SCAFFOLD_TEMPLATE.format(filename=out.name) + yaml.safe_dump(
            recipe, sort_keys=False, allow_unicode=True
        )
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("x", encoding="utf-8") as f:
                f.write(content)
        except FileExistsError as exc:
            raise RecipeValidationError(
                f"{out} already exists. Choose another name or directory."
            ) from exc
        except (OSError, ValueError) as exc:
            raise RecipeValidationError(f"Cannot create {out}: {exc}") from exc
        return out

    # ── Validate ──────────────────────────────────────────────────────────────

    def validate(self, recipe_file: str | Path) -> list[str]:
        """Validate a recipe file or catalog name against the schema.

        Returns:
            List of warning strings (empty == fully valid).

        Raises:
            RecipeValidationError: On hard schema violations.
        """
        _, warnings = self._validated(recipe_file)
        return warnings

    def _validated(self, recipe: str | Path) -> tuple[dict[str, Any], list[str]]:
        """Resolve *recipe* to one checked document.

        An existing file at that path wins. Otherwise the exact text is looked
        up in the catalog, which includes the active home's overlay, so a name
        from ``recipe list`` works even with dots or spaces. A name whose user
        file is invalid fails with that file's error; it never falls back to
        the packaged recipe. Text that looks like a path (a separator or a
        .yaml or .yml suffix) reports a missing file, other text an unknown name.
        """
        path = Path(recipe)
        if path.is_file():
            return self._validated_file(path)
        name = recipe if isinstance(recipe, str) else str(recipe)
        from tokenpak.compression.recipes import get_oss_engine

        engine = get_oss_engine()
        entry = engine.get_recipe(name)
        if entry is not None:
            return self._check_document(
                {
                    "name": entry.name,
                    "category": entry.category,
                    "description": entry.description,
                    "pattern": entry.pattern.copy(),
                    "action": entry.action.copy(),
                }
            )
        problem = engine.invalid_recipes().get(name)
        if problem is not None:
            raise RecipeValidationError(
                f"Recipe '{name}' is unavailable because a user recipe file is invalid: "
                f"{problem}. Fix or remove that file."
            )
        if path.exists() or _looks_like_path(name):
            return self._validated_file(path)
        raise RecipeValidationError(
            f"Unknown recipe '{name}'. No file has that path and the catalog has no recipe "
            "with that name. Run tokenpak recipe list or pass a YAML file."
        )

    @staticmethod
    def _parse_file(path: Path) -> object:
        text = _read_utf8(path)
        try:
            return yaml.safe_load(text)
        except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
            mark = getattr(exc, "problem_mark", None)
            location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
            raise RecipeValidationError(f"Invalid YAML in {path}{location}.") from exc

    @staticmethod
    def _validated_file(path: Path) -> tuple[dict[str, Any], list[str]]:
        return RecipeSDK._check_document(RecipeSDK._parse_file(path))

    @staticmethod
    def _check_document(raw: object) -> tuple[dict[str, Any], list[str]]:
        if not isinstance(raw, dict):
            raise RecipeValidationError("Recipe must be a YAML mapping at the top level.")

        errors: list[str] = []
        warnings: list[str] = []
        for field in RECIPE_SCHEMA["required_top_level"]:
            if field not in raw:
                errors.append(f"Missing required field: '{field}'")
        if errors:
            raise RecipeValidationError("; ".join(errors))

        for field in ("name", "category"):
            if not _text(raw[field]):
                errors.append(f"Field '{field}' must be a non-empty string.")
        cat = raw["category"]
        if _text(cat) and cat not in RECIPE_SCHEMA["known_categories"]:
            warnings.append(f"Unknown category '{cat}'. This may reduce discoverability.")
        if not _text(raw["description"], allow_empty=True):
            errors.append("Field 'description' must be a string.")
        elif not raw["description"].strip():
            warnings.append("Field 'description' is empty. Add a summary for discoverability.")

        pattern = raw["pattern"]
        if not isinstance(pattern, dict):
            errors.append("Field 'pattern' must be a mapping.")
        else:
            mode = pattern.get("match")
            keys = RECIPE_SCHEMA["pattern_keys"]
            if mode not in keys["match_modes"]:
                errors.append(f"Invalid pattern.match. Choose one of {keys['match_modes']}.")
            else:
                for key in keys["match_mode_keys"].get(mode, []):
                    values = pattern.get(key)
                    if not _strings(values):
                        errors.append(f"pattern.{key} must be a non-empty list of strings.")
                    elif key == "path_patterns":
                        for i, expr in enumerate(values):
                            try:
                                re.compile(expr)
                            except (re.error, ValueError, OverflowError, RecursionError) as exc:
                                errors.append(f"pattern.path_patterns[{i}]: {exc}")

        action = raw["action"]
        if not isinstance(action, dict):
            errors.append("Field 'action' must be a mapping.")
        else:
            operations = action.get("operations")
            if not isinstance(operations, list):
                errors.append("action.operations must be a list.")
            elif not operations:
                warnings.append("action.operations is empty. This recipe will have no effect.")
            else:
                for i, op in enumerate(operations):
                    label = f"action.operations[{i}]"
                    if not isinstance(op, dict) or not _text(op.get("type")):
                        errors.append(f"{label} must be a mapping with a non-empty type string.")
                    elif op["type"] not in RECIPE_SCHEMA["known_operation_types"]:
                        warnings.append(
                            f"{label} '{op['type']}' is not built in. Local previews skip this operation."
                        )
                    else:
                        try:
                            _check_operation(op)
                        except (
                            re.error,
                            ValueError,
                            IndexError,
                            OverflowError,
                            RecursionError,
                        ) as exc:
                            errors.append(f"{label}: {exc}")

            if "compression_hint" in action:
                hint = action["compression_hint"]
                try:
                    if type(hint) not in (str, float, int):
                        raise ValueError
                    amount = float(hint)
                    if not 0.0 <= amount <= 1.0:
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    errors.append(
                        "action.compression_hint must be a number in the range [0.0, 1.0]."
                    )
                else:
                    action["compression_hint"] = amount

        if errors:
            raise RecipeValidationError("; ".join(errors))
        return raw, warnings

    # ── Test ─────────────────────────────────────────────────────────────────

    def test(
        self,
        recipe_file: str | Path,
        *,
        input_text: str | None = None,
        input_file: str | Path | None = None,
        filename_hint: str = "",
    ) -> dict[str, Any]:
        """Test a recipe against sample input.

        Validates the recipe, checks pattern matching, and simulates
        operation application where possible.

        Args:
            recipe_file: Path to recipe YAML or a name from recipe list.
            input_text: Raw text to test against.
            input_file: Path to a file to read as input.
            filename_hint: Filename to check pattern matching against.

        Returns:
            Dict with keys: valid, warnings, pattern_match, ops_applied,
            input_chars, output_chars, compression_ratio, output_preview.
        """
        path = Path(recipe_file)
        raw, warnings = self._validated(recipe_file)
        if input_text is not None and input_file is not None:
            raise RecipeValidationError("Choose one of --input-file and --input-text.")
        if not _text(filename_hint, allow_empty=True):
            raise RecipeValidationError("Use a UTF-8 filename hint.")
        if input_file is not None:
            text = _read_utf8(Path(input_file))
            if not filename_hint:
                filename_hint = str(input_file)
        elif input_text is not None:
            if not _text(input_text, allow_empty=True):
                raise RecipeValidationError("Input text must be a UTF-8 string.")
            text = input_text
        else:
            text = _default_sample_for_category(raw.get("category", "general"))

        # Pattern matching check
        from tokenpak.compression.recipes import CompressionRecipe

        recipe_obj = CompressionRecipe.from_dict(raw, source=str(path))
        pattern_match = recipe_obj.matches(filename=filename_hint, content_sample=text[:2000])

        # Apply operations (best-effort simulation)
        result_text, ops_applied = _apply_operations(
            text, raw.get("action", {}).get("operations", [])
        )

        input_size = len(text)
        output_size = len(result_text)
        ratio = (input_size - output_size) / max(input_size, 1)

        return {
            "valid": True,
            "warnings": warnings,
            "pattern_match": pattern_match,
            "filename_hint": filename_hint or "(none)",
            "ops_applied": ops_applied,
            "input_chars": input_size,
            "output_chars": output_size,
            "compression_ratio": round(ratio, 4),
            "compression_hint": raw.get("action", {}).get("compression_hint", None),
            "output_truncated": len(result_text) > 500,
            "output_preview": result_text[:500] + ("…" if len(result_text) > 500 else ""),
        }

    # ── Benchmark ─────────────────────────────────────────────────────────────

    def benchmark(
        self,
        recipe_file: str | Path,
        *,
        samples: list[str] | None = None,
        runs: int = 5,
    ) -> dict[str, Any]:
        """Benchmark a recipe's compression ratio and speed.

        Args:
            recipe_file: Path to recipe YAML or a name from recipe list.
            samples: List of text strings to benchmark against.
                     Defaults to 3 category-appropriate samples.
            runs: Number of repetitions per sample for timing.

        Returns:
            Compression and timing summaries, input_chars (one pass), and
            total_chars_processed (all timed repetitions).
        """
        path = Path(recipe_file)
        raw, warnings = self._validated(recipe_file)
        operations = raw["action"]["operations"]
        category = raw["category"]
        if type(runs) is not int or not 1 <= runs <= sys.maxsize:
            raise RecipeValidationError(
                "runs must be a positive integer within the platform range."
            )
        if samples is None:
            sample = _default_sample_for_category(category)
            samples = [sample, "\n".join(sample.splitlines()[:4]), sample + "\n" + sample]
        if (
            not isinstance(samples, list)
            or not samples
            or not all(_text(item, allow_empty=True) for item in samples)
        ):
            raise RecipeValidationError("Use a non-empty list of UTF-8 sample strings.")

        ratios: list[float] = []
        total_ms = slowest_ms = 0.0
        fastest_ms = float("inf")
        input_chars = sum(len(item) for item in samples)
        for sample in samples:
            result = sample
            for _ in range(runs):
                start = time.perf_counter()
                result, _ = _apply_operations(sample, operations)
                elapsed = (time.perf_counter() - start) * 1000
                total_ms += elapsed
                slowest_ms = max(slowest_ms, elapsed)
                fastest_ms = min(fastest_ms, elapsed)
            ratios.append((len(sample) - len(result)) / max(len(sample), 1))

        return {
            "recipe": raw.get("name", path.stem),
            "category": category,
            "samples_tested": len(samples),
            "runs_per_sample": runs,
            "warnings": warnings,
            "input_chars": input_chars,
            "total_chars_processed": input_chars * runs,
            "compression": {
                "mean": round(sum(ratios) / len(ratios), 4),
                "min": round(min(ratios), 4),
                "max": round(max(ratios), 4),
            },
            "timing_ms": {
                "mean": round(total_ms / (len(samples) * runs), 3),
                "min": round(fastest_ms, 3),
                "max": round(slowest_ms, 3),
            },
            "hint_vs_actual": {
                "hint": raw.get("action", {}).get("compression_hint"),
                "actual_mean": round(sum(ratios) / len(ratios), 4),
            },
        }


# ── Operation dispatcher ──────────────────────────────────────────────────────


def _apply_operations(text: str, operations: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Apply a list of recipe operations to text. Returns (result, applied_op_names)."""
    applied: list[str] = []
    result = text

    for op in operations:
        op_type = op.get("type", "")

        if op_type == "regex_replace":
            regex, replacement = _regex_parts(op)
            result = regex.sub(replacement, result)
            applied.append(op_type)

        elif op_type == "strip_comments":
            # Strip # single-line comments
            result = re.sub(r"(?m)^\s*#.*\n?", "", result)
            applied.append(op_type)

        elif op_type == "deduplicate_lines":
            seen: set[str] = set()
            lines = []
            for line in result.splitlines():
                stripped = line.strip()
                if stripped not in seen:
                    seen.add(stripped)
                    lines.append(line)
            result = "\n".join(lines)
            applied.append(op_type)

        elif op_type == "truncate_lines":
            max_len = int(op.get("max_length", 120))
            result = "\n".join(line[:max_len] for line in result.splitlines())
            applied.append(op_type)

        elif op_type == "remove_empty_lines":
            limit = int(op.get("max_consecutive", 1))
            if limit < len(result):
                result = re.sub(r"\n+", lambda match: match[0][:limit], result)
            applied.append(op_type)

        elif op_type == "collapse_whitespace":
            result = re.sub(r"[ \t]+", " ", result)
            result = re.sub(r"\n{3,}", "\n\n", result)
            applied.append(op_type)

        elif op_type == "python_docstring_compress":
            mode = op.get("mode", "keep_summary")
            if mode == "remove":
                result = re.sub(r'"""[\s\S]*?"""', '""""""', result)
                result = re.sub(r"'''[\s\S]*?'''", "''''''", result)
            elif mode == "keep_summary":

                def _compress_docstring(m: re.Match[str]) -> str:
                    inner = m.group(0)[3:-3].strip()
                    first_line = inner.split("\n")[0].strip()
                    quote = m.group(0)[:3]
                    return f"{quote}{first_line}{quote}"

                result = re.sub(r'"""[\s\S]*?"""', _compress_docstring, result)
            applied.append(op_type)

        elif op_type == "remove_filler_phrases":
            fillers = [
                r"\bIn conclusion\b,?\s*",
                r"\bIt is worth noting that\b\s*",
                r"\bIt should be noted that\b\s*",
                r"\bAs mentioned (above|before|earlier)\b,?\s*",
                r"\bNeedless to say\b,?\s*",
                r"\bObviously\b,?\s*",
                r"\bClearly\b,?\s*",
            ]
            for filler in fillers:
                result = re.sub(filler, "", result, flags=re.IGNORECASE)
            applied.append(op_type)

        elif op_type == "json_compact":
            try:
                parsed = json.loads(result)
                result = json.dumps(parsed, separators=(",", ":"))
                applied.append(op_type)
            except json.JSONDecodeError:
                pass

        elif op_type == "keyword_filter":
            keep_keywords = op.get("keep_keywords", [])
            if keep_keywords:
                lines = [
                    line for line in result.splitlines() if any(kw in line for kw in keep_keywords)
                ]
                result = "\n".join(lines)
                applied.append(op_type)

    return result, applied


# ── Sample generator ──────────────────────────────────────────────────────────


def _default_sample_for_category(category: str) -> str:
    """Return a representative text sample for a given recipe category."""
    samples = {
        "python": '''\
def calculate_total(items: list[dict]) -> float:
    """
    Calculate the total price of all items in the shopping cart.

    This function iterates over each item in the provided list and
    sums up the price * quantity for each item.

    Args:
        items: A list of item dictionaries with 'price' and 'qty' keys.

    Returns:
        The total price as a float.
    """
    # Initialize total
    total = 0.0
    # Loop over items
    for item in items:
        total += item["price"] * item["qty"]
    return total
''',
        "legal": """\
AGREEMENT

WHEREAS, Company A ("Client") desires to engage the services of Company B;
WHEREAS, Company B desires to provide such services to Client;
NOW, THEREFORE, in consideration of the mutual covenants herein, the parties agree:

1. SERVICES. Company B shall provide consulting services.
2. PAYMENT. Client shall pay $5,000 per month.

IN WITNESS WHEREOF, the parties have executed this Agreement as of the date first written above.
""",
        "medical": """\
Patient Name: John Doe
DOB: 01/15/1970
MRN: 12345678
Date: 2026-03-05

CONFIDENTIALITY NOTICE: This document contains protected health information.

CHIEF COMPLAINT: Patient presents with chest pain.
HISTORY: 3-day history of intermittent chest discomfort.
ASSESSMENT: Rule out cardiac etiology.
PLAN: Order EKG, troponin levels. Refer to cardiology.
""",
        "markdown": """\
# Introduction

In conclusion, this document describes the setup process.

It should be noted that the configuration is optional.

## Installation

- Step 1: Download the package
- Step 2: Download the package
- Step 3: Run the installer
- Step 3: Run the installer

## Conclusion

Clearly, the process is straightforward.
""",
        "general": """\
This document contains information about the system.
This document contains information about the system.

   Extra   whitespace   here   is   unnecessary.

In conclusion, the system works as described.
It is worth noting that configuration is required.
It should be noted that defaults are provided.
""",
    }
    return samples.get(category, samples["general"])
