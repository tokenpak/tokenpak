/**
 * TokenPak TIP Control-Plane TypeScript Client.
 *
 * Targets the live local TokenPak proxy (default: http://127.0.0.1:8766):
 *   - POST /v1/messages/forecast           (calibrated spend & latency bands)
 *   - POST /v1/messages/reroute            (continue-vs-cold-start + TIP Handoff Pak)
 *   - POST /v1/messages/session-economics  (deterministic session runway)
 *   - POST /v1/messages/count_tokens       (local token count)
 *   - GET  /v1/cache-audit                 (prompt-cache hit rate & invalidation forensics)
 *   - GET  /v1/paks/handoffs               (saved TIP-1.x Handoff Paks)
 *   - GET  /health, /status, /stats, /savings
 *
 * Also exports typed HTTP 402 control-plane errors (SpendGuardBlockedError,
 * SessionRerouteError), X-TokenPak-Reroute* header parsing, and [TIP: ...]
 * directive formatting helpers.
 */

import { requireCount, transportError } from './client';
import axios, { AxiosInstance } from 'axios';
import { HealthStatus, TokenPakError } from './types';

export const DEFAULT_PROXY_URL = 'http://127.0.0.1:8766';
const DEFAULT_CONTROL_TIMEOUT_MS = 10_000;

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
  /** Simulate 1 to 1000 upcoming turns. */
  horizonTurns?: number;
  maxTokens?: number;
  /** False evaluates without creating a handoff file. */
  emitHandoffPak?: boolean;
  cacheWarmth?: 'warm' | 'expired' | 'cold';
  historyTokens?: number;
  systemTokens?: number;
  drift?: number;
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
  mode?: string;
  breakEvenTurns?: number;
  bypassed?: boolean;
  requestId?: string;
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

export class SpendGuardBlockedError extends TokenPakError {
  readonly errorType: string;
  readonly reason: string;
  readonly thresholdHit: string | null;
  readonly projectedInputTokens: number | null;
  readonly projectedOutputTokens: number | null;
  readonly projectedCostUsd: number | null;
  readonly pendingId: string | null;
  readonly approvalPrompt: string | null;
  readonly retryable: boolean;

  constructor(message: string, details: SpendGuardErrorDetails) {
    super(message, 402, details.raw);
    this.name = 'SpendGuardBlockedError';
    this.errorType = details.errorType;
    this.reason = details.reason;
    this.thresholdHit = details.thresholdHit ?? null;
    this.projectedInputTokens = details.projectedInputTokens ?? null;
    this.projectedOutputTokens = details.projectedOutputTokens ?? null;
    this.projectedCostUsd = details.projectedCostUsd ?? null;
    this.pendingId = details.pendingId ?? null;
    this.approvalPrompt = details.approvalPrompt ?? null;
    this.retryable = details.retryable;
  }

  get isHardStop(): boolean {
    return this.errorType === 'tokenpak_spend_guard_hard_blocked' || !this.retryable;
  }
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
  bypassDirective: string;
  raw?: unknown;
}

export class SessionRerouteError extends TokenPakError {
  readonly errorType = 'tokenpak_reroute_recommended';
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
  readonly bypassDirective: string;
  readonly retryable = true;

  constructor(message: string, details: SessionRerouteErrorDetails) {
    super(message, 402, details.raw);
    this.name = 'SessionRerouteError';
    this.action = details.action;
    this.cacheState = details.cacheState;
    this.continueHorizonUsd = details.continueHorizonUsd;
    this.coldStartHorizonUsd = details.coldStartHorizonUsd;
    this.savingsUsd = details.savingsUsd;
    this.savingsPct = details.savingsPct;
    this.breakEvenTurns = details.breakEvenTurns ?? null;
    this.tokensShed = details.tokensShed;
    this.topicDrift = details.topicDrift ?? {};
    this.reasons = details.reasons;
    this.handoffPakPath = details.handoffPakPath ?? null;
    this.seedPrompt = details.seedPrompt ?? null;
    this.bypassDirective = details.bypassDirective;
  }
}

