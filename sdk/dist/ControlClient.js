"use strict";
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
var __importDefault = (this && this.__importDefault) || function (mod) {
    return (mod && mod.__esModule) ? mod : { "default": mod };
};
Object.defineProperty(exports, "__esModule", { value: true });
exports.TokenPakControlClient = exports.prependTipDirective = exports.tipDirective = exports.SessionRerouteError = exports.SpendGuardBlockedError = exports.DEFAULT_PROXY_URL = void 0;
exports.parseControlPlaneError = parseControlPlaneError;
exports.parseRerouteHeaders = parseRerouteHeaders;
exports.tpkDirective = tpkDirective;
exports.prependTpkDirective = prependTpkDirective;
const http_1 = require("http");
const https_1 = require("https");
const axios_1 = __importDefault(require("axios"));
const types_1 = require("./types");
exports.DEFAULT_PROXY_URL = 'http://127.0.0.1:8766';
const DEFAULT_CONTROL_TIMEOUT_MS = 10000;
class SpendGuardBlockedError extends types_1.TokenPakError {
    constructor(message, details) {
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
    get isHardStop() {
        return this.errorType === 'tokenpak_spend_guard_hard_blocked' || !this.retryable;
    }
}
exports.SpendGuardBlockedError = SpendGuardBlockedError;
class SessionRerouteError extends types_1.TokenPakError {
    constructor(message, details) {
        super(message, 402, details.raw);
        this.errorType = 'tokenpak_reroute_recommended';
        /** Always true until a major version, also for a sub-agent. Read `wireRetryable` instead. */
        this.retryable = true;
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
exports.SessionRerouteError = SessionRerouteError;
/** No answer releases these, also when the proxy sends no `retryable`. */
const HARD_STOPS = [
    'tokenpak_guard_cancel_incomplete',
    'tokenpak_guard_hold_already_settled',
    'tokenpak_spend_guard_hard_blocked',
    'tokenpak_spend_guard_rolling_cap_blocked',
];
/** `_ERROR_TYPES` in tokenpak/protocol/control_plane_contract.py has the same ones. */
const GUARD_ERROR_TYPES = [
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
function parseControlPlaneError(statusCode, body) {
    if ((statusCode !== 402 && statusCode !== 503) || !body || typeof body !== 'object') {
        return null;
    }
    const obj = body;
    const err = obj.error && typeof obj.error === 'object'
        ? obj.error
        : obj;
    const errType = String(err.type ?? '');
    const message = String(err.message ?? 'TokenPak control-plane intervention (HTTP ' + statusCode + ')');
    if (errType === 'tokenpak_reroute_recommended') {
        const reasons = Array.isArray(err.reasons) ? err.reasons.map(String) : [];
        const topicDrift = err.topic_drift && typeof err.topic_drift === 'object'
            ? err.topic_drift
            : {};
        const found = new SessionRerouteError(message, {
            action: String(err.action ?? 'reroute'),
            cacheState: String(err.cache_state ?? 'unknown'),
            continueHorizonUsd: Number(err.continue_horizon_usd ?? 0),
            coldStartHorizonUsd: Number(err.cold_start_horizon_usd ?? 0),
            savingsUsd: Number(err.savings_usd ?? 0),
            savingsPct: Number(err.savings_pct ?? 0),
            breakEvenTurns: typeof err.break_even_turns === 'number' ? err.break_even_turns : null,
            tokensShed: Number(err.tokens_shed ?? 0),
            topicDrift,
            reasons,
            handoffPakPath: typeof err.handoff_pak_path === 'string' ? err.handoff_pak_path : null,
            seedPrompt: typeof err.seed_prompt === 'string' ? err.seed_prompt : null,
            // An explicit null says that no directive works. Only an absent one gets the default.
            bypassDirective: err.bypass_directive === undefined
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
            projectedInputTokens: typeof err.projected_input_tokens === 'number'
                ? err.projected_input_tokens
                : null,
            projectedOutputTokens: typeof err.projected_output_tokens === 'number'
                ? err.projected_output_tokens
                : null,
            projectedCostUsd: typeof err.projected_cost_usd === 'number' ? err.projected_cost_usd : null,
            pendingId: typeof err.pending_id === 'string' ? err.pending_id : null,
            approvalPrompt: typeof err.approval_prompt === 'string' ? err.approval_prompt : null,
            // Only `true` promises that the request can pass. Some answers do not have the field.
            retryable: err.retryable === undefined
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
function parseRerouteHeaders(headers) {
    const lowered = {};
    for (const [k, v] of Object.entries(headers)) {
        if (v === undefined)
            continue;
        lowered[k.toLowerCase()] = Array.isArray(v) ? v[0] ?? '' : String(v);
    }
    const action = lowered['x-tokenpak-reroute'];
    if (!action) {
        return null;
    }
    const parseNum = (raw) => {
        if (raw === undefined || raw === '')
            return null;
        const n = Number(raw);
        return Number.isFinite(n) ? n : null;
    };
    return {
        action,
        savingsUsd: parseNum(lowered['x-tokenpak-reroute-savings-usd']),
        savingsPct: parseNum(lowered['x-tokenpak-reroute-savings-pct']),
        cacheState: lowered['x-tokenpak-reroute-cache-state'] ??
            lowered['x-tokenpak-reroute-cache'] ??
            null,
        topicDrift: lowered['x-tokenpak-reroute-drift'] ??
            lowered['x-tokenpak-reroute-topic-drift'] ??
            null,
        handoffPakPath: lowered['x-tokenpak-reroute-handoff-path'] ??
            lowered['x-tokenpak-reroute-handoff-pak'] ??
            null,
    };
}
/**
 * Whether a proxy of this version reads ``[TPK: ...]``: from 1.38.0 on, so not 1.38.0.dev1.
 * It is null if the version is not clear.
 */
function readsTpk(version) {
    const found = typeof version === 'string'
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
function reasonText(reason) {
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
function tpkDirective(options) {
    const parts = [];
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
function prependTpkDirective(text, options) {
    const prefix = tpkDirective(options);
    return text ? `${prefix} ${text}` : prefix;
}
/** The earlier name of {@link tpkDirective}. It is the same function. */
exports.tipDirective = tpkDirective;
/** The earlier name of {@link prependTpkDirective}. It is the same function. */
exports.prependTipDirective = prependTpkDirective;
/** The key that protects saved handoffs, if it is set and the headers in `own` have none. */
function localKey(own) {
    const key = (process.env.TOKENPAK_PROXY_KEY ?? '').trim();
    const given = Object.keys(own).some((name) => name.toLowerCase() === 'x-tpk-key');
    // A header cannot have each character.
    return !given && /^[\x20-\x7e]+$/.test(key) ? { 'X-TPK-Key': key } : undefined;
}
class TokenPakControlClient {
    constructor(config = {}) {
        /** The proxy does not read ``[TPK: ...]``. */
        this.earlierProxy = false;
        this.baseUrl = (config.baseUrl ?? exports.DEFAULT_PROXY_URL).replace(/\/+$/, '');
        this.timeoutMs = config.timeout ?? DEFAULT_CONTROL_TIMEOUT_MS;
        this.sessionId = config.sessionId;
        this.agentId = config.agentId;
        this.ownHeaders = config.headers ?? {};
        const headers = {
            'Content-Type': 'application/json',
            ...(config.authToken ? { Authorization: `Bearer ${config.authToken}` } : {}),
            ...(config.sessionId ? { 'X-TokenPak-Session': config.sessionId } : {}),
            ...(config.agentId ? { 'X-TokenPak-Agent': config.agentId } : {}),
            ...config.headers,
        };
        this.http = axios_1.default.create({
            // Only the Node HTTP adapter obeys maxRedirects. A redirect is an error:
            // another address must not get the credentials or the message.
            adapter: 'http',
            maxRedirects: 0,
            baseURL: this.baseUrl,
            timeout: this.timeoutMs,
            headers,
        });
    }
    wrapError(err) {
        if (axios_1.default.isAxiosError(err)) {
            const axiosErr = err;
            const status = axiosErr.response?.status ?? 0;
            if (status >= 300 && status < 400) {
                // Without the cause: it holds the target of the redirect.
                return new types_1.TokenPakError(axiosErr.message, status);
            }
            if (axiosErr.code === 'ECONNREFUSED' || axiosErr.code === 'ENOTFOUND') {
                return new types_1.TokenPakConnectionError(this.baseUrl, err);
            }
            if (axiosErr.code === 'ECONNABORTED' || axiosErr.message?.includes('timeout')) {
                return new types_1.TokenPakTimeoutError(this.timeoutMs);
            }
            const typed402 = parseControlPlaneError(axiosErr.response?.status, axiosErr.response?.data);
            if (typed402) {
                return typed402;
            }
            return new types_1.TokenPakError(axiosErr.message, axiosErr.response?.status, err);
        }
        return new types_1.TokenPakError(String(err), undefined, err);
    }
    async get(path, params, key) {
        try {
            const cleanParams = {};
            if (params) {
                for (const [k, v] of Object.entries(params)) {
                    if (v !== undefined && v !== '') {
                        cleanParams[k] = v;
                    }
                }
            }
            const resp = await this.http.get(path, {
                params: Object.keys(cleanParams).length > 0 ? cleanParams : undefined,
                // No HTTP proxy of the environment may see the key. Newer releases of
                // Node.js can put such a proxy into the default agents too.
                ...(key && {
                    headers: key,
                    proxy: false,
                    httpAgent: new http_1.Agent(),
                    httpsAgent: new https_1.Agent(),
                }),
            });
            return resp.data;
        }
        catch (err) {
            throw this.wrapError(err);
        }
    }
    async post(path, body, extraHeaders) {
        try {
            const resp = await this.http.post(path, body, {
                headers: extraHeaders,
            });
            return resp.data;
        }
        catch (err) {
            throw this.wrapError(err);
        }
    }
    async health(deep = false) {
        return this.get('/health', deep ? { deep: 'true' } : undefined);
    }
    async status() {
        return this.get('/status');
    }
    async stats() {
        return this.get('/stats');
    }
    async savings() {
        return this.get('/savings');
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
    async tpkDirective(options) {
        let text = tpkDirective(options);
        if (!this.earlierProxy) {
            let reads = null;
            try {
                const answer = await this.health();
                reads = readsTpk(answer?.version);
            }
            catch {
                // No answer is as unclear as one without a version. The guard can still be off.
            }
            this.earlierProxy = reads === false;
            text = reads ? '[TPK' + text.slice(4) : text;
        }
        // Session Reroute reads `reroute=skip` too, also when the guard is off.
        if (!text.endsWith(': reroute=skip]') && (await this.guardIsOff())) {
            throw new types_1.TokenPakError('The guard of this proxy is off (tokenpak_guard.enabled). It would send the ' +
                'directive to the model and apply none of its limits.');
        }
        return text;
    }
    /** False if the proxy does not say it. */
    async guardIsOff() {
        try {
            // Each version has this address. `/v1/guard/summary` is its name from 1.38 on.
            const summary = await this.get('/v1/spend-guard/summary?hours=1');
            return summary?.config?.enabled === false;
        }
        catch {
            return false;
        }
    }
    async forecast(req) {
        const payload = {
            model: req.model,
            messages: req.messages,
            ...(req.system !== undefined ? { system: req.system } : {}),
            ...(req.tools !== undefined ? { tools: req.tools } : {}),
            ...(req.maxTokens !== undefined ? { max_tokens: req.maxTokens } : {}),
            ...(req.extra ?? {}),
        };
        const sid = req.sessionId ?? this.sessionId;
        return this.post('/v1/messages/forecast', payload, sid ? { 'X-TokenPak-Session': sid } : undefined);
    }
    async reroute(req) {
        const payload = {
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
        return this.post('/v1/messages/reroute', payload, sid ? { 'X-TokenPak-Session': sid } : undefined);
    }
    async sessionEconomics(req = {}) {
        const sid = req.sessionId ?? this.sessionId;
        const payload = sid ? { session_id: sid } : {};
        return this.post('/v1/messages/session-economics', payload);
    }
    async countTokens(req) {
        const payload = {
            model: req.model,
            messages: req.messages,
            ...(req.system !== undefined ? { system: req.system } : {}),
            ...(req.tools !== undefined ? { tools: req.tools } : {}),
        };
        return this.post('/v1/messages/count_tokens', payload);
    }
    async cacheAudit(options = {}) {
        const params = {
            hours: options.hours === null ? 'all' : options.hours ?? 24,
            model: options.model,
            session_id: options.sessionId,
        };
        return this.get('/v1/cache-audit', params);
    }
    /** If ``TOKENPAK_PROXY_KEY`` is set, this call sends it: the proxy asks for the same key. */
    async handoffs(options = {}) {
        return this.get('/v1/paks/handoffs', { limit: options.limit ?? 20, session_id: options.sessionId }, localKey(this.ownHeaders));
    }
}
exports.TokenPakControlClient = TokenPakControlClient;
//# sourceMappingURL=ControlClient.js.map