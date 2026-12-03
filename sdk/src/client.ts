/**
 * TokenPak HTTP Client
 * Low-level HTTP client for the TokenPak Python service.
 */

import axios, { AxiosInstance, AxiosError } from 'axios';
import {
  TokenPakConfig,
  TokenPakError,
  TokenPakConnectionError,
  TokenPakTimeoutError,
  HealthStatus,
} from './types';

const DEFAULT_BASE_URL = 'http://localhost:8000';
const DEFAULT_TIMEOUT_MS = 30_000;
const API_KEY_HEADER = 'X-API-Key';

function isSameOrigin(requestUrl: string, redirectUrl: string): boolean {
  try {
    return new URL(requestUrl).origin === new URL(redirectUrl).origin;
  } catch {
    return false;
  }
}

export class TokenPakHttpClient {
  private readonly http: AxiosInstance;
  private readonly timeoutMs: number;
  readonly baseUrl: string;

  constructor(config: TokenPakConfig = {}) {
    this.baseUrl = config.baseUrl ?? DEFAULT_BASE_URL;
    this.timeoutMs = config.timeout ?? DEFAULT_TIMEOUT_MS;

    this.http = axios.create({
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

  async get<T>(path: string): Promise<T> {
    try {
      const resp = await this.http.get<T>(path);
      return resp.data;
    } catch (err) {
      throw this.wrapError(err);
    }
  }

  async post<T>(path: string, body: unknown): Promise<T> {
    try {
      const resp = await this.http.post<T>(path, body);
      return resp.data;
    } catch (err) {
      throw this.wrapError(err);
    }
  }

  async health(): Promise<HealthStatus> {
    return this.get<HealthStatus>('/health');
  }

  private wrapError(err: unknown): TokenPakError {
    if (axios.isAxiosError(err)) {
      const axiosErr = err as AxiosError;
      if (axiosErr.code === 'ECONNREFUSED' || axiosErr.code === 'ENOTFOUND') {
        return new TokenPakConnectionError(this.baseUrl, err);
      }
      if (axiosErr.code === 'ECONNABORTED' || axiosErr.message?.includes('timeout')) {
        return new TokenPakTimeoutError(this.timeoutMs);
      }
      return new TokenPakError(
        axiosErr.message,
        axiosErr.response?.status,
        err
      );
    }
    return new TokenPakError(String(err), undefined, err);
  }
}
