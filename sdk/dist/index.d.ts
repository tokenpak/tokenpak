/**
 * TokenPak — TypeScript SDK for the local TokenPak TIP Control Plane (`http://127.0.0.1:8766`)
 * plus legacy HTTP compression/cache/block/telemetry service clients.
 *
 * @packageDocumentation
 *
 * @example
 * ```typescript
 * import { TokenPakControlClient, tipDirective } from 'tokenpak';
 *
 * const tp = new TokenPakControlClient({ sessionId: 'auth-refactor' });
 * const decision = await tp.reroute({
 *   model: 'claude-sonnet-4-6',
 *   messages: [{ role: 'user', content: 'Switch to Kubernetes ingress debugging' }],
 * });
 * console.log(decision.action, decision.savings_usd);
 * ```
 */
export { DEFAULT_PROXY_URL, TokenPakControlClient, SpendGuardBlockedError, SessionRerouteError, parseControlPlaneError, parseRerouteHeaders, tipDirective, prependTipDirective, } from './ControlClient';
export type { ControlClientConfig, ChatMessage, ForecastRequest, RerouteRequest, SessionEconomicsRequest, CacheAuditOptions, HandoffListOptions, RerouteHeaderSummary, TipDirectiveOptions, SpendGuardErrorDetails, SessionRerouteErrorDetails, } from './ControlClient';
export { CompressionEngine } from './CompressionEngine';
export { CacheManager } from './CacheManager';
export { BlockRegistry } from './BlockRegistry';
export { TelemetryCollector } from './TelemetryCollector';
export { TokenPakHttpClient } from './client';
export type { TokenPakConfig, CompressOptions, CompressResult, ConversationMessage, ConversationCompressOptions, ConversationCompressResult, CompressionStrategy, CacheEntry, CacheStats, Block, BlockRegistryStats, TelemetryEvent, TelemetryStats, HealthStatus, } from './types';
export { TokenPakError, TokenPakConnectionError, TokenPakTimeoutError, } from './types';
/** Package version */
export declare const VERSION = "1.0.0";
//# sourceMappingURL=index.d.ts.map