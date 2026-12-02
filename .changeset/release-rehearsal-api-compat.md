---
---

Restore the public API snapshot gate by preserving the existing `tokenpak.status.worker.valid_session` import. Declare explicit Python exports for the affected modules so Windows companion entry points and internal proxy and status helpers do not become public API.
