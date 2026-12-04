"use strict";
/**
 * TokenPak HTTP Client
 * Low-level HTTP client for the TokenPak Python service.
 */
var __importDefault = (this && this.__importDefault) || function (mod) {
    return (mod && mod.__esModule) ? mod : { "default": mod };
};
Object.defineProperty(exports, "__esModule", { value: true });
exports.TokenPakHttpClient = void 0;
const axios_1 = __importDefault(require("axios"));
const types_1 = require("./types");
const DEFAULT_BASE_URL = 'http://localhost:8000';
const DEFAULT_TIMEOUT_MS = 30000;
const API_KEY_HEADER = 'X-API-Key';
function isSameOrigin(requestUrl, redirectUrl) {
    try {
        return new URL(requestUrl).origin === new URL(redirectUrl).origin;
    }
    catch {
        return false;
    }
}
class TokenPakHttpClient {
    constructor(config = {}) {
        this.baseUrl = config.baseUrl ?? DEFAULT_BASE_URL;
        this.timeoutMs = config.timeout ?? DEFAULT_TIMEOUT_MS;
        this.http = axios_1.default.create({
            // Axios runs beforeRedirect on its Node HTTP adapter.
            adapter: 'http',
            baseURL: this.baseUrl,
            timeout: this.timeoutMs,
            headers: {
                'Content-Type': 'application/json',
                ...(config.apiKey ? { [API_KEY_HEADER]: config.apiKey } : {}),
                ...config.headers,
            },
        });
        this.http.interceptors.request.use((request) => {
            // Use the original request URL, independent of any Host header.
            const requestUrl = this.http.getUri(request);
            request.beforeRedirect = (options) => {
                if (!isSameOrigin(requestUrl, options.href)) {
                    for (const name of Object.keys(options.headers)) {
                        if (name.toLowerCase() === API_KEY_HEADER.toLowerCase()) {
                            delete options.headers[name];
                        }
                    }
                }
            };
            return request;
        });
    }
    async get(path) {
        try {
            const resp = await this.http.get(path);
            return resp.data;
        }
        catch (err) {
            throw this.wrapError(err);
        }
    }
    async post(path, body) {
        try {
            const resp = await this.http.post(path, body);
            return resp.data;
        }
        catch (err) {
            throw this.wrapError(err);
        }
    }
    async health() {
        return this.get('/health');
    }
    wrapError(err) {
        if (axios_1.default.isAxiosError(err)) {
            const axiosErr = err;
            if (axiosErr.code === 'ECONNREFUSED' || axiosErr.code === 'ENOTFOUND') {
                return new types_1.TokenPakConnectionError(this.baseUrl, err);
            }
            if (axiosErr.code === 'ECONNABORTED' || axiosErr.message?.includes('timeout')) {
                return new types_1.TokenPakTimeoutError(this.timeoutMs);
            }
            return new types_1.TokenPakError(axiosErr.message, axiosErr.response?.status, err);
        }
        return new types_1.TokenPakError(String(err), undefined, err);
    }
}
exports.TokenPakHttpClient = TokenPakHttpClient;
//# sourceMappingURL=client.js.map