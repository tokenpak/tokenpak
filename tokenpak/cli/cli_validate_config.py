# SPDX-License-Identifier: Apache-2.0
"""
TokenPak Config Validation CLI

Comprehensive validation for TokenPak YAML/JSON config files:
- YAML syntax (proper indentation, valid syntax)
- Required fields (server, providers)
- Field types (port: int, host: str, models: list, etc.)
- Path validity (log dirs, cache dirs)
- Port availability (check if port is in use)
- Environment variable resolution (detect missing env vars)
- Unknown fields (warn on typos or deprecated keys)

Usage:
    tokenpak validate-config <config_file>

Exit codes:
    0 — Config is valid
    1 — Config has errors (startup would fail)
    2 — Config has warnings only (will work but issues detected)
"""

from __future__ import annotations

__all__ = (
    "ConfigError",
    "ConfigValidator",
    "cmd_validate_config",
    "format_errors",
    "validate_config_dict",
    "validate_config_file",
)


from argparse import Namespace
from pathlib import Path

from tokenpak.core.config_validation import (
    ConfigError,
    ConfigValidator,
    format_errors,
    validate_config_dict,
    validate_config_file,
)
from tokenpak.core.config_validation import (
    ValidationErrorDict as ValidationErrorDict,
)


def cmd_validate_config(args: Namespace) -> int:
    """CLI command: tokenpak validate-config <config_file>"""
    config_file = args.file

    validator = ConfigValidator()
    exit_code, errors, warnings = validator.validate(config_file)

    # Print results
    path = Path(config_file).expanduser()
    total_issues = len(errors) + len(warnings)

    if exit_code == 0:
        # Success
        print(f"✅ Config is valid: {path}")
        print(f"   (Server: {path.parent.name}/{path.name})")
        return 0

    # Print errors and warnings
    if errors or warnings:
        print(f"\n{'❌ Validation failed' if errors else '⚠️  Warnings detected'}")
        print(f"   {len(errors)} error(s), {len(warnings)} warning(s)\n")

    # Print errors first
    for err in errors:
        print(err.format("❌ ERROR"))
        print()

    # Then warnings
    for warn in warnings:
        print(warn.format("⚠️  WARNING"))
        print()

    if errors:
        print("Fix errors before starting TokenPak.")
    elif warnings:
        print("Config will work, but address these warnings.")

    return exit_code
