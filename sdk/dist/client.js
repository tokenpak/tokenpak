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
class TokenPakHttpClient {
    constructor(config = {}) {
        this.baseUrl = config.baseUrl ?? DEFAULT_BASE_URL;
        this.timeoutMs = config.timeout ?? DEFAULT_TIMEOUT_MS;
        this.http = axios_1.default.create({
            // Only the Node HTTP adapter obeys maxRedirects. A redirect is an error:
            // another address must not get the credentials or the message.
            adapter: 'http',
            maxRedirects: 0,
            baseURL: this.baseUrl,
            timeout: this.timeoutMs,
            headers: {
                'Content-Type': 'application/json',
                ...(config.apiKey ? { [API_KEY_HEADER]: config.apiKey } : {}),
                ...config.headers,
            },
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
            return new types_1.TokenPakError(axiosErr.message, axiosErr.response?.status, err);
        }
        return new types_1.TokenPakError(String(err), undefined, err);
    }
}
exports.TokenPakHttpClient = TokenPakHttpClient;
//# sourceMappingURL=client.js.map