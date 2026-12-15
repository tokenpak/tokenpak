/**
 * pack.ts — TokenPak
 *
 * The main container class. Build packs with .add(), then .compile()
 * to get a serializable CompiledPack.
 */

import { Block, BlockOptions, BlockType, RawBlock } from './block';
import { CompiledPack, WireObject, promptHeader } from './compiled';
import { applyBudget } from './compactor';
import { assertWire } from './schema';
import { Policy, PolicyOptions } from './policy';
import { generateId, nowISO, requireCount } from './utils';

/** TokenPak metadata */
export interface PackMetadata {
  task: string;
  source: string;
  target?: string;
  tags?: string[];
  expires?: string;
}

/** TokenPak constructor options */
export interface TokenPakOptions {
  /** Token budget. Used as policy.maxTokens if no policy provided */
  budget?: number;
  /** Initial metadata */
  metadata?: Partial<PackMetadata>;
  /** Compaction/budget policy */
  policy?: Policy | PolicyOptions;
  /** Pack ID. Auto-generated if omitted */
  id?: string;
}

/**
 * A TokenPak — the main context container.
 *
 * @example
 * const pack = new TokenPak({ budget: 8000 });
 *
 * pack.add(new Block({
 *   type: 'instructions',
 *   content: 'You are a helpful assistant.',
 *   priority: 'critical',
 * }));
 *
 * pack.add(new Block({
 *   type: 'knowledge',
 *   content: apiDocs,
 *   priority: 'high',
 * }));
 *
 * const compiled = pack.compile();
 * const prompt = compiled.toPrompt();
 */
export class TokenPak {
  readonly id: string;
  private _blocks: Block[] = [];
  policy?: Policy;
  metadata: Partial<PackMetadata>;
  private readonly _budget?: number;
  private _version = '1.0';
  private _created = nowISO();
  private _schema = 'https://tokenpak.dev/schema/v1.0.json';
  private _sections: Record<string, unknown> = {};

  constructor(options: TokenPakOptions = {}) {
    this.id = options.id ?? generateId('pak');
    this._budget = options.budget;
    this.metadata = options.metadata ? structuredClone(options.metadata) : {};

    if (options.policy) {
      if (options.policy instanceof Policy) {
        this.policy = options.policy;
      } else {
        this.policy = new Policy(options.policy);
      }
    } else if (options.budget !== undefined) {
      this.policy = new Policy({ maxTokens: options.budget });
    }
  }

  // ── Block management ────────────────────────────────────────────────────

  /**
   * Add a Block or BlockOptions to this pack.
   * Returns `this` for chaining.
   */
  add(blockOrOptions: Block | BlockOptions): this {
    const block =
      blockOrOptions instanceof Block
        ? blockOrOptions
        : new Block(blockOrOptions);
    this._blocks.push(block);
    return this;
  }

  /**
   * Remove a block by ID.
   * Returns true if a block was removed.
   */
  remove(id: string): boolean {
    const before = this._blocks.length;
    this._blocks = this._blocks.filter(b => b.id !== id);
    return this._blocks.length < before;
  }

  /**
   * Get a block by ID.
   */
  get(id: string): Block | undefined {
    return this._blocks.find(b => b.id === id);
  }

  /**
   * Get all blocks, optionally filtered by type.
   */
  getBlocks(type?: BlockType): Block[] {
    if (type) return this._blocks.filter(b => b.type === type);
    return [...this._blocks];
  }

  /** Number of blocks in this pack */
  get blockCount(): number {
    return this._blocks.length;
  }

  /** Total estimated token count */
  get totalTokens(): number {
    return this._blocks.reduce((sum, b) => sum + b.tokens, 0);
  }

  /** Budget from policy or constructor option */
  get budget(): number | undefined {
    return this.policy?.inputLimit(this._budget) ?? this._budget;
  }

  /** Remaining token budget */
  get remainingBudget(): number | undefined {
    if (this.budget === undefined) return undefined;
    return this.budget - this.totalTokens;
  }

