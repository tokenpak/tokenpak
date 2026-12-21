---
---

Added signed `tokenpak.local.handoff.v2` envelopes, local Ed25519 signing and receiver trust store, and recipient-scoped `ContextBridge` / `ctx_scoped_blobs` storage (PR-2b.1).

- Reconciles Linux public API snapshot (`tokenpak/_snapshots/public-api.json`: `5,820 -> 5,868`, `+48` additive symbols, `0` removals):
  - `tokenpak.protocol.handoff_v2` (8), `tokenpak.protocol.signer` (6), `tokenpak.protocol` (14), `tokenpak.tip` deprecated compatibility aliases (14)
  - `tokenpak.context.bridge` (3) and `tokenpak.context` (3)
