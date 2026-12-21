# SPDX-License-Identifier: Apache-2.0
"""Real-client qualification harness for per-launch opt-in (P0).

All tests under this package skip cleanly unless ``TOKENPAK_REALCLIENT=1`` is
set in the environment, keeping standard CI fast and offline.
"""
