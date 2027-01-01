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

import { Agent as HttpAgent } from 'http';
import { Agent as HttpsAgent } from 'https';
import axios, { AxiosError, AxiosInstance } from 'axios';
import {
  HealthStatus,
  TokenPakConnectionError,
  TokenPakError,
  TokenPakTimeoutError,
} from './types';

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

export interface TpkDirectiveOptions {
  allow?: 'once' | '15m' | 'session';
  bypass?: boolean;
  maxCostUsd?: number;
  maxTokens?: number;
  estimate?: boolean;
  cancel?: boolean;
  reroute?: 'skip' | 'on';
  reason?: string;
}

/** The earlier name of {@link TpkDirectiveOptions}. It is the same type. */
export type TipDirectiveOptions = TpkDirectiveOptions;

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
  /**
   * Whether the same request can still pass: after an answer of the user (`approvalPrompt`),
   * or when it is sent again later. It does not allow a program to send it again by itself
   * after HTTP 402. If it is false, the same submission cannot simply be repeated: the
   * message names what must change first. A request that is still held can be answered on
   * its own route (model, provider and endpoint).
   */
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
  /** Empty: no directive skips this pause. */
  bypassDirective: string;
  /** Default: true. */
  wireRetryable?: boolean;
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
  /**
   * Empty: no directive skips this pause, as in a sub-agent. The message names what works.
   * The proxy sends null for it, and `cause` (the body of the answer) keeps that.
   */
  readonly bypassDirective: string;
  /** Always true until a major version, also for a sub-agent. Read `wireRetryable` instead. */
  readonly retryable = true;
  /** What the proxy says: false if the same request cannot pass, as in a sub-agent. */
  readonly wireRetryable: boolean;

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
    this.wireRetryable = details.wireRetryable ?? true;
  }
}

/** No answer releases these, also when the proxy sends no `retryable`. */
const HARD_STOPS: string[] = [
  'tokenpak_guard_cancel_incomplete',
  'tokenpak_guard_hold_already_settled',
  'tokenpak_spend_guard_hard_blocked',
  'tokenpak_spend_guard_rolling_cap_blocked',
];

/** `_ERROR_TYPES` in tokenpak/protocol/control_plane_contract.py has the same ones. */
const GUARD_ERROR_TYPES: string[] = [
  'tokenpak_guard_cancel_incomplete',
  'tokenpak_guard_evaluator_body_refused',
  'tokenpak_guard_hold_already_settled',
  'tokenpak_guard_replay_route_mismatch',
  'tokenpak_reroute_unavailable',
  'tokenpak_spend_guard_blocked',
  'tokenpak_spend_guard_cancelled',
  'tokenpak_spend_guard_estimate',
  'tokenpak_spend_guard_hard_blocked',
  'tokenpak_spend_guard_pending',
  'tokenpak_spend_guard_reprompt',
  'tokenpak_spend_guard_reservation_blocked',
  'tokenpak_spend_guard_rolling_cap_blocked',
  'tokenpak_spend_guard_unavailable',
];

/**
 * Translate a TokenPak HTTP 402 or 503 JSON body into a typed SpendGuardBlockedError
 * or SessionRerouteError, or return null if the payload is not an error of TokenPak.
 */
