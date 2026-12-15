/**
 * compiled.ts — CompiledPack
 *
 * The result of TokenPak.compile(). Provides serialization to JSON,
 * wire format (compact JSON string), and prompt format (plain text).
 */

import { Block } from './block';
import { assertWire } from './schema';
import { estimateTokens } from './utils';

/** Local compilation facts. Wire payloads omit this report. */
export interface BudgetReport {
  inputLimit?: number;
  originalTokens: number;
  retainedTokens: number;
  tokensRemoved: number;
  blocksDropped: number;
  overBudgetBy: number;
  violations: string[];
}

/** Raw wire format object */
export interface WireObject {
  header: {
    version: string;
    id: string;
    created: string;
    schema: string;
  };
  metadata: {
    task: string;
    source: string;
    target?: string;
    tags?: string[];
    expires?: string;
  };
  blocks: ReturnType<Block['toJSON']>[];
  policies?: Record<string, unknown>;
  [key: string]: unknown;
}

/** The renderer and budget meter use the same literal headers. */
export function promptHeader(meta: WireObject['metadata']): string {
  return `[TokenPak: ${meta.task}]` + (meta.source ? `\nSource: ${meta.source}` : '');
}

export function blockHeader(block: WireObject['blocks'][number]): string {
  return `## [${block.type.toUpperCase()}] ${block.id}\n`;
}

/** Render exactly the text used for estimating a full prompt. */
export function renderPrompt(
  meta: WireObject['metadata'],
  blocks: WireObject['blocks'],
  includeMetadata = true,
): string {
  const parts = includeMetadata ? [promptHeader(meta)] : [];

  // Sort blocks by priority for prompt ordering
  const priorityRank: Record<string, number> = {
    critical: 0,
    high: 1,
    medium: 2,
    low: 3,
    internal: 4,
  };

  const sorted = [...blocks].sort((a, b) => {
    const ra = priorityRank[a.priority ?? 'medium'] ?? 2;
    const rb = priorityRank[b.priority ?? 'medium'] ?? 2;
    return ra - rb;
  });

  // Keep indentation and trailing whitespace in the last source block.
  for (const block of sorted) parts.push(blockHeader(block) + block.content);
  return parts.join('\n\n');
}

/** Copy mutable JSON sections without serializing the source text again. */
function copyWire(wire: WireObject): WireObject {
  return {
    ...structuredClone({...wire, blocks: []}),
    blocks: wire.blocks.map(block => block.provenance
      ? {...block, provenance: {...block.provenance}}
      : {...block}),
  };
}

/**
 * A compiled, ready-to-transmit TokenPak.
 *
 * Returned by `TokenPak.compile()`.
 */
export class CompiledPack {
  private readonly _wire: WireObject;

  constructor(wire: WireObject, readonly report?: BudgetReport) {
    this._wire = copyWire(wire);
  }

  /**
   * Return a detached object that the caller can edit without changing this result.
   */
  toJSON(): WireObject {
    return copyWire(this._wire);
  }

  /**
   * Serialize to compact JSON wire format string.
   */
  toWire(): string {
    return JSON.stringify(this._wire);
  }

  /**
   * Serialize to pretty-printed JSON wire format string.
   */
  toWirePretty(): string {
    return JSON.stringify(this._wire, null, 2);
  }

  /**
   * Convert to a plain-text prompt string.
   *
   * Render blocks in priority order, tagged by type. Use a user message
   * for context containing user input or external sources.
   *
   * @param opts.includeMetadata - Include task/source header (default: true)
   */
  toPrompt(opts: { includeMetadata?: boolean } = {}): string {
    const includeMetadata = opts.includeMetadata ?? true;
    return renderPrompt(this._wire.metadata, this._wire.blocks, includeMetadata);
  }

  /** Estimate including task, source, headings and block separators. */
  get promptTokens(): number {
    return estimateTokens(this.toPrompt());
  }

  /** Total token count across all blocks */
  get totalTokens(): number {
    return this._wire.blocks.reduce((sum, b) => sum + (b.tokens ?? estimateTokens(b.content)), 0);
  }

  /** Pack ID */
  get id(): string {
    return this._wire.header.id;
  }

  /** Number of blocks */
  get blockCount(): number {
    return this._wire.blocks.length;
  }

  /**
   * Deserialize from a wire format JSON string.
   */
  static fromWire(wireStr: string): CompiledPack {
    return CompiledPack.fromObject(JSON.parse(wireStr));
  }

  /**
   * Deserialize from a wire format object.
   */
  static fromObject(obj: unknown): CompiledPack {
    assertWire(obj);
    return new CompiledPack(obj);
  }
}
