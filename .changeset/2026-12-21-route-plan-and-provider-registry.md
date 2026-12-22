---
---

Added immutable `RoutePlan` with executable `Transform` sets, unified `ProviderRegistry`, post-transform final outbound DLP, and read-only session cache-window / connection-class execution receipts (PR-1.1a; TokenPakGuard preflight path unchanged — post-transform guard admission ships separately in PR-1.1b).

- Reconciles Linux public API snapshot (`tokenpak/_snapshots/public-api.json`: `5,868 -> 5,890`, `+22` additive symbols, `0` removals):
  - `tokenpak.core.route_plan` (14)
  - `tokenpak.core.provider_contracts` (5)
  - `tokenpak.proxy.route_policy` (2: `ROUTE_DEFAULT`, `build_route_plan`)
  - `tokenpak.proxy.custom_providers` (1: `build_provider_registry`)
- Compatibility: deprecated helper `tokenpak.proxy.route_policy.is_compaction_enabled()` now returns `False` for all routes because live HTTP request compaction is disabled; `ROUTE_POLICIES` no longer exports dead `ROUTE_SDK` / `ROUTE_OPENCLAW` map entries or removed dead policy keys (`compaction`, `headers`, `stable_cache_stamps`, `cache_cap`) (callers using `get_policy(ROUTE_SDK)` and `get_policy(ROUTE_OPENCLAW)` remain supported via explicit compatibility views).
