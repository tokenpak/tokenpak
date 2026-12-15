/**
 * compactor.ts — Token budget enforcement and compaction utilities.
 *
 * Lossless, balanced and aggressive modes determine which priorities may
 * be removed. Semantic also uses caller-supplied quality scores and never calls a model.
 */

import { Block, Priority } from './block';
import { blockHeader } from './compiled';
import { CompactionMode, PolicyOptions } from './policy';
import { estimateSize, estimateTokens, requireCount, wordCount } from './utils';

export interface CompactionResult {
  blocks: Block[];
  tokensRemoved: number;
  blocksDropped: number;
  mode: CompactionMode;
  /** Limits that cannot be satisfied without removing protected content. */
  violations: string[];
}

const DROP_THROUGH: Record<CompactionMode, number> = {
  lossless: 1, balanced: 2, aggressive: 3, semantic: 3,
};

const PRIORITY_RANK: Record<Priority, number> = {
  critical: 5,
  high: 4,
  medium: 3,
  low: 2,
  internal: 1,
};

/**
 * Apply a token budget to a list of blocks.
 *
 * Strategy varies by mode:
 * - lossless: Drop only 'internal' priority blocks
 * - balanced: Drop internal → low priority blocks
 * - aggressive: Drop internal → low → medium priority blocks
 * - semantic: Drop the same tiers, preferring to remove low-quality matches first
 *
 * Type preferences take precedence over quality. Longer blocks break ties.
 */
export function applyBudget(
  blocks: Block[],
  maxTokens: number,
  mode: CompactionMode = 'balanced',
  policy: Pick<PolicyOptions, 'perTypeLimits' | 'priorityOrder' | 'budget'> = {},
  prompt?: { limit: number; header: string },
): CompactionResult {
  requireCount(maxTokens, 'maxTokens');
  if (!Object.prototype.hasOwnProperty.call(DROP_THROUGH, mode)) {
    throw new RangeError('Invalid compaction mode.');
  }
  const limits = policy.perTypeLimits;
  const perBlock = policy.budget?.per_block_max;
  if (perBlock !== undefined) requireCount(perBlock, 'per_block_max', 1);

  let original = 0;
  const selected = [...blocks];
  for (const b of selected) {
    requireCount(b.tokens, 'tokens');
    original += b.tokens;
  }
  requireCount(original, 'totalTokens');
  if (original <= maxTokens && !limits && perBlock === undefined && !prompt) {
    return { blocks: selected, tokensRemoved: 0, blocksDropped: 0, mode, violations: [] };
  }

  // Mark source indices, including repeated references, then compact once.
  // An indexOf/splice per removal makes large retrieval packs quadratic.
  const candidates: number[] = [];
  const dropped = new Set<number>();
  const violations: string[] = [];
  const counts = new Map<string, number>();
  const byType = new Map<string, number>();
  let quality: number[] | undefined;
  let remaining = original;
  for (let i = selected.length - 1; i >= 0; --i) {
    const b = selected[i];
    const limit = limits?.[b.type];
    const tier = limit?.mode ?? mode;
    const position = counts.get(b.type) ?? 0;
    if (limit?.hot_window !== undefined) {
      requireCount(limit.hot_window, 'hot_window');
      counts.set(b.type, position + 1);
    }
    const protectedBlock = position < (limit?.hot_window ?? 0) ||
      !(PRIORITY_RANK[b.priority] <= DROP_THROUGH[tier]);
    if (perBlock !== undefined && b.tokens > perBlock) {
      if (protectedBlock) {
        violations.push('per_block_max: ' + b.id);
      } else {
        selected[i] = truncateBlock(b, perBlock);
        if (!selected[i].content.trim() && b.content.trim()) {
          // A header alone cannot transfer a usable excerpt.
          remaining -= b.tokens;
          dropped.add(i);
          continue;
        }
        remaining -= b.tokens - selected[i].tokens;
      }
    }
    if (!protectedBlock) {
      candidates.push(i);
      if (tier === 'semantic') {
        if (!Number.isFinite(b.quality) || b.quality < 0 || b.quality > 1) {
          throw new RangeError('quality must be a number between 0 and 1.');
        }
        (quality ??= [])[i] = b.quality;
      }
    }
    if (limit?.max_tokens !== undefined) {
      byType.set(b.type, (byType.get(b.type) ?? 0) + selected[i].tokens);
    }
  }

  const order = policy.priorityOrder;
  const typeRanks = new Map(order?.map((type, i) => [type, i]));
  const typeRank = (type: string) => typeRanks.get(type) ?? typeRanks.size;
  candidates.sort((i, j) => {
    const a = selected[i], b = selected[j];
    return PRIORITY_RANK[a.priority] - PRIORITY_RANK[b.priority] ||
      (order ? typeRank(b.type) - typeRank(a.type) : 0) ||
      (quality ? (quality[i] ?? 1) - (quality[j] ?? 1) : 0) ||
      b.tokens - a.tokens || i - j;
  });
  // Satisfy individual type caps first to avoid needlessly evicting a
  // different type to meet the overall budget.
  if (limits) {
    for (const [type, cap] of Object.entries(limits)) {
      if (cap.hot_window !== undefined) requireCount(cap.hot_window, 'hot_window');
      if (cap.max_tokens !== undefined) requireCount(cap.max_tokens, 'max_tokens');
      if (cap.mode !== undefined && !Object.prototype.hasOwnProperty.call(DROP_THROUGH, cap.mode)) {
        throw new RangeError('Invalid per-type mode.');
      }
    }
    for (const i of candidates) {
      const b = selected[i];
      const cap = limits[b.type]?.max_tokens;
      const used = byType.get(b.type) ?? 0;
      if (cap !== undefined && used > cap) {
        byType.set(b.type, used - b.tokens);
        dropped.add(i);
        remaining -= b.tokens;
      }
    }
    for (const [type, used] of byType) {
      if (used > limits[type].max_tokens!) violations.push('max_tokens: ' + type);
    }
  }
  for (const i of candidates) {
    if (remaining <= maxTokens) break;
    if (dropped.has(i)) continue;
    remaining -= selected[i].tokens;
    dropped.add(i);
  }
  if (remaining > maxTokens) violations.push('total');

  // Two newlines separate sections. Word and character counts are additive
  // across those boundaries, even after reordering by priority. Measure each
  // retained source once and round only the totals, as estimateTokens does.
  if (prompt) {
    requireCount(prompt.limit, 'maxPromptTokens', 1);
    let length = prompt.header.length;
    let words = wordCount(prompt.header);
    const lengths: number[] = [];
    const counts: number[] = [];
    for (let i = 0; i < selected.length; i++) {
      if (dropped.has(i)) continue;
      const block = selected[i];
      const heading = blockHeader(block);
      lengths[i] = 2 + heading.length + block.content.length;
      counts[i] = wordCount(heading) + wordCount(block.content);
      length += lengths[i];
      words += counts[i];
    }
    for (const i of candidates) {
      if (estimateSize(length, words) <= prompt.limit) break;
      if (dropped.has(i)) continue;
      length -= lengths[i];
      words -= counts[i];
      remaining -= selected[i].tokens;
      dropped.add(i);
    }
    if (estimateSize(length, words) > prompt.limit) {
      throw new RangeError('Protected context exceeds maxPromptTokens.');
    }
    if (dropped.size === selected.length) {
      throw new RangeError('No context block fits maxPromptTokens and the content budget.');
    }
  }
  return {
    blocks: dropped.size ? selected.filter((_, i) => !dropped.has(i)) : selected,
    tokensRemoved: original - remaining, blocksDropped: dropped.size, mode, violations,
  };
}

