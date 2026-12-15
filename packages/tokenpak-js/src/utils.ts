/**
 * utils.ts — Utility functions for TokenPak JS SDK
 */

const CHARS_PER_TOKEN = 4;

/** Reject values that cannot be represented as an exact wire count. */
export function requireCount(n: number, field: string, minimum = 0): void {
  if (!Number.isSafeInteger(n) || n < minimum) {
    throw new RangeError(`${field} must be a safe integer >= ${minimum}.`);
  }
}

/** Count words without allocating an entry per word in long build logs. */
export function wordCount(text: string): number {
  let words = 0;
  const starts = /\S+/g;
  while (starts.test(text)) words++;
  return words;
}

/** Round only after combining sections. */
export function estimateSize(chars: number, words: number): number {
  return Math.max(Math.ceil(words * 1.3), Math.ceil(chars / CHARS_PER_TOKEN));
}

/** A local estimate. Compare with provider usage for a specific model. */
export function estimateTokens(text: string): number {
  return text ? estimateSize(text.length, wordCount(text)) : 0;
}

/**
 * Generate a random ID with a given prefix.
 */
export function generateId(prefix = 'pak'): string {
  const bytes = new Uint8Array(8);
  if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
  } else {
    // Node.js fallback
    for (let i = 0; i < bytes.length; i++) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  const hex = Array.from(bytes).map(b => b.toString(16).padStart(2, '0')).join('');
  return `${prefix}_${hex}`;
}

/**
 * Get current ISO 8601 UTC timestamp.
 */
export function nowISO(): string {
  return new Date().toISOString();
}

/**
 * Sanitize a string for use as a block ID.
 */
export function sanitizeId(id: string): string {
  return id.replace(/[^a-zA-Z0-9_\-.]/g, '_').slice(0, 128);
}
