# SPDX-License-Identifier: Apache-2.0
"""Compatibility alias for token counting utilities in core."""

import sys as _sys
from typing import TYPE_CHECKING

from tokenpak.core import tokens as _tokens

if TYPE_CHECKING:
    from tokenpak.core.tokens import CacheStats as CacheStats
    from tokenpak.core.tokens import __all__ as __all__
    from tokenpak.core.tokens import cache_info as cache_info
    from tokenpak.core.tokens import clear_cache as clear_cache
    from tokenpak.core.tokens import count_tokens as count_tokens
    from tokenpak.core.tokens import count_tokens_uncached as count_tokens_uncached
    from tokenpak.core.tokens import estimate_tokens as estimate_tokens
    from tokenpak.core.tokens import tokenizer_name as tokenizer_name
    from tokenpak.core.tokens import truncate_to_tokens as truncate_to_tokens

# Both paths must share module attributes, including mutable tokenizer state.
_sys.modules[__name__] = _tokens