/** Include the truncation marker in the estimate and never split a UTF-16 pair. */
export function truncateBlock(block: Block, maxTokens: number): Block {
  requireCount(maxTokens, 'maxTokens');
  if (block.tokens <= maxTokens) return block;
  const marker = '\n[... truncated]';
  // Preserve at least three quarters of a small allowance for source text.
  // A compacted flag still travels on the wire when there is no room for a marker.
  const suffix = 4 * estimateTokens(marker) <= maxTokens ? marker : '';
  const prefix = (end: number): string => {
    const last = block.content.charCodeAt(end - 1);
    if (last >= 0xd800 && last <= 0xdbff) end--;
    return block.content.slice(0, end);
  };
  let low = 0;
  let high = Math.min(block.content.length, maxTokens * 4 - suffix.length);
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (estimateTokens(prefix(mid) + suffix) <= maxTokens) low = mid;
    else high = mid - 1;
  }
  return new Block({
    ...block.toJSON(), tokens: undefined, compacted: true, content: prefix(low) + suffix,
  });
}

/**
 * Sort blocks by priority (highest first), then by quality.
 */
export function sortByPriority(blocks: Block[]): Block[] {
  return [...blocks].sort((a, b) => {
    const rankDiff = PRIORITY_RANK[b.priority] - PRIORITY_RANK[a.priority];
    if (rankDiff !== 0) return rankDiff;
    return (b.quality ?? 1) - (a.quality ?? 1);
  });
}
