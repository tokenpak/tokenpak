# SPDX-License-Identifier: Apache-2.0
"""TokenPak Protocol v1.0 Validator — public compatibility re-export.

Canonical implementation lives in :mod:`tokenpak.core.validator`. This module
restores the documented :mod:`tokenpak.validator` surface as a thin,
identity-preserving re-export so existing callers, ``isinstance`` checks, and
protocol test suites resolve the exact canonical classes and test vectors.
"""

from __future__ import annotations

from tokenpak.core.validator import (
    INVALID_PACK_BAD_BLOCK_TYPE,
    INVALID_PACK_BAD_VERSION,
    INVALID_PACK_DUPLICATE_BLOCK_IDS,
    INVALID_PACK_MISSING_HEADER,
    INVALID_PACK_NO_BLOCKS,
    VALID_PACK_MINIMAL,
    TokenPakValidator,
    ValidationIssue,
    ValidationResult,
)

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
