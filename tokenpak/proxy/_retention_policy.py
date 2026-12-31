# SPDX-License-Identifier: Apache-2.0
"""Proxy-layer facade for retention and redaction policy inspection."""

from __future__ import annotations

__all__: list[str] = []

from tokenpak.core import _dlp_mode
from tokenpak.security import dlp, retention_policy

# Assigned, not only imported: so a type checker lets other modules use these names.
InvalidDLPModeError = _dlp_mode.InvalidDLPModeError
_unread_settings_file = dlp._unread_settings_file
_checked_for_others = retention_policy._checked_for_others
_dlp_mode_error = retention_policy._dlp_mode_error
_high_confidence_scanner = retention_policy._high_confidence_scanner
_holds_credential = retention_policy._holds_credential
_keys_in = retention_policy._keys_in
_redact_export_row = retention_policy._redact_export_row
_redact_export_value = retention_policy._redact_export_value
_secrets_in = retention_policy._secrets_in
build_retention_redaction_policy = retention_policy.build_retention_redaction_policy
check_transfer_allowed = retention_policy.check_transfer_allowed
format_retention_redaction_policy = retention_policy.format_retention_redaction_policy
resolve_configured_guard_db_path = retention_policy.resolve_configured_guard_db_path