  // ── Compilation ─────────────────────────────────────────────────────────

  /**
   * Compile this pack to a serializable CompiledPack.
   * Applies simple budget enforcement if a budget is set.
   */
  compile(options: {strict?: boolean; maxPromptTokens?: number} = {}): CompiledPack {
    const metadata = {
      ...this.metadata,
      task: this.metadata.task ?? 'tokenpak-js',
      source: this.metadata.source ?? 'sdk:tokenpak-js',
    };
    const limit = options.maxPromptTokens;
    if (limit !== undefined) requireCount(limit, 'maxPromptTokens', 1);
    const prompt = limit === undefined ? undefined : {limit, header: promptHeader(metadata)};
    const inputLimit = this.budget;
    const {blocks, tokensRemoved, blocksDropped, violations} = applyBudget(
      this._blocks, inputLimit ?? Number.MAX_SAFE_INTEGER, this.policy?.mode, this.policy, prompt,
    );
    const originalTokens = this.totalTokens;
    const retainedTokens = originalTokens - tokensRemoved;
    if (options.strict && violations.length) {
      throw new RangeError('Protected blocks exceed the budget: ' + violations.join(', '));
    }

    const wire: WireObject = {
      ...this._sections,
      header: {
        version: this._version,
        id: this.id,
        created: this._created,
        schema: this._schema,
      },
      metadata,
      blocks: blocks.map(b => b.toJSON()),
    };

    if (this.policy) {
      wire.policies = this.policy.toJSON();
      // Keep a constructor fallback through serialization, even when the
      // caller supplied a separate policy containing only a mode or limits.
      if (this._budget !== undefined && this.policy.maxTokens === undefined) {
        const compaction = wire.policies.compaction as Record<string, unknown>;
        compaction.max_tokens = this._budget;
        if (this.policy.budget?.total === undefined) {
          wire.policies.budget = {...this.policy.budget, total: this._budget};
        }
      }
    }
    if (options.strict) assertWire(wire);
    return new CompiledPack(wire, {
      inputLimit, originalTokens, retainedTokens, tokensRemoved, blocksDropped, violations,
      overBudgetBy: Math.max(0, retainedTokens - (inputLimit ?? retainedTokens)),
    });
  }

  // ── Serialization ────────────────────────────────────────────────────────

  /** Serialize to plain JSON object */
  toJSON(): WireObject {
    return this.compile().toJSON();
  }

  /** Serialize to JSON wire string */
  toWire(): string {
    return this.compile().toWire();
  }

  /** Convert to prompt string */
  toPrompt(opts?: { includeMetadata?: boolean }): string {
    return this.compile().toPrompt(opts);
  }

  // ── Deserialization ───────────────────────────────────────────────────────

  /** Create a TokenPak from a JSON wire object */
  static fromJSON(raw: unknown): TokenPak {
    assertWire(raw);
    const {header, metadata, blocks, policies, ...sections} = raw;
    const pack = new TokenPak({
      id: header.id,
      metadata,
      policy: policies
        ? Policy.fromJSON(policies)
        : undefined,
    });

    pack._version = header.version;
    pack._created = header.created;
    pack._schema = header.schema ?? pack._schema;
    pack._sections = structuredClone(sections);
    for (const rawBlock of blocks) {
      pack.add(Block.fromJSON(rawBlock as RawBlock));
    }

    return pack;
  }

  /** Create a TokenPak from a JSON wire string */
  static fromWire(wireStr: string): TokenPak {
    return TokenPak.fromJSON(JSON.parse(wireStr));
  }

  /** Merge multiple packs into one */
  static merge(packs: TokenPak[], opts: TokenPakOptions = {}): TokenPak {
    const merged = new TokenPak(opts);
    for (const pack of packs) {
      for (const block of pack.getBlocks()) {
        merged.add(Block.fromJSON(block.toJSON()));
      }
    }
    return merged;
  }

  toString(): string {
    return `TokenPak(id=${this.id} blocks=${this.blockCount} tokens=${this.totalTokens})`;
  }
}