export function parseControlPlaneError(
  statusCode: number | undefined,
  body: unknown
): SpendGuardBlockedError | SessionRerouteError | null {
  if ((statusCode !== 402 && statusCode !== 503) || !body || typeof body !== 'object') {
    return null;
  }
  const obj = body as Record<string, unknown>;
  const err =
    obj.error && typeof obj.error === 'object'
      ? (obj.error as Record<string, unknown>)
      : obj;
  const errType = String(err.type ?? '');
  const message = String(err.message ?? 'TokenPak control-plane intervention (HTTP ' + statusCode + ')');

  if (errType === 'tokenpak_reroute_recommended') {
    const reasons = Array.isArray(err.reasons) ? err.reasons.map(String) : [];
    const topicDrift =
      err.topic_drift && typeof err.topic_drift === 'object'
        ? (err.topic_drift as Record<string, unknown>)
        : {};
    const found = new SessionRerouteError(message, {
      action: String(err.action ?? 'reroute'),
      cacheState: String(err.cache_state ?? 'unknown'),
      continueHorizonUsd: Number(err.continue_horizon_usd ?? 0),
      coldStartHorizonUsd: Number(err.cold_start_horizon_usd ?? 0),
      savingsUsd: Number(err.savings_usd ?? 0),
      savingsPct: Number(err.savings_pct ?? 0),
      breakEvenTurns:
        typeof err.break_even_turns === 'number' ? err.break_even_turns : null,
      tokensShed: Number(err.tokens_shed ?? 0),
      topicDrift,
      reasons,
      handoffPakPath:
        typeof err.handoff_pak_path === 'string' ? err.handoff_pak_path : null,
      seedPrompt: typeof err.seed_prompt === 'string' ? err.seed_prompt : null,
      // An explicit null says that no directive works. Only an absent one gets the default.
      bypassDirective:
        err.bypass_directive === undefined
          ? '[TPK: reroute=skip]'
          : String(err.bypass_directive ?? ''),
      wireRetryable: err.retryable === undefined || err.retryable === true,
      raw: body,
    });
    return Object.assign(found, { statusCode });
  }

  if (GUARD_ERROR_TYPES.includes(errType)) {
    const found = new SpendGuardBlockedError(message, {
      errorType: errType,
      reason: String(err.reason ?? ''),
      thresholdHit: typeof err.threshold_hit === 'string' ? err.threshold_hit : null,
      projectedInputTokens:
        typeof err.projected_input_tokens === 'number'
          ? err.projected_input_tokens
          : null,
      projectedOutputTokens:
        typeof err.projected_output_tokens === 'number'
          ? err.projected_output_tokens
          : null,
      projectedCostUsd:
        typeof err.projected_cost_usd === 'number' ? err.projected_cost_usd : null,
      pendingId: typeof err.pending_id === 'string' ? err.pending_id : null,
      approvalPrompt:
        typeof err.approval_prompt === 'string' ? err.approval_prompt : null,
      // Only `true` promises that the request can pass. Some answers do not have the field.
      retryable:
        err.retryable === undefined
          ? !HARD_STOPS.includes(errType)
          : err.retryable === true,
      raw: body,
    });
    return Object.assign(found, { statusCode });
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
  const action = lowered['x-tokenpak-reroute'];
  if (!action) {
    return null;
  }
  const parseNum = (raw: string | undefined): number | null => {
    if (raw === undefined || raw === '') return null;
    const n = Number(raw);
    return Number.isFinite(n) ? n : null;
  };
  return {
    action,
    savingsUsd: parseNum(lowered['x-tokenpak-reroute-savings-usd']),
    savingsPct: parseNum(lowered['x-tokenpak-reroute-savings-pct']),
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
 * Whether a proxy of this version reads ``[TPK: ...]``: from 1.38.0 on, so not 1.38.0.dev1.
 * It is null if the version is not clear.
 */
function readsTpk(version: unknown): boolean | null {
  const found =
    typeof version === 'string'
      ? /^(\d+)\.(\d+)(?:\.(\d+))?(?:\.\d+)*((?:(?:a|b|rc|\.post|\.dev)\d+)*)(?:\+[a-z\d.]+)?$/.exec(version)
      : null;
  if (!found) {
    return null;
  }
  const [major, minor, patch] = found.slice(1, 4).map((part) => Number(part ?? 0));
  if (major === 1 && minor === 38 && patch === 0) {
    return !/^(a|b|rc|\.dev)/.test(found[4]);
  }
  return major > 1 || (major === 1 && minor >= 38);
}

/**
 * A reason that ends neither its quotes, nor the directive, nor the line.
 *
 * The proxy would send the rest of it to the model. The Python client has the same rule.
 */
function reasonText(reason: string): string {
  return reason
    .replace(/[\x00-\x1f\x7f-\x9f\u2028\u2029]/g, ' ')
    .replace(/"/g, "'")
    .replace(/\]/g, '')
    .replace(/^ +| +$/g, '');
}

/**
 * Format an inline directive prefix. `tipDirective` is the earlier name of this function.
 *
 * Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,
 * but one before 1.38 would send ``[TPK: ...]`` to the model and apply none of its limits.
 * {@link TokenPakControlClient.tpkDirective} asks the proxy, and writes ``[TPK: ...]`` if it can.
 */
export function tpkDirective(options: TpkDirectiveOptions): string {
  const parts: string[] = [];
  if (options.allow) {
    parts.push(`allow=${options.allow}`);
  }
  if (options.bypass) {
    parts.push('bypass=on');
  }
  for (const limit of [options.maxCostUsd, options.maxTokens]) {
    if (limit !== undefined && !Number.isFinite(limit)) {
      // The guard would find no request above it.
      throw new Error('A directive requires a finite number as a limit.');
    }
  }
  if (options.maxCostUsd !== undefined) {
    parts.push(`max=$${options.maxCostUsd}`);
  }
  if (options.maxTokens !== undefined) {
    parts.push(`max=${Math.trunc(options.maxTokens)}_tokens`);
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
    parts.push(`reason="${reasonText(options.reason)}"`);
  }
  if (parts.length === 0) {
    throw new Error('A directive requires at least one option.');
  }
  return `[TIP: ${parts.join(' ')}]`;
}

/**
 * Prepend a directive of {@link tpkDirective} to a user prompt string.
 * `prependTipDirective` is the earlier name of this function.
 */
export function prependTpkDirective(
  text: string,
  options: TpkDirectiveOptions
): string {
  const prefix = tpkDirective(options);
  return text ? `${prefix} ${text}` : prefix;
}

/** The earlier name of {@link tpkDirective}. It is the same function. */
export const tipDirective = tpkDirective;

/** The earlier name of {@link prependTpkDirective}. It is the same function. */
export const prependTipDirective = prependTpkDirective;

/** The key that protects saved handoffs, if it is set and the headers in `own` have none. */
function localKey(own: Record<string, string>): Record<string, string> | undefined {
  const key = (process.env.TOKENPAK_PROXY_KEY ?? '').trim();
  const given = Object.keys(own).some((name) => name.toLowerCase() === 'x-tpk-key');
  // A header cannot have each character.
  return !given && /^[\x20-\x7e]+$/.test(key) ? { 'X-TPK-Key': key } : undefined;
}

export class TokenPakControlClient {
  private readonly http: AxiosInstance;
  private readonly timeoutMs: number;
  /** The proxy does not read ``[TPK: ...]``. */
  private earlierProxy = false;
  private readonly ownHeaders: Record<string, string>;
  readonly baseUrl: string;
  readonly sessionId?: string;
  readonly agentId?: string;

  constructor(config: ControlClientConfig = {}) {
    this.baseUrl = (config.baseUrl ?? DEFAULT_PROXY_URL).replace(/\/+$/, '');
    this.timeoutMs = config.timeout ?? DEFAULT_CONTROL_TIMEOUT_MS;
    this.sessionId = config.sessionId;
    this.agentId = config.agentId;
    this.ownHeaders = config.headers ?? {};

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...(config.authToken ? { Authorization: `Bearer ${config.authToken}` } : {}),
      ...(config.sessionId ? { 'X-TokenPak-Session': config.sessionId } : {}),
      ...(config.agentId ? { 'X-TokenPak-Agent': config.agentId } : {}),
      ...config.headers,
    };

    this.http = axios.create({
      // Only the Node HTTP adapter obeys maxRedirects. A redirect is an error:
      // another address must not get the credentials or the message.
      adapter: 'http',
      maxRedirects: 0,
      baseURL: this.baseUrl,
      timeout: this.timeoutMs,
      headers,
    });
  }

  private wrapError(err: unknown): TokenPakError {
    if (axios.isAxiosError(err)) {
      const axiosErr = err as AxiosError;
      const status = axiosErr.response?.status ?? 0;
      if (status >= 300 && status < 400) {
        // Without the cause: it holds the target of the redirect.
        return new TokenPakError(axiosErr.message, status);
      }
      if (axiosErr.code === 'ECONNREFUSED' || axiosErr.code === 'ENOTFOUND') {
        return new TokenPakConnectionError(this.baseUrl, err);
      }
      if (axiosErr.code === 'ECONNABORTED' || axiosErr.message?.includes('timeout')) {
        return new TokenPakTimeoutError(this.timeoutMs);
      }
      const typed402 = parseControlPlaneError(
        axiosErr.response?.status,
        axiosErr.response?.data
      );
      if (typed402) {
        return typed402;
      }
      return new TokenPakError(axiosErr.message, axiosErr.response?.status, err);
    }
    return new TokenPakError(String(err), undefined, err);
  }

  private async get<T>(
    path: string,
    params?: Record<string, string | number | undefined>,
    key?: Record<string, string>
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
        // No HTTP proxy of the environment may see the key. Newer releases of
        // Node.js can put such a proxy into the default agents too.
        ...(key && {
          headers: key,
          proxy: false as const,
          httpAgent: new HttpAgent(),
          httpsAgent: new HttpsAgent(),
        }),
      });
      return resp.data;
    } catch (err) {
      throw this.wrapError(err);
    }
  }

  private async post<T>(
    path: string,
    body: Record<string, unknown>,
    extraHeaders?: Record<string, string>
  ): Promise<T> {
    try {
      const resp = await this.http.post<T>(path, body, {
        headers: extraHeaders,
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

  async savings(): Promise<Record<string, unknown>> {
    return this.get<Record<string, unknown>>('/savings');
  }

  /**
   * Format an inline directive prefix in the form that the proxy reads.
   *
   * It takes the options of the function `tpkDirective` and asks ``GET /health`` for the
   * version of the proxy. From 1.38.0 on it writes ``[TPK: ...]``. For an earlier version, an
   * unclear one or no answer it writes the earlier form, which each version reads, so that no
   * limit is lost.
   *
   * The client remembers only an earlier version. Otherwise it asks each time, because an
   * earlier proxy can take the place of a later one. Call it just before you send the
   * message, and send that to the same proxy.
   *
   * It also asks whether the guard of the proxy is on. If the guard is off, the proxy would
   * send the directive to the model and apply none of its limits, so the promise is rejected
   * with a `TokenPakError`. If the proxy does not say it, the directive comes without an
   * error. `reroute: 'skip'` alone needs no guard.
   */
  async tpkDirective(options: TpkDirectiveOptions): Promise<string> {
    let text = tpkDirective(options);
    if (!this.earlierProxy) {
      let reads: boolean | null = null;
      try {
        const answer: { version?: unknown } | null = await this.health();
        reads = readsTpk(answer?.version);
      } catch {
        // No answer is as unclear as one without a version. The guard can still be off.
      }
      this.earlierProxy = reads === false;
      text = reads ? '[TPK' + text.slice(4) : text;
    }
    // Session Reroute reads `reroute=skip` too, also when the guard is off.
    if (!text.endsWith(': reroute=skip]') && (await this.guardIsOff())) {
      throw new TokenPakError(
        'The guard of this proxy is off (tokenpak_guard.enabled). It would send the ' +
          'directive to the model and apply none of its limits.'
      );
    }
    return text;
  }

  /** False if the proxy does not say it. */
  private async guardIsOff(): Promise<boolean> {
    try {
      // Each version has this address. `/v1/guard/summary` is its name from 1.38 on.
      const summary = await this.get<{ config?: { enabled?: unknown } } | null>(
        '/v1/spend-guard/summary?hours=1'
      );
      return summary?.config?.enabled === false;
    } catch {
      return false;
    }
  }

  async forecast(req: ForecastRequest): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
      ...(req.maxTokens !== undefined ? { max_tokens: req.maxTokens } : {}),
      ...(req.extra ?? {}),
    };
    const sid = req.sessionId ?? this.sessionId;
    return this.post<Record<string, unknown>>(
      '/v1/messages/forecast',
      payload,
      sid ? { 'X-TokenPak-Session': sid } : undefined
    );
  }

  async reroute(req: RerouteRequest): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
      ...(req.horizonTurns !== undefined ? { horizon_turns: req.horizonTurns } : {}),
      ...(req.emitHandoffPak !== undefined
        ? { emit_handoff_pak: req.emitHandoffPak }
        : {}),
      ...(req.cacheWarmth !== undefined ? { cache_warmth: req.cacheWarmth } : {}),
      ...(req.extra ?? {}),
    };
    const sid = req.sessionId ?? this.sessionId;
    if (sid) {
      payload.session_id = sid;
    }
    return this.post<Record<string, unknown>>(
      '/v1/messages/reroute',
      payload,
      sid ? { 'X-TokenPak-Session': sid } : undefined
    );
  }

  async sessionEconomics(
    req: SessionEconomicsRequest = {}
  ): Promise<Record<string, unknown>> {
    const sid = req.sessionId ?? this.sessionId;
    const payload: Record<string, unknown> = sid ? { session_id: sid } : {};
    return this.post<Record<string, unknown>>(
      '/v1/messages/session-economics',
      payload
    );
  }

  async countTokens(req: {
    model: string;
    messages: ChatMessage[];
    system?: unknown;
    tools?: unknown[];
  }): Promise<Record<string, unknown>> {
    const payload: Record<string, unknown> = {
      model: req.model,
      messages: req.messages,
      ...(req.system !== undefined ? { system: req.system } : {}),
      ...(req.tools !== undefined ? { tools: req.tools } : {}),
    };
    return this.post<Record<string, unknown>>('/v1/messages/count_tokens', payload);
  }

  async cacheAudit(
    options: CacheAuditOptions = {}
  ): Promise<Record<string, unknown>> {
    const params: Record<string, string | number | undefined> = {
      hours: options.hours === null ? 'all' : options.hours ?? 24,
      model: options.model,
      session_id: options.sessionId,
    };
    return this.get<Record<string, unknown>>('/v1/cache-audit', params);
  }

  /** If ``TOKENPAK_PROXY_KEY`` is set, this call sends it: the proxy asks for the same key. */
  async handoffs(
    options: HandoffListOptions = {}
  ): Promise<Record<string, unknown>> {
    return this.get<Record<string, unknown>>(
      '/v1/paks/handoffs',
      { limit: options.limit ?? 20, session_id: options.sessionId },
      localKey(this.ownHeaders)
    );
  }
}
