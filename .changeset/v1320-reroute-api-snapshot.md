---
---

Release-gate: public API snapshot update for v1.32.0 TIP Session Reroute additions.

The snapshot preserves all 5,011 symbols recorded on v1.32.0 after #719 and adds
24 new additive public symbols under `tokenpak.proxy.reroute` and
`tokenpak.cli.commands.reroute` introduced by PR #720 (`tokenpak reroute` CLI,
`POST /v1/messages/reroute`, continue-vs-cold-start forecasting, topic-drift
detection, and TIP-1.x Handoff Pak generation). Total symbols: 5,035. No public
symbol is removed or renamed.
