/**
 * prompt-limit.ts — Opt-in limits for TokenPak.compile().
 *
 * The default compile keeps its content-budget behavior. These helpers add
 * a content budget receipt, an opt-in strict check and an opt-in limit on
 * the whole rendered prompt (task, source, block headings and separators).
 */

import { Block } from './block';
import { BudgetReport, CompiledPack, WireObject } from './compiled';
import { estimateTokens } from './utils';

/** Non-critical tiers in the order the content budget drops them. */
const DROP_ORDER = ['internal', 'low', 'medium', 'high'];

export interface CompileOptions {
  strict?: boolean;
  maxPromptTokens?: number;
}

/** Read only an options object. compile() ignored any argument before. */
export function readCompileOptions(options: unknown): CompileOptions {
  if (options === null || typeof options !== 'object') return {};
  const {strict, maxPromptTokens} = options as Record<string, unknown>;
  if (strict !== undefined && typeof strict !== 'boolean') {
    throw new TypeError('strict must be a boolean.');
  }
  if (maxPromptTokens !== undefined &&
      (typeof maxPromptTokens !== 'number' || !Number.isSafeInteger(maxPromptTokens) ||
       maxPromptTokens < 1)) {
    throw new RangeError('maxPromptTokens must be a safe integer >= 1.');
  }
  return {strict: strict as boolean | undefined, maxPromptTokens: maxPromptTokens as number | undefined};
}

const sum = (blocks: Block[]) => blocks.reduce((total, b) => total + b.tokens, 0);

/** Content budget receipt for blocks kept from the original list. */
export function budgetReport(
  original: Block[], kept: Block[], inputLimit: number | undefined,
): BudgetReport {
  const originalTokens = sum(original);
  const retainedTokens = sum(kept);
  const overBudgetBy = inputLimit === undefined ? 0 : Math.max(0, retainedTokens - inputLimit);
  return {
    inputLimit,
    originalTokens,
    retainedTokens,
    tokensRemoved: originalTokens - retainedTokens,
    blocksDropped: original.length - kept.length,
    overBudgetBy,
    violations: overBudgetBy > 0 ? ['total'] : [],
  };
}

/**
 * Drop non-critical blocks, lowest priority and latest first, until the
 * rendered prompt fits. Measures the same text that toPrompt() returns.
 */
export function fitPrompt(wire: WireObject, blocks: Block[], limit: number): Block[] {
  const measure = (kept: Block[]) =>
    estimateTokens(new CompiledPack({...wire, blocks: kept.map(b => b.toJSON())}).toPrompt());
  if (measure(blocks) <= limit) return blocks;

  const order: number[] = [];
  for (const priority of DROP_ORDER) {
    for (let i = blocks.length - 1; i >= 0; i--) {
      if (blocks[i].priority === priority) order.push(i);
    }
  }
  const keep = (count: number) => {
    const dropped = new Set(order.slice(0, count));
    return blocks.filter((_, i) => !dropped.has(i));
  };
  if (measure(keep(order.length)) > limit) {
    throw new RangeError('Protected context exceeds maxPromptTokens.');
  }
  // Removing a block never adds characters or words, so the size only falls.
  let low = 1;
  let high = order.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (measure(keep(mid)) <= limit) high = mid;
    else low = mid + 1;
  }
  const kept = keep(low);
  if (!kept.length) {
    throw new RangeError('No context block fits maxPromptTokens and the content budget.');
  }
  return kept;
}
