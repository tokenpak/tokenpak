---
---

Release-gate: public API snapshot update for v1.32.0.

The snapshot preserves all 4,935 symbols recorded on the preparation base and
adds `tokenpak.proxy.cache_invalidator.DEFAULT_CACHE_MAX_BYTES`, the default
byte limit for the request signature cache. It preserves all 4,925 symbols
recorded at v1.31.1. The other ten additions since that release are the four
home-migration outcome constants and six core token-counting and cache helpers
already recorded by their changesets. No public symbol is removed or renamed.
