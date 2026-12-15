"use strict";
/**
 * TokenPak CacheManager
 * Wraps the /cache/* HTTP endpoints.
 */
Object.defineProperty(exports, "__esModule", { value: true });
exports.CacheManager = void 0;
const client_1 = require("./client");
const types_1 = require("./types");
class CacheManager {
    constructor(config) {
        this.client = new client_1.TokenPakHttpClient(config);
    }
    /**
     * Get a cached value by key.
     * Returns null if the key is not found or has expired.
     */
    async get(key) {
        try {
            const raw = await this.client.get(`/cache/${encodeURIComponent(key)}`);
            if (typeof raw?.value !== 'string')
                throw new types_1.TokenPakError('Invalid cache entry');
            return raw.value;
        }
        catch (err) {
            if (err instanceof types_1.TokenPakError && err.statusCode === 404)
                return null;
            throw err;
        }
    }
    /**
     * Store a value in the cache.
     *
     * @param key   Cache key
     * @param value Value to store
     * @param ttl   Time-to-live in seconds (0 = no expiry)
     */
    async set(key, value, ttl = 0) {
        (0, client_1.requireCount)(ttl, 'ttl');
        await this.client.post('/cache', { key, value, ttl });
    }
    /**
     * Delete a cached entry by key.
     */
    async delete(key) {
        try {
            await this.client.post(`/cache/${encodeURIComponent(key)}/delete`, {});
            return true;
        }
        catch (err) {
            if (err instanceof types_1.TokenPakError && err.statusCode === 404)
                return false;
            throw err;
        }
    }
    /**
     * Clear all cached entries.
     */
    async clear() {
        await this.client.post('/cache/clear', {});
    }
    /**
     * Retrieve cache statistics (hit rate, entry count, memory usage).
     */
    async stats() {
        const raw = await this.client.get('/cache/stats');
        return {
            totalEntries: raw.total_entries,
            hitRate: raw.hit_rate,
            totalHits: raw.total_hits,
            totalMisses: raw.total_misses,
            memoryUsageBytes: raw.memory_usage_bytes,
        };
    }
}
exports.CacheManager = CacheManager;
//# sourceMappingURL=CacheManager.js.map