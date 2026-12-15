---
"tokenpak": minor
---

Build a coding prompt from explicit files or piped input with `python -m tokenpak.sdk`. Required code and tests must fit. The JSON report explains the selected blocks and estimated tokens. `RecipeSDK.apply_builtin` loads one packaged rule by name. The compiler, provider clients, handoffs and framework adapters now share more consistent limits and explicit failure behavior.

The SDK example functions in the snapshot replace four unsuccessful imports. Five test-module entries leave the snapshot because tests are excluded from the distribution. No working client import is removed. `MAX_REROUTE_TURNS` exposes the shared 1,000-turn limit for local session estimates.

The TypeScript pack builder adds rendered prompt limits, content budget receipts and quality-aware selection in semantic mode. The two JavaScript packages remain source-only.
