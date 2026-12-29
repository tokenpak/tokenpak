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

export class TokenPakHttpClient {
  private readonly http: AxiosInstance;
  private readonly timeoutMs: number;
  readonly baseUrl: string;

  constructor(config: TokenPakConfig = {}) {
    this.baseUrl = config.baseUrl ?? DEFAULT_BASE_URL;
    this.timeoutMs = config.timeout ?? DEFAULT_TIMEOUT_MS;

    this.http = axios.create({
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
      return new TokenPakError(
        axiosErr.message,
        axiosErr.response?.status,
        err
      );
    }
    return new TokenPakError(String(err), undefined, err);
  }
}
