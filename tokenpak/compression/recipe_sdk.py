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

import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from tokenpak.core.tokens import count_tokens_uncached, tokenizer_name

from ._recipe_ops import MATCH_KEYS, OPERATIONS, execute, validate
from .recipes import _OSS_RECIPES_DIR, CompressionRecipe

# ── Schema ────────────────────────────────────────────────────────────────────

RECIPE_SCHEMA: dict[str, Any] = {
    "required_top_level": ["name", "category", "description", "pattern", "action"],
    "pattern_keys": {
        "required": ["match"],
        "match_modes": ["any", *MATCH_KEYS],
        "match_mode_keys": {name: [key] for name, key in MATCH_KEYS.items()},
    },
    "action_keys": {
        "required": ["operations"],
        "optional": ["compression_hint"],
        "compression_hint_range": (0.0, 1.0),
    },
    "known_operation_types": sorted(OPERATIONS),
    "known_categories": [
        "common_patterns",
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
        "legal",
        "medical",
        "config",
        "logs",
        "git",
        "rust",
        "go",
    ],
}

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
            name: Recipe name (used as filename if no output_dir conflict).
            output_dir: Directory to write the file into.
            category: Recipe category hint.
            description: Short description for the recipe.
            match_mode: Default pattern match mode.
            ext: File extension hint (for extension match mode).
            domain_example: If "legal" or "medical", emit a domain-specific template.

        Returns:
            Path to the created file.
        """
        safe_name = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
        if not safe_name or not category.strip():
            raise RecipeValidationError("Use a nonempty name and category")
        if domain_example is not None and domain_example not in DOMAIN_EXAMPLE_RECIPES:
            raise RecipeValidationError("Unknown domain example")
        if domain_example:
            data = {**DOMAIN_EXAMPLE_RECIPES[domain_example], "name": safe_name}
            if description:
                data["description"] = description
        else:
            extension = "." + ext.strip().lstrip(".")
            if extension == "." and match_mode in ("extension", "filename", "path_pattern"):
                raise RecipeValidationError("A file extension is required")
            examples = {
                "extension": {"extensions": [extension]},
                "filename": {"filenames": ["example" + extension]},
                "content": {"keywords": ["TODO"]},
                "path_pattern": {"path_patterns": [re.escape(extension) + r"$"]},
                "any": {},
            }
            if match_mode not in examples:
                raise RecipeValidationError(f"Unknown match mode: {match_mode}")
            data = {
                "name": safe_name,
                "category": category,
                "description": description or f"Custom recipe for {safe_name}",
                "pattern": {"match": match_mode, **examples[match_mode]},
                "action": {
                    "compression_hint": 0.2,
                    "operations": [{"type": "strip_comments"}, {"type": "collapse_whitespace"}],
                },
            }
        out = Path(output_dir) / (safe_name + ".yaml")
        content = f"# TokenPak recipe. Review with tokenpak recipe test {out.name}\n"
        content += yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("x", encoding="utf-8") as stream:
                stream.write(content)
        except OSError as exc:
            raise RecipeValidationError(f"Cannot create {out}: {exc}") from exc
        return out

    def validate(self, recipe_file: str | Path) -> list[str]:
        """Check a local YAML recipe. Return warnings or raise RecipeValidationError."""
        return _load(recipe_file)[1]

    def apply_builtin(
        self, name: str, *, input_text: str, filename_hint: str = "", require_match: bool = True
    ) -> dict[str, Any]:
        """Apply one packaged recipe by name, without local overrides.

        A known rule can be loaded without discovering the entire catalog.
        Only disable the match check for content you have explicitly classified.
        The receipt still reports the actual pattern match.
        Use ``apply`` with a catalog record or YAML path for custom behavior.
        """
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            raise RecipeValidationError("Expected a built-in recipe name, not a file path.")
        if not isinstance(require_match, bool):
            raise RecipeValidationError("require_match must be a boolean.")
        item, warnings = _builtin(name)
        return _result(
            item,
            input_text,
            filename_hint,
            list(warnings),
            preview=False,
            require_match=require_match,
        )

    def apply(
        self,
        recipe: str | Path | CompressionRecipe,
        *,
        input_text: str,
        filename_hint: str = "",
    ) -> dict[str, Any]:
        """Return the transformed text and receipt. Unmatched inputs are left intact.

        Use a YAML path or a catalog record returned by get_oss_engine().get_recipe().
        Treat the output as a model-facing excerpt. Always edit the original file.
        """
        item, warnings = _load(recipe)
        return _result(item, input_text, filename_hint, warnings, preview=False)

    def test(
        self,
        recipe_file: str | Path,
        *,
        input_text: str | None = None,
        input_file: str | Path | None = None,
        filename_hint: str = "",
    ) -> dict[str, Any]:
        """Preview the first 500 characters. With no file hint, exercise file rules on sample text."""
        item, warnings = _load(recipe_file)
        if input_file is not None and input_text is not None:
            raise RecipeValidationError("Supply input_file or input_text, not both")
        if input_file is not None:
            try:
                text = Path(input_file).read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise RecipeValidationError(f"Cannot read UTF-8 sample: {exc}") from exc
            filename_hint = filename_hint or str(input_file)
        elif input_text is not None:
            text = input_text
        else:
            text = _default_sample_for_category(item.category)
        report = _result(item, text, filename_hint, warnings, preview=True)
        output = report.pop("output")
        report["output_preview"] = output[:500] + ("…" if len(output) > 500 else "")
        return report

    def benchmark(
        self,
        recipe_file: str | Path,
        *,
        samples: list[str] | None = None,
        runs: int = 5,
    ) -> dict[str, Any]:
        """Time only the transformations, excluding YAML loading, matching and token counting.

        Samples are supplied directly to the operations. Counts cover one pass
        over the samples, regardless of the number of timing repetitions.
        """
        if type(runs) is not int or runs <= 0:
            raise RecipeValidationError("runs must be a positive integer")
        item, warnings = _load(recipe_file)
        operations = item.operations
        if samples is None:
            samples = [_default_sample_for_category(item.category)]
        if (
            not isinstance(samples, list)
            or not samples
            or not all(isinstance(s, str) for s in samples)
        ):
            raise RecipeValidationError("samples must be a nonempty list of strings")

        ratios = []
        elapsed = maximum = 0.0
        minimum = float("inf")
        tokens_in = tokens_out = changed_samples = 0
        skipped = []
        for i, sample in enumerate(samples):
            for _ in range(runs):
                start = time.perf_counter()
                output, _, _, omitted = execute(sample, operations)
                ms = (time.perf_counter() - start) * 1000
                minimum = min(minimum, ms)
                maximum = max(maximum, ms)
                elapsed += ms
            changed_samples += int(sample != output)
            skipped.extend({"sample": i, **op} for op in omitted)
            tokens_in += count_tokens_uncached(sample)
            tokens_out += count_tokens_uncached(output)
            ratios.append((len(sample) - len(output)) / max(len(sample), 1))

        mean = round(sum(ratios) / len(samples), 4)
        return {
            "recipe": item.name,
            "category": item.category,
            "warnings": warnings,
            "samples_tested": len(samples),
            "runs_per_sample": runs,
            "samples_changed": changed_samples,
            "ops_skipped": skipped,
            "total_chars_processed": sum(map(len, samples)),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "tokenizer": tokenizer_name() or "chars/4",
            "compression": {
                "mean": mean,
                "min": round(min(ratios), 4),
                "max": round(max(ratios), 4),
            },
            "timing_ms": {
                "mean": round(elapsed / (len(samples) * runs), 6),
                "min": round(minimum, 6),
                "max": round(maximum, 6),
            },
            "hint_vs_actual": {"hint": item.action.get("compression_hint"), "actual_mean": mean},
        }


def _load(source: str | Path | CompressionRecipe) -> tuple[CompressionRecipe, list[str]]:
    if isinstance(source, CompressionRecipe):
        # Records can also be constructed directly or edited after discovery.
        try:
            validate(source.pattern, source.action)
        except ValueError as exc:
            raise RecipeValidationError(str(exc)) from exc
        recipe = source
    else:
        try:
            data = yaml.safe_load(Path(source).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                missing = [k for k in RECIPE_SCHEMA["required_top_level"] if k not in data]
                if missing:
                    raise RecipeValidationError("Missing required field: " + ", ".join(missing))
            recipe = CompressionRecipe.from_dict(data, source=str(source))
        except (OSError, yaml.YAMLError, ValueError) as exc:
            raise RecipeValidationError(str(exc)) from exc
    warnings = []
    if recipe.category not in RECIPE_SCHEMA["known_categories"]:
        warnings.append(f"Unknown category '{recipe.category}'. Check discoverability.")
    if not recipe.description:
        warnings.append("Add a description to make the recipe easier to discover.")
    if not recipe.operations:
        warnings.append("action.operations is empty. The recipe has no effect.")
    for i, op in enumerate(recipe.operations):
        if op["type"] not in OPERATIONS:
            warnings.append(
                f"Custom operation {op['type']!r} at index {i} has no local implementation."
            )
    return recipe, warnings


@lru_cache(maxsize=64)
def _builtin(name: str) -> tuple[CompressionRecipe, tuple[str, ...]]:
    """Cache private, validated records. Never hand out the cached warning list."""
    path = _OSS_RECIPES_DIR / f"{name}.yaml"
    if not path.is_file():
        raise RecipeValidationError(f"Unknown built-in recipe {name!r}.")
    item, warnings = _load(path)
    if item.name != name:
        raise RecipeValidationError(f"Packaged recipe name mismatch for {name!r}.")
    return item, tuple(warnings)


def _result(
    recipe: CompressionRecipe,
    text: str,
    filename: str,
    warnings: list[str],
    *,
    preview: bool,
    require_match: bool = True,
) -> dict[str, Any]:
    if not isinstance(text, str) or not isinstance(filename, str):
        raise RecipeValidationError("input_text and filename_hint must be strings")
    matched = recipe.matches(filename=filename, content_sample=text)
    force = (
        preview
        and not filename
        and recipe.match_mode in MATCH_KEYS
        and recipe.match_mode != "content"
    )
    if force:
        warnings.append(
            "Previewing a file rule without a filename. Supply filename_hint to verify matching."
        )
    if not matched and not require_match:
        warnings.append("Applied the selected rule despite a pattern mismatch by explicit request.")
    use_rule = matched or force or not require_match
    output, applied, changed, skipped = execute(text, recipe.operations if use_rule else [])
    before = count_tokens_uncached(text)
    after = count_tokens_uncached(output) if output != text else before
    return {
        "valid": True,
        "warnings": warnings,
        "pattern_match": matched,
        "forced_preview": force,
        "filename_hint": filename or "(none)",
        "ops_applied": applied,
        "ops_changed": changed,
        "ops_skipped": skipped,
        "input_chars": len(text),
        "output_chars": len(output),
        "input_tokens": before,
        "output_tokens": after,
        "tokenizer": tokenizer_name() or "chars/4",
        "compression_ratio": round((len(text) - len(output)) / max(len(text), 1), 4),
        "compression_hint": recipe.action.get("compression_hint"),
        "output": output,
    }


def _apply_operations(text: str, operations: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Compatibility helper. Use RecipeSDK.apply for per-step diagnostics."""
    output, applied, _, _ = execute(text, operations)
    return output, applied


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


__all__ = ["DOMAIN_EXAMPLE_RECIPES", "RECIPE_SCHEMA", "RecipeSDK", "RecipeValidationError"]
