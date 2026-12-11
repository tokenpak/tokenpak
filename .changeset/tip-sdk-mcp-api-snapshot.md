---
"tokenpak": minor
---

Add TIP Control-Plane Python SDK (`TokenPakClient`, `AsyncTokenPakClient`, `wrap_anthropic`, `wrap_openai`, typed HTTP 402 `SpendGuardBlockedError` / `SessionRerouteError`, `tip_directive`), proxy read endpoints (`GET /v1/cache-audit`, `GET /v1/paks/handoffs`), Companion MCP tools (`check_reroute`, `cache_audit`, `resolve_ctx`, and `load_pak` reroute Handoff Pak resume), formal TIP-1.x control-plane wire contracts (`tokenpak.tip.control_plane_contract`), `reroute=skip` directive registration, and TypeScript `TokenPakControlClient` parity.
