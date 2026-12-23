---
---

Release-gate: record the public names that landed on `main` after the last API snapshot (`tokenpak/_snapshots/public-api.json`: `5,890 -> 5,943`). No name of v1.37.0 is missing; there are 707 more names than in that release.

- Adds 61 names:
  - `tokenpak.protocol.pak_mappings` (12): mappings between the Pak formats (`#906`)
  - `tokenpak.services.optimization.contract_builder` (1): `build_protocol_contract` (`#906`)
  - `tokenpak.context` and `tokenpak.context.bridge` (5 each): `HandoffMailbox`, `ReceiverBinding`, `resolve_receiver_binding`, `workspace_digest`, `workspace_mailbox_id` (`#913`)
  - `tokenpak.proxy.tokenpak_guard` (3) and its `orchestrator` (5): `prepare_inbound`, `resolve_cross_model_hold`, `admit_final`, `InboundGuardContext`, `InboundGuardResult`, and the same 8 through the deprecated `tokenpak.proxy.spend_guard` aliases (`#915`)
  - `tokenpak.validator` (9): the restored Pak validator with its result types and sample packs (`#921`)
  - `tokenpak.proxy.held_route` (10) and `HELD_ROUTE` in `tokenpak.proxy.tokenpak_guard.pending` and its `spend_guard` alias (2): a held request goes only to the address it was held for
  - `tokenpak.proxy.safe_log` (1): `log_safely`, a log handler that fails does not change the answer
- Takes out 2 helpers that no release contained: `merged_guard_config_section` and `resolve_guard_env`, each in `policy` and `serving_basis` of `tokenpak.proxy.tokenpak_guard` and of the `spend_guard` aliases (8 entries). `canonical_workspace_path` (`#913`) stays out for the same reason. Imports by name from these modules still work; `canonical_workspace_path` is in `tokenpak.context.bridge`.
- Six names that 1.37.1 listed are not in the list here. `COMPILATION_MODE`, `credential_vendor_mismatch`, `filter_anthropic_headers`, `has_duplicate_auth_headers` and `is_byte_exact_request` in `tokenpak.proxy.websocket` are imports of that module, which now has an `__all__` (`#907`); importing them by name still works. `is_anthropic_oauth_headers` in `tokenpak.proxy.route_policy` is now private there (`#907`); use `tokenpak.proxy.url_credentials.is_anthropic_oauth_headers`.
