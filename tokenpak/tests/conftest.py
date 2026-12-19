# SPDX-License-Identifier: Apache-2.0
"""Give this test tree the isolation of ``tests/``, also when it runs alone.

The import has the effect: a home folder for the tests, no ``TOKENPAK_``
settings of the user, and no connection to a proxy that the user runs.
"""

from tests.conftest import _isolate_config_cache, _isolate_user_home  # noqa: F401
