"""Compatibility alias for the proxy metrics implementation in telemetry."""

import sys as _sys

from tokenpak.telemetry import _proxy_stats

# Both paths must share module attributes, including mutable collector state.
_sys.modules[__name__] = _proxy_stats