const guardErrors = new Set([
  'tokenpak_spend_guard_blocked',
  'tokenpak_spend_guard_hard_blocked',
  'tokenpak_spend_guard_unavailable',
  'tokenpak_spend_guard_reservation_blocked',
  'tokenpak_spend_guard_rolling_cap_blocked',
  'tokenpak_spend_guard_pending',
  'tokenpak_spend_guard_reprompt',
]);

function finiteAmount(value: unknown): number | null {
  if (typeof value === 'string' && value.trim() !== '') value = Number(value);
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function tokenCount(value: unknown): number | null {
  const n = finiteAmount(value);
  return n !== null && Number.isSafeInteger(n) && n >= 0 ? n : null;
}

/**
 * Translate a TokenPak HTTP 402 JSON body into a typed SpendGuardBlockedError
 * or SessionRerouteError, or return null if the payload is not a TIP 402 error.
 */
export function parseControlPlaneError(
  statusCode: number | undefined,
  body: unknown
): SpendGuardBlockedError | SessionRerouteError | null {
  if (statusCode !== 402 || !body || typeof body !== 'object') {
    return null;
  }
  const obj = body as Record<string, unknown>;
  const err =
    obj.error && typeof obj.error === 'object'
      ? (obj.error as Record<string, unknown>)
      : obj;
  const errType = String(err.type ?? '');
  const message = String(err.message ?? 'TokenPak control-plane intervention (HTTP 402)');

  if (errType === 'tokenpak_reroute_recommended') {
    const reasons = Array.isArray(err.reasons)
      ? err.reasons.filter((reason): reason is string => typeof reason === 'string')
      : [];
    const topicDrift =
      err.topic_drift && typeof err.topic_drift === 'object' && !Array.isArray(err.topic_drift)
        ? (err.topic_drift as Record<string, unknown>)
        : {};
    return new SessionRerouteError(message, {
      action: String(err.action ?? 'reroute'),
      cacheState: String(err.cache_state ?? 'unknown'),
      continueHorizonUsd: finiteAmount(err.continue_horizon_usd) ?? 0,
      coldStartHorizonUsd: finiteAmount(err.cold_start_horizon_usd) ?? 0,
      savingsUsd: finiteAmount(err.savings_usd) ?? 0,
      savingsPct: finiteAmount(err.savings_pct) ?? 0,
      breakEvenTurns: tokenCount(err.break_even_turns),
      tokensShed: tokenCount(err.tokens_shed) ?? 0,
      topicDrift,
      reasons,
      handoffPakPath:
        typeof err.handoff_pak_path === 'string' ? err.handoff_pak_path : null,
      seedPrompt: typeof err.seed_prompt === 'string' ? err.seed_prompt : null,
      bypassDirective: String(err.bypass_directive ?? '[TIP: reroute=skip]'),
      raw: body,
    });
  }

  if (guardErrors.has(errType)) {
    const hard = errType === 'tokenpak_spend_guard_hard_blocked' ||
      errType === 'tokenpak_spend_guard_rolling_cap_blocked';
    return new SpendGuardBlockedError(message, {
      errorType: errType,
      reason: String(err.reason ?? ''),
      thresholdHit: typeof err.threshold_hit === 'string' ? err.threshold_hit : null,
      projectedInputTokens: tokenCount(err.projected_input_tokens),
      projectedOutputTokens: tokenCount(err.projected_output_tokens),
      projectedCostUsd: finiteAmount(err.projected_cost_usd),
      pendingId: typeof err.pending_id === 'string' ? err.pending_id : null,
      approvalPrompt:
        typeof err.approval_prompt === 'string' ? err.approval_prompt : null,
      retryable: !hard && (err.retryable === undefined || err.retryable === true),
      raw: body,
    });
  }

  return null;
}

/**
 * Parse ``X-TokenPak-Reroute*`` headers from a proxy response.
 */
export function parseRerouteHeaders(
  headers: Record<string, string | string[] | undefined>
): RerouteHeaderSummary | null {
  const lowered: Record<string, string> = {};
  for (const [k, v] of Object.entries(headers)) {
    if (v === undefined) continue;
    lowered[k.toLowerCase()] = Array.isArray(v) ? v[0] ?? '' : String(v);
  }
  const action = lowered['x-tokenpak-reroute']?.trim();
  if (!action) {
    return null;
  }
  const mode = lowered['x-tokenpak-reroute-mode'];
  const turns = tokenCount(lowered['x-tokenpak-reroute-break-even-turns']);
  const bypassed = lowered['x-tokenpak-reroute-bypassed'];
  const requestId = lowered['x-tokenpak-request-id'] || lowered['x-request-id'];
  return {
    action,
    ...(mode ? {mode} : {}),
    ...(turns !== null ? {breakEvenTurns: turns} : {}),
    ...(bypassed ? {bypassed: /^(true|yes|1)$/i.test(bypassed.trim())} : {}),
    ...(requestId ? {requestId} : {}),
    savingsUsd: finiteAmount(lowered['x-tokenpak-reroute-savings-usd']),
    savingsPct: finiteAmount(lowered['x-tokenpak-reroute-savings-pct']),
    cacheState:
      lowered['x-tokenpak-reroute-cache-state'] ??
      lowered['x-tokenpak-reroute-cache'] ??
      null,
    topicDrift:
      lowered['x-tokenpak-reroute-drift'] ??
      lowered['x-tokenpak-reroute-topic-drift'] ??
      null,
    handoffPakPath:
      lowered['x-tokenpak-reroute-handoff-path'] ??
      lowered['x-tokenpak-reroute-handoff-pak'] ??
      null,
  };
}

/**
 * Format a canonical ``[TIP: ...]`` inline directive prefix.
 */
export function tipDirective(options: TipDirectiveOptions): string {
  if (options.allow !== undefined && !['once', '15m', 'session'].includes(options.allow)) {
    throw new RangeError('allow must be once, 15m or session.');
  }
  if (options.reroute !== undefined && !['skip', 'on'].includes(options.reroute)) {
    throw new RangeError('reroute must be skip or on.');
  }
  for (const name of ['bypass', 'estimate', 'cancel'] as const) {
    if (options[name] !== undefined && typeof options[name] !== 'boolean') {
      throw new TypeError(name + ' must be a boolean.');
    }
  }
  if (options.reason !== undefined &&
      (typeof options.reason !== 'string' || /[\ud800-\udfff]/u.test(options.reason))) {
    throw new TypeError('reason must be valid Unicode text.');
  }
  const parts: string[] = [];
  if (options.allow) {
    parts.push(`allow=${options.allow}`);
  }
  if (options.bypass !== undefined) {
    parts.push(options.bypass ? 'bypass=on' : 'bypass=off');
  }
  if (options.maxCostUsd !== undefined) {
    if (!Number.isFinite(options.maxCostUsd) || options.maxCostUsd < 0) {
      throw new RangeError('maxCostUsd must be a finite, non-negative number.');
    }
    parts.push(`max=$${options.maxCostUsd}`);
  }
  if (options.maxTokens !== undefined) {
    if (!Number.isSafeInteger(options.maxTokens) || options.maxTokens < 0) {
      throw new RangeError('maxTokens must be a non-negative safe integer.');
    }
    parts.push(`max=${options.maxTokens}_tokens`);
  }
  if (options.estimate) {
    parts.push('estimate=on');
  }
  if (options.cancel) {
    parts.push('cancel=on');
  }
  if (options.reroute) {
    parts.push(`reroute=${options.reroute}`);
  }
  if (options.reason) {
    const safe = options.reason.replace(/"/g, "'").replace(/\]/g, '').trim();
    parts.push(`reason="${safe}"`);
  }
  if (parts.length === 0) {
    throw new Error('tipDirective() requires at least one directive option.');
  }
  return `[TIP: ${parts.join(' ')}]`;
}

/**
 * Prepend a canonical ``[TIP: ...]`` directive to a user prompt string.
 */
export function prependTipDirective(
  text: string,
  options: TipDirectiveOptions
): string {
  const prefix = tipDirective(options);
  return text ? `${prefix} ${text}` : prefix;
}

function isSameOrigin(requestUrl: string, redirectUrl: string): boolean {
  try {
    return new URL(requestUrl).origin === new URL(redirectUrl).origin;
  } catch {
    return false;
  }
}

export class TokenPakControlClient {
  private readonly http: AxiosInstance;
  private readonly timeoutMs: number;
  readonly baseUrl: string;
  readonly sessionId?: string;
  readonly agentId?: string;

  constructor(config: ControlClientConfig = {}) {
    this.baseUrl = (config.baseUrl ?? DEFAULT_PROXY_URL).replace(/\/+$/, '');
    this.timeoutMs = config.timeout ?? DEFAULT_CONTROL_TIMEOUT_MS;
    requireCount(this.timeoutMs, 'timeout', 1);
    this.sessionId = config.sessionId;
    this.agentId = config.agentId;

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...(config.authToken ? { Authorization: `Bearer ${config.authToken}` } : {}),
      ...(config.sessionId ? { 'X-TokenPak-Session': config.sessionId } : {}),
      ...(config.agentId ? { 'X-TokenPak-Agent': config.agentId } : {}),
      ...config.headers,
    };

    this.http = axios.create({
      adapter: 'http',
      baseURL: this.baseUrl,
      timeout: this.timeoutMs,
      headers,
    });

    // Strip Authorization header on cross-origin redirects.
    this.http.interceptors.request.use((request) => {
      const requestUrl = this.http.getUri(request);
      request.beforeRedirect = (options) => {
        if (!isSameOrigin(requestUrl, options.href)) {
          for (const name of Object.keys(options.headers)) {
            if (name.toLowerCase() === 'authorization') {
              delete options.headers[name];
            }
          }
        }
      };
      return request;
    });
  }

  private wrapError(err: unknown): TokenPakError {
    if (axios.isAxiosError(err) && err.response) {
      const pause = parseControlPlaneError(err.response.status, err.response.data);
      if (pause) return pause;
    }
    return transportError(err, this.baseUrl, this.timeoutMs);
  }

  private async get<T>(
    path: string,
    params?: Record<string, string | number | undefined>
  ): Promise<T> {
    try {
      const cleanParams: Record<string, string | number> = {};
      if (params) {
        for (const [k, v] of Object.entries(params)) {
          if (v !== undefined && v !== '') {
            cleanParams[k] = v;
          }
        }
      }
      const resp = await this.http.get<T>(path, {
        params: Object.keys(cleanParams).length > 0 ? cleanParams : undefined,
      });
      return resp.data;
    } catch (err) {
      throw this.wrapError(err);
    }
  }

  private async post<T>(
    path: string,
    body: Record<string, unknown>,
    sessionId?: string
  ): Promise<T> {
    try {
      const resp = await this.http.post<T>(path, body, {
        // null deliberately removes a default Axios session header for an
        // explicit empty override. Undefined keeps the client's defaults.
        headers: sessionId === undefined
          ? undefined
          : { 'X-TokenPak-Session': sessionId || null },
      });
      return resp.data;
    } catch (err) {
      throw this.wrapError(err);
    }
  }

  async health(deep = false): Promise<HealthStatus> {
    return this.get<HealthStatus>('/health', deep ? { deep: 'true' } : undefined);
  }

  async status(): Promise<Record<string, unknown>> {
    return this.get<Record<string, unknown>>('/status');
  }

  async stats(): Promise<Record<string, unknown>> {
    return this.get<Record<string, unknown>>('/stats');
  }

  async savings(since?: string): Promise<Record<string, unknown>> {
    return this.get<Record<string, unknown>>('/savings', { since });
  }

  async forecast(req: ForecastRequest): Promise<Record<string, unknown>> {
    if (req.maxTokens !== undefined) requireCount(req.maxTokens, 'maxTokens');
    const payload: Record<string, unknown> = {
      ...(req.extra ?? {}),
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
      ...(req.maxTokens !== undefined ? { max_tokens: req.maxTokens } : {}),
    };
    if (req.sessionId !== undefined || this.sessionId !== undefined) delete payload.session_id;
    return this.post<Record<string, unknown>>(
      '/v1/messages/forecast',
      payload,
      req.sessionId
    );
  }

  async reroute(req: RerouteRequest): Promise<Record<string, unknown>> {
    if (req.horizonTurns !== undefined) {
      requireCount(req.horizonTurns, 'horizonTurns', 1);
      if (req.horizonTurns > 1000) throw new RangeError('horizonTurns must be <= 1000.');
    }
    if (req.maxTokens !== undefined) requireCount(req.maxTokens, 'maxTokens');
    if (req.historyTokens !== undefined) requireCount(req.historyTokens, 'historyTokens');
    if (req.systemTokens !== undefined) requireCount(req.systemTokens, 'systemTokens');
    if (req.drift !== undefined && (!Number.isFinite(req.drift) || req.drift < 0 || req.drift > 1)) {
      throw new RangeError('drift must be a number between 0 and 1.');
    }
    if (req.emitHandoffPak !== undefined && typeof req.emitHandoffPak !== 'boolean') {
      throw new TypeError('emitHandoffPak must be a boolean.');
    }
    if (req.cacheWarmth !== undefined && !['warm', 'expired', 'cold'].includes(req.cacheWarmth)) {
      throw new RangeError('cacheWarmth must be warm, expired or cold.');
    }
    const payload: Record<string, unknown> = {
      ...(req.extra ?? {}),
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
      ...(req.maxTokens !== undefined ? { max_tokens: req.maxTokens } : {}),
      ...(req.horizonTurns !== undefined ? { horizon_turns: req.horizonTurns } : {}),
      ...(req.historyTokens !== undefined ? { history_tokens: req.historyTokens } : {}),
      ...(req.systemTokens !== undefined ? { system_tokens: req.systemTokens } : {}),
      ...(req.drift !== undefined ? { drift: req.drift } : {}),
      ...(req.emitHandoffPak !== undefined
        ? { include_handoff: req.emitHandoffPak }
        : {}),
      ...(req.cacheWarmth !== undefined ? { cache_state: req.cacheWarmth } : {}),
    };
    const sid = req.sessionId ?? this.sessionId;
    if (sid) {
      payload.session_id = sid;
    } else if (sid === '') {
      delete payload.session_id;
    }
    return this.post<Record<string, unknown>>(
      '/v1/messages/reroute',
      payload,
      sid
    );
  }

  async sessionEconomics(
    req: SessionEconomicsRequest = {}
  ): Promise<Record<string, unknown>> {
    const sid = req.sessionId ?? this.sessionId;
    const payload: Record<string, unknown> = sid ? { session_id: sid } : {};
    return this.post<Record<string, unknown>>(
      '/v1/messages/session-economics',
      payload,
      sid
    );
  }

  async countTokens(req: {
    model: string;
    messages: ChatMessage[];
    system?: unknown;
    tools?: unknown[];
    sessionId?: string;
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
    };
    return this.post<Record<string, unknown>>('/v1/messages/count_tokens', payload, req.sessionId);
  }

  async cacheAudit(
    options: CacheAuditOptions = {}
  ): Promise<Record<string, unknown>> {
    if (options.hours != null) requireCount(options.hours, 'hours', 1);
    const params: Record<string, string | number | undefined> = {
      hours: options.hours === null ? 'all' : options.hours ?? 24,
      model: options.model,
      session_id: options.sessionId,
    };
    return this.get<Record<string, unknown>>('/v1/cache-audit', params);
  }

  async handoffs(
    options: HandoffListOptions = {}
  ): Promise<Record<string, unknown>> {
    if (options.limit !== undefined) requireCount(options.limit, 'limit', 1);
    return this.get<Record<string, unknown>>('/v1/paks/handoffs', {
      limit: options.limit ?? 20,
      session_id: options.sessionId,
    });
  }
}
