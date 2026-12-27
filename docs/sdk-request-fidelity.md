# SDK request fidelity

A newly initialized profile written by `tokenpak setup`, `tokenpak init`,
`tokenpak config init` or `tokenpak home init` records a versioned config marker
(`features.sdk_policy_version: 2`) alongside both independent SDK controls set
to off. Change either one independently and restart the proxy to load the saved
settings.

| Setting (or nested `sdk.*` alias) | Environment override | Effect when enabled | Execution receipt |
| --- | --- | --- | --- |
| `features.sdk_tool_ordering` / `sdk.tool_ordering` | `TOKENPAK_SDK_TOOL_ORDERING` | Order tool definitions by name, including OpenAI function names | `tool_schema_normalize` |
| `features.sdk_cache_markers` / `sdk.cache_markers` | `TOKENPAK_SDK_CACHE_MARKERS` | Add cache markers to the last system text block and last tool on Anthropic Messages requests | `cache_markers` |
| `features.sdk_policy_version` / `sdk.policy_version` | — | Versioned profile marker (`2` defaults both SDK transforms off) | — |

Use `tokenpak config set features.sdk_tool_ordering true` to enable ordering
alone on a fresh profile. Use `false` to turn it off. Tool definitions move
as complete JSON values. Missing or duplicate names and tool-level cache
markers leave the order unchanged.

## Conflict-safe cache marker rule

Even when `sdk.cache_markers` is active (on either a legacy unmigrated profile
or an explicitly opted-in profile), TokenPak **never** injects `cache_control`
markers into a request that already contains any caller-supplied `cache_control`
marker (in `system`, `tools`, `messages`, or nested blocks). When no caller
markers are present, a plain system string becomes a single marked text block
and marker duration follows `TOKENPAK_CACHE_TTL`. Cache writes can affect
provider costs.

## Wire-byte fidelity and receipts

When both SDK transforms are disabled, outbound wire bytes preserve the caller's
JSON structure, whitespace, key order, numeric formatting, and escapes without
unintended re-serialization. The execution receipt lists applied transform names
and counts (`applied_transforms`, `applied_transform_counts()`) only when bytes
change and never stores raw payload content. Guard, privacy checks, explicit control directives and separately
enabled features still apply. These options cannot override byte preservation
for Claude Code, subscription credentials (Anthropic or Codex OAuth), or
transparent mode.

## Existing profiles and stateless/zero-config behavior

Canonical `features.sdk_*` settings take precedence over nested `sdk.*` aliases
when both are present. Any explicit invalid `sdk_policy_version` (such as a
float or non-integer string) fails closed rather than falling back to legacy
defaults. An older profile without `features.sdk_policy_version: 2` and without explicit
SDK settings retains its previous normalization behavior (subject to the
conflict-safe marker rule above) and surfaces a clear legacy profile notice in
status/diagnostics. Reconfiguring it with setup preserves its explicit SDK
settings, version marker, and any earlier `features.stable_cache_control_auto`
choice. An explicit legacy cache choice still applies unless overridden. The SDK
environment override takes precedence over the legacy environment override.
Explicit environment values take precedence over saved choices. A preset alone
does not enable these options on a new profile.

To adopt the new policy on an existing profile, set `features.sdk_policy_version`
to `2` or set both SDK choices explicitly. When just one SDK choice is present,
the other defaults off unless there is an explicit legacy cache choice. A
stateless / zero-config process with no config file stays on the compatibility
path until a versioned profile or explicit `TOKENPAK_SDK_*` environment override
is supplied. Any future migration cutoff removing the legacy default fallback
will be announced separately and scheduled away from `2027-01-12` to avoid
cost-attribution overlap with the dated pricing change.
