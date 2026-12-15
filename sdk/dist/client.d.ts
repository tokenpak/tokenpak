/**
 * TokenPak HTTP Client
 * Low-level HTTP client for the TokenPak Python service.
 */
import { TokenPakConfig, TokenPakError, HealthStatus } from './types';
/** Keep invalid counts out of JSON, where Infinity and NaN would silently become null. */
export declare function requireCount(value: number, name: string, minimum?: number): void;
/** Map provider-independent failures consistently in the service and control clients. */
export declare function transportError(err: unknown, baseUrl: string, timeoutMs: number): TokenPakError;
export declare class TokenPakHttpClient {
    private readonly http;
    private readonly timeoutMs;
    readonly baseUrl: string;
    constructor(config?: TokenPakConfig);
    get<T>(path: string): Promise<T>;
    post<T>(path: string, body: unknown): Promise<T>;
    health(): Promise<HealthStatus>;
}
//# sourceMappingURL=client.d.ts.map