/**
 * TokenPak TPK Control-Plane TypeScript Client.
 *
 * Targets the live local TokenPak proxy (default: http://127.0.0.1:8766):
 *   - POST /v1/messages/forecast           (calibrated spend & latency bands)
 *   - POST /v1/messages/reroute            (continue-vs-cold-start + Handoff Pak)
 *   - POST /v1/messages/session-economics  (deterministic session runway)
 *   - POST /v1/messages/count_tokens       (local token count)
 *   - GET  /v1/cache-audit                 (prompt-cache hit rate & invalidation forensics)
 *   - GET  /v1/paks/handoffs               (saved Handoff Paks)
 *   - GET  /health, /status, /stats, /savings
 *
 * Also exports typed HTTP 402 control-plane errors (SpendGuardBlockedError,
 * SessionRerouteError), X-TokenPak-Reroute* header parsing, and inline
 * directive formatting helpers.
 */
import { HealthStatus, TokenPakError } from './types';
export declare const DEFAULT_PROXY_URL = "http://127.0.0.1:8766";
export interface ControlClientConfig {
    /** Base URL of the local TokenPak proxy (default: http://127.0.0.1:8766). */
    baseUrl?: string;
    /** Request timeout in milliseconds (default: 10000). */
    timeout?: number;
    /** Optional Bearer token for proxy authentication. */
    authToken?: string;
    /** Optional default X-TokenPak-Session header value. */
    sessionId?: string;
    /** Optional default X-TokenPak-Agent header value. */
    agentId?: string;
    /** Additional HTTP headers to include on every request. */
    headers?: Record<string, string>;
}
export interface ChatMessage {
    role: string;
    content: unknown;
}
export interface ForecastRequest {
    model: string;
    messages: ChatMessage[];
    system?: unknown;
    tools?: unknown[];
    maxTokens?: number;
    sessionId?: string;
    extra?: Record<string, unknown>;
}
export interface RerouteRequest {
    model: string;
    messages: ChatMessage[];
    system?: unknown;
    tools?: unknown[];
    sessionId?: string;
    horizonTurns?: number;
    emitHandoffPak?: boolean;
    cacheWarmth?: 'warm' | 'expired' | 'cold';
    extra?: Record<string, unknown>;
}
export interface SessionEconomicsRequest {
    sessionId?: string;
}
export interface CacheAuditOptions {
    hours?: number | null;
    model?: string;
    sessionId?: string;
}
export interface HandoffListOptions {
    limit?: number;
    sessionId?: string;
}
export interface RerouteHeaderSummary {
    action: string;
    savingsUsd: number | null;
    savingsPct: number | null;
    cacheState: string | null;
    topicDrift: string | null;
    handoffPakPath: string | null;
}
export interface TipDirectiveOptions {
    allow?: 'once' | '15m' | 'session';
    bypass?: boolean;
    maxCostUsd?: number;
    maxTokens?: number;
    estimate?: boolean;
    cancel?: boolean;
    reroute?: 'skip' | 'on';
    reason?: string;
}
export interface SpendGuardErrorDetails {
    errorType: string;
    reason: string;
    thresholdHit?: string | null;
    projectedInputTokens?: number | null;
    projectedOutputTokens?: number | null;
    projectedCostUsd?: number | null;
    pendingId?: string | null;
    approvalPrompt?: string | null;
    retryable: boolean;
    raw?: unknown;
}
export declare class SpendGuardBlockedError extends TokenPakError {
    readonly errorType: string;
    readonly reason: string;
    readonly thresholdHit: string | null;
    readonly projectedInputTokens: number | null;
    readonly projectedOutputTokens: number | null;
    readonly projectedCostUsd: number | null;
    readonly pendingId: string | null;
    readonly approvalPrompt: string | null;
    /**
     * Whether the same request can still pass: after an answer of the user (`approvalPrompt`),
     * or when it is sent again later. It does not allow a program to send it again by itself
     * after HTTP 402. If it is false, the same submission cannot simply be repeated: the
     * message names what must change first. A request that is still held can be answered on
     * its own route (model, provider and endpoint).
     */
    readonly retryable: boolean;
    constructor(message: string, details: SpendGuardErrorDetails);
    get isHardStop(): boolean;
}
export interface SessionRerouteErrorDetails {
    action: string;
    cacheState: string;
    continueHorizonUsd: number;
    coldStartHorizonUsd: number;
    savingsUsd: number;
    savingsPct: number;
    breakEvenTurns?: number | null;
    tokensShed: number;
    topicDrift?: Record<string, unknown>;
    reasons: string[];
    handoffPakPath?: string | null;
    seedPrompt?: string | null;
    /** Empty: no directive skips this pause. */
    bypassDirective: string;
    /** Default: true. */
    wireRetryable?: boolean;
    raw?: unknown;
}
export declare class SessionRerouteError extends TokenPakError {
    readonly errorType = "tokenpak_reroute_recommended";
    readonly action: string;
    readonly cacheState: string;
    readonly continueHorizonUsd: number;
    readonly coldStartHorizonUsd: number;
    readonly savingsUsd: number;
    readonly savingsPct: number;
    readonly breakEvenTurns: number | null;
    readonly tokensShed: number;
    readonly topicDrift: Record<string, unknown>;
    readonly reasons: string[];
    readonly handoffPakPath: string | null;
    readonly seedPrompt: string | null;
    /**
     * Empty: no directive skips this pause, as in a sub-agent. The message names what works.
     * The proxy sends null for it, and `cause` (the body of the answer) keeps that.
     */
    readonly bypassDirective: string;
    /** Always true until a major version, also for a sub-agent. Read `wireRetryable` instead. */
    readonly retryable = true;
    /** What the proxy says: false if the same request cannot pass, as in a sub-agent. */
    readonly wireRetryable: boolean;
    constructor(message: string, details: SessionRerouteErrorDetails);
}
/**
 * Translate a TokenPak HTTP 402 or 503 JSON body into a typed SpendGuardBlockedError
 * or SessionRerouteError, or return null if the payload is not an error of TokenPak.
 */
