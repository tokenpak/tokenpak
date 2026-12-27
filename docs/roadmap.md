# TokenPak Roadmap

This roadmap separates released capabilities from proposals. It is for developers
using TokenPak locally with coding agents or model APIs. Proposals are not release
commitments and have no scheduled version or delivery date.

## Latest published release: v1.38.0

As checked on December 27, 2026, [v1.38.0](https://github.com/tokenpak/tokenpak/releases/tag/v1.38.0)
is the latest published GitHub release and PyPI version (see the
[v1.38.0 changelog entry](https://github.com/tokenpak/tokenpak/blob/main/CHANGELOG.md#1380--2026-12-24)
and [release log](release-log/v1.38.0.md)). Git tags and changelog entries on
`main` do not by themselves establish package publication. Check the
[release history](https://github.com/tokenpak/tokenpak/releases) before upgrading.

## Released capabilities

These replace the old v0.2.0 and v1.0.0 delivery checklists. See the
[changelog](https://github.com/tokenpak/tokenpak/blob/main/CHANGELOG.md) for changes and limitations by version.

- [x] Local HTTP proxy, deterministic compression tools, deduplication, and
  context indexing and retrieval tools.
- [x] Anthropic and OpenAI-compatible provider routing; streaming SSE passthrough.
  This does not promise equal support for every provider or streaming compression
  on every request path.
- [x] Local usage and cost records, telemetry, and a local dashboard. These are
  distinct from a hosted cloud dashboard or shared team workspace.
- [x] Session spend, burn, runway, and forecasts with explicit unavailable states;
  TokenPakGuard controls and approval/audit records. Forecasts are estimates.
- [x] Claude Code and Codex companion surfaces and CLI diagnostics.
- [x] Docker build support and local service deployment. Self-hosting is available;
  managed hosting, enterprise support, and SLA guarantees are separate proposals.
- [x] Automated tests and release checks. Their presence is not a guarantee of
  defect-free behavior or an indefinitely frozen API.

### WebSocket implementation and runtime scope

The changelog records a `/ws` endpoint in v0.5.0, and the released v1.37.1 tree
contains the [WebSocket handler](https://github.com/tokenpak/tokenpak/blob/v1.37.1/tokenpak/proxy/websocket.py)
and tests. It accepts JSON requests, forwards to Anthropic, and returns SSE chunks
as WebSocket text frames on a separate listener (default port 8767).

The module exposes `start_ws_server`, but the current proxy startup path does not
call it. WebSocket implementation is therefore shipped, while automatic listener
startup and general client/provider compatibility are not claimed here. Do not
assume that starting the HTTP proxy also enables `/ws`.

## Proposals and unverified delivery scope

The following ideas from the earlier roadmap are not commitments or claims that
the complete feature is released. Existing modules, configuration options, or
limited integrations do not establish the broader capability described here.

- Measured compression performance improvements; no promised 10x speedup.
- A supported custom-compressor plugin system.
- OpenTelemetry export and a supported Prometheus exporter integration.
- General batch processing and broader provider compatibility, including Google
  and Mistral.
- Cross-project cost reporting beyond the existing local usage records.
- Hosted dashboards, managed proxy service, shared workspaces, role-based access
  control, and centralized API key management.
- Team-wide audit reporting beyond the existing TokenPakGuard audit records.
- Slack/Discord integrations, SSO/SAML, and custom enterprise integrations.
- Compliance documentation for SOC2 or HIPAA, dedicated support, and SLA guarantees.
- GraphQL, gRPC compression, browser and VS Code extensions, and a Kubernetes operator.

These proposals are separate from the current focus on trustworthy session cost
accounting, TokenPakGuard, and forecast quality. OSS provides information and guard
controls; Pro route comparisons and recommendations are a separate product scope.
Automatic rerouting is not a released-feature promise.

## P0 trust in the development lane

**First deliverable — offline diagnosis and repair for existing installations.**
Start with a read-only inventory of client changes and retained records.
Preserve user edits, permissions and custom gateways. Preview and confirm
repairs before changing anything. Keep a needed proxy running until every
dependent client has a verified route.

| Implementation order | Scope | Exit condition |
| --- | --- | --- |
| 1. Protect installed clients | Permission and custom-gateway preservation, offline client diagnosis and repair, historical data inventory and scoped disposal, and release/documentation checks | A separately tested repair entry point makes no external requests. Unknown ownership leaves files untouched. |
| 2. Qualify live behavior | Request fidelity and provider path forwarding, accurate document sizing, authorization withdrawal and hold scoping across agents, prompt privacy/retention, and duplicate-execution protection | Each enabled path preserves native behavior and current authority, enforces data boundaries and reconciles uncertain operations before retry. |
| 3. Verify the package and proposed pilot | Artifact and documentation verification and evidence across all six areas | Verified artifacts and real client tests precede a separate opt-in pilot decision. Wider recruitment waits for pilot evidence. |

This development lane tracks **14 P0 trust cards** across six areas
(installation and removal, request fidelity, authorization accuracy, privacy,
duplicate execution, and release consistency). Detailed internal planning docs
and audit evidence remain local rather than linked from public documentation.
No release date, pilot, or publication is authorized by this placement.

## Feature requests

Open an issue on GitHub with the `feature-request` label. Include the workflow you
need and the limitation you encounter today.

Model hosting, fine-tuning, and prompt engineering remain outside this roadmap.

## Releases and versioning

Use published releases for availability; the earlier monthly and quarterly dates
are not delivery guarantees. We follow [Semantic Versioning](https://semver.org/):

- MAJOR: Breaking API changes.
- MINOR: Backward-compatible features.
- PATCH: Backward-compatible fixes.

See [CONTRIBUTING.md](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md) to get involved in development.
