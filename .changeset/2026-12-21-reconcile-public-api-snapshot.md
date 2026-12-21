---
---

Release-gate: reconcile Linux public API snapshot (`tokenpak/_snapshots/public-api.json`) for additive `v1.38.0` surfaces landed on `main` since `v1.37.0` (`#873`, `#874`, `#877`, `#894`, `#895`, `#900`, `#901`, `#908`).

- Preserves all 5,242 previously recorded public symbols (**0 removals**).
- Adds 578 additive public symbols (total: 5,820 symbols):
  - `tokenpak.protocol.*` (253) and `tokenpak.tip.*` deprecated compatibility aliases (80)
  - `tokenpak.proxy.tokenpak_guard.*` (158) and `tokenpak.proxy.spend_guard.*` compatibility shim re-exports (16)
  - `tokenpak.harnesses` public adapter SPI (34)
  - `tokenpak.proxy.config` (17: 15 `TOKENPAK_GUARD_*` constants plus `detect_inactive_gateway_mirrors` and `env_provider_upstream_overrides`)
  - `tokenpak.cli.commands.protocol` (11) and `tokenpak.cli.commands.tip` compatibility re-exports (6)
  - `tokenpak.proxy.headers` (2: `ANTHROPIC_ALLOWED_HEADER_PREFIXES`, `filter_anthropic_headers`)
  - `tokenpak.proxy.route_policy` (1: `is_byte_exact_request`)
- Adds explicit `__all__` boundaries to internal plumbing modules (`tokenpak.core.atomic_config_io`, `tokenpak.core.config_ownership`, `tokenpak.core.managed_sections`, `tokenpak.core.harness`) and `tokenpak.proxy.websocket`, and keeps `tokenpak.proxy.route_policy._is_anthropic_oauth_headers` private so internal helpers are not prematurely frozen in the public API contract.