export declare function parseControlPlaneError(statusCode: number | undefined, body: unknown): SpendGuardBlockedError | SessionRerouteError | null;
/**
 * Parse ``X-TokenPak-Reroute*`` headers from a proxy response.
 */
export declare function parseRerouteHeaders(headers: Record<string, string | string[] | undefined>): RerouteHeaderSummary | null;
/**
 * Format an inline directive prefix.
 *
 * It writes the earlier form ``[TIP: ...]``. Each proxy version reads it, but one
 * before 1.38 would send ``[TPK: ...]`` to the model and apply none of its limits.
 */
export declare function tipDirective(options: TipDirectiveOptions): string;
/**
 * Prepend a directive of {@link tipDirective} to a user prompt string.
 */
export declare function prependTipDirective(text: string, options: TipDirectiveOptions): string;
export declare class TokenPakControlClient {
    private readonly http;
    private readonly timeoutMs;
    readonly baseUrl: string;
    readonly sessionId?: string;
    readonly agentId?: string;
    constructor(config?: ControlClientConfig);
    private wrapError;
    private get;
    private post;
    health(deep?: boolean): Promise<HealthStatus>;
    status(): Promise<Record<string, unknown>>;
    stats(): Promise<Record<string, unknown>>;
    savings(): Promise<Record<string, unknown>>;
    forecast(req: ForecastRequest): Promise<Record<string, unknown>>;
    reroute(req: RerouteRequest): Promise<Record<string, unknown>>;
    sessionEconomics(req?: SessionEconomicsRequest): Promise<Record<string, unknown>>;
    countTokens(req: {
        model: string;
        messages: ChatMessage[];
        system?: unknown;
        tools?: unknown[];
    }): Promise<Record<string, unknown>>;
    cacheAudit(options?: CacheAuditOptions): Promise<Record<string, unknown>>;
    handoffs(options?: HandoffListOptions): Promise<Record<string, unknown>>;
}
//# sourceMappingURL=ControlClient.d.ts.map