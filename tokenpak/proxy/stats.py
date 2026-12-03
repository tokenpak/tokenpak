"""Compatibility alias for the proxy metrics implementation in telemetry."""

import sys as _sys
from typing import TYPE_CHECKING

from tokenpak.telemetry import _proxy_stats

if TYPE_CHECKING:
    from tokenpak.telemetry._proxy_stats import MAX_LOG_BYTES as MAX_LOG_BYTES
    from tokenpak.telemetry._proxy_stats import ROLLING_WINDOW as ROLLING_WINDOW
    from tokenpak.telemetry._proxy_stats import STATS as STATS
    from tokenpak.telemetry._proxy_stats import CompressionStats as CompressionStats
    from tokenpak.telemetry._proxy_stats import StatsCollector as StatsCollector
    from tokenpak.telemetry._proxy_stats import StatsSnapshot as StatsSnapshot
    from tokenpak.telemetry._proxy_stats import __all__ as __all__
    from tokenpak.telemetry._proxy_stats import build_health_response as build_health_response
    from tokenpak.telemetry._proxy_stats import build_stats_response as build_stats_response
    from tokenpak.telemetry._proxy_stats import default_log_path as default_log_path
    from tokenpak.telemetry._proxy_stats import get_compression_stats as get_compression_stats
    from tokenpak.telemetry._proxy_stats import get_stats_collector as get_stats_collector
    from tokenpak.telemetry._proxy_stats import reset_singleton as reset_singleton
    from tokenpak.telemetry._proxy_stats import reset_stats_collector as reset_stats_collector
    from tokenpak.telemetry._proxy_stats import to_text as to_text

# Both paths must share module attributes, including mutable collector state.
_sys.modules[__name__] = _proxy_stats
