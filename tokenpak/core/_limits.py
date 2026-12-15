# SPDX-License-Identifier: Apache-2.0
"""Shared limits for prompt builders and their JSON representations."""


def check_count(value: int, field: str) -> None:
    """Reject fractional counts and values that cannot round-trip through JS."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
        raise ValueError(f"{field} must be a non-negative safe integer.")


def check_text(value: str, field: str) -> None:
    """Give callers the field name before the text reaches JSON or a tokenizer."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    if not value.isascii():
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{field} must be valid UTF-8.") from exc


def check_fraction(value: float, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f"{field} must be a number between 0 and 1.")
