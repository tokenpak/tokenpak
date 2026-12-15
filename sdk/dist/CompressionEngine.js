"use strict";
/**
 * TokenPak CompressionEngine
 * Wraps the /compress and /compress/conversation HTTP endpoints.
 */
Object.defineProperty(exports, "__esModule", { value: true });
exports.CompressionEngine = void 0;
const client_1 = require("./client");
const types_1 = require("./types");
class CompressionEngine {
    constructor(config) {
        this.client = new client_1.TokenPakHttpClient(config);
    }
    /**
     * Compress a single text string.
     * Requires the TokenPak API server to be running.
     *
     * @example
     * const engine = new CompressionEngine();
     * const result = await engine.compress("Long prompt text...");
     * console.log(`Saved ${result.savingsPct.toFixed(1)}% tokens`);
     */
    async compress(text, options = {}) {
        if (options.targetTokens !== undefined)
            (0, client_1.requireCount)(options.targetTokens, 'targetTokens', 1);
        const body = {
            text,
            target_tokens: options.targetTokens,
            strategy: options.strategy ?? 'heuristic',
            cache: options.cache ?? true,
            preserve_code: options.preserveCode ?? true,
            preserve_structure: options.preserveStructure ?? true,
        };
        const raw = await this.client.post('/compress', body);
        return {
            originalText: raw.original_text,
            compressedText: raw.compressed_text,
            originalTokens: raw.original_tokens,
            compressedTokens: raw.compressed_tokens,
            savingsPct: raw.savings_pct,
            cacheHit: raw.cache_hit,
            elapsedMs: raw.elapsed_ms,
        };
    }
    /**
     * Compress a conversation history.
     * Keeps recent messages intact, compresses older context.
     *
     * @example
     * const engine = new CompressionEngine();
     * const result = await engine.compressConversation(messages, {
     *   keepRecent: 3,
     *   targetTokens: 4000,
     * });
     * const response = await openai.chat.completions.create({
     *   model: "gpt-4o",
     *   messages: result.messages,
     * });
     */
    async compressConversation(messages, options = {}) {
        if (options.keepRecent !== undefined)
            (0, client_1.requireCount)(options.keepRecent, 'keepRecent');
        if (options.targetTokens !== undefined)
            (0, client_1.requireCount)(options.targetTokens, 'targetTokens', 1);
        const body = {
            messages,
            keep_recent: options.keepRecent ?? 3,
            target_tokens: options.targetTokens ?? 4000,
        };
        const raw = await this.client.post('/compress/conversation', body);
        // The example server returns token estimates. Older servers report a direct count.
        let saved = raw?.total_savings;
        if (saved === undefined && raw?.stats) {
            const { original_tokens: before, compressed_tokens: after } = raw.stats;
            if (Number.isSafeInteger(before) && before >= 0 && Number.isSafeInteger(after) && after >= 0) {
                saved = Math.max(0, before - after);
            }
        }
        if (!Array.isArray(raw?.messages) || saved === undefined || !Number.isSafeInteger(saved) || saved < 0) {
            throw new types_1.TokenPakError('Invalid conversation compression response');
        }
        return { messages: raw.messages, totalSavings: saved };
    }
}
exports.CompressionEngine = CompressionEngine;
//# sourceMappingURL=CompressionEngine.js.map