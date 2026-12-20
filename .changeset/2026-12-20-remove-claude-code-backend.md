---
---

Remove `execute_via_claude_code` from `tokenpak.sdk.openclaw`. It started a
local `claude` program for a request with the header
`X-TokenPak-Backend: claude-code`. This backend was announced for removal in
1.36.1. The proxy answers HTTP 410 to the header.
