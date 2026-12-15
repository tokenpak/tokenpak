import {
  applyBudget, Block, CompiledPack, estimateTokens, generateId, nowISO, Policy, sanitizeId,
  sortByPriority, TokenPak, truncateBlock, validate,
} from '../src';

function block(id: string, tokens: number, priority: Block['priority'] = 'low',
               type: Block['type'] = 'evidence') {
  return new Block({id, type, priority, tokens, content: 'x'.repeat(tokens * 4)});
}

function sample() {
  return new TokenPak({id: 'fixture', metadata: {task: 'review', source: 'local'}})
    .add(block('keep', 10, 'critical', 'instructions'))
    .add(block('context', 20, 'medium', 'code'));
}

describe('deterministic context selection', () => {
  test('reports protected overflow without modifying the wire format', () => {
    const pack = new TokenPak({budget: 5}).add(block('must', 8, 'critical'));
    const result = pack.compile();
    expect(result.report).toMatchObject({overBudgetBy: 3, retainedTokens: 8,
      originalTokens: 8, violations: ['total'], blocksDropped: 0});
    expect(result.toJSON()).not.toHaveProperty('report');
    expect(() => pack.compile({strict:true})).toThrow(/budget/);
    expect(() => sample().compile({strict:true})).not.toThrow();
  });

  test('uses the current v1 schema on every build', () => {
    const rules = require('../scripts/schema-rules.cjs');
    expect(require('fs').readFileSync(require('path').resolve(__dirname,
      '../src/wire-rules.ts'), 'utf8').replace(/\r\n/g, '\n')).toBe(rules());
  });

  test.each(['lossless', 'balanced', 'aggressive', 'semantic'] as const)(
    'compile uses the same protected priorities as applyBudget in %s mode', (mode) => {
      const pack = new TokenPak({policy: {mode, maxTokens: 12}})
        .add(block('must', 5, 'critical')).add(block('important', 15, 'high'))
        .add(block('normal', 20, 'medium')).add(block('low', 12)).add(block('temp', 30, 'internal'));
      const expected = applyBudget(pack.getBlocks(), 12, mode);
      expect(pack.compile().toJSON().blocks.map(b => b.id)).toEqual(expected.blocks.map(b => b.id));
      expect(pack.blockCount).toBe(5);
    });

  test('drops the biggest eligible blocks first with stable ties and source order', () => {
    const pack = new TokenPak({budget: 8})
      .add(block('large', 12)).add(block('first', 4)).add(block('last', 4));
    expect(pack.compile().toJSON().blocks.map(b => b.id)).toEqual(['first', 'last']);
    const same = block('same', 5);
    const result = applyBudget([same, same, same], 10);
    expect(result.blocks).toEqual([same, same]);
    expect(result.tokensRemoved).toBe(5);
  });

  test('uses the tighter input limit and deducts output reserve once through a round trip', () => {
    const pack = new TokenPak({policy: {mode: 'balanced', maxTokens: 35,
      budget: {total: 40, reserve_for_output: 12}}})
      .add(block('must', 18, 'critical')).add(block('extra', 12));
    expect(pack.budget).toBe(28);
    expect(pack.remainingBudget).toBe(-2);
    const copy = TokenPak.fromWire(pack.toWire());
    expect(copy.budget).toBe(28);
    expect(copy.blockCount).toBe(1);
    expect(copy.compile().totalTokens).toBe(18);
    const reserved = new TokenPak({policy: {budget: {total: 12, reserve_for_output: 12}}});
    expect(reserved.budget).toBe(0);
  });

  test('applies per-block and per-type limits while keeping protected content intact', () => {
    const pack = new TokenPak({policy: new Policy({mode: 'aggressive',
      budget: {total: 80, per_block_max: 12},
      perTypeLimits: {evidence: {max_tokens: 14}, conversation: {hot_window: 1}}})})
      .add(block('must', 18, 'critical', 'instructions'))
      .add(block('large', 40)).add(block('small', 5));
    const result = pack.compile().toJSON().blocks;
    expect(result[0].content).toBe('x'.repeat(72));
    expect(result.filter(b => b.type === 'evidence')
      .reduce((s,b) => s + b.tokens!, 0)).toBeLessThanOrEqual(14);
    expect(pack.get('large')?.tokens).toBe(40);
  });

  test('preserves recent turns, per-type modes and priority order', () => {
    const pack = new TokenPak({policy: {mode: 'aggressive', maxTokens: 20,
      perTypeLimits: {conversation: {hot_window: 1}, code: {mode: 'lossless'}}}})
      .add(block('old', 5, 'low', 'conversation')).add(block('new', 10, 'low', 'conversation'))
      .add(block('code', 10, 'medium', 'code'));
    expect(pack.compile().toJSON().blocks.map(b => b.id)).toEqual(['new', 'code']);
    const priority = new TokenPak({policy: {maxTokens: 6, priorityOrder: ['code','knowledge']}})
      .add(block('knowledge', 5, 'low', 'knowledge')).add(block('code', 6, 'low', 'code'));
    expect(priority.compile().toJSON().blocks.map(b => b.id)).toEqual(['code']);
  });

  test.each([0, 1, 2, 3, 4, 5, 8, 11, 40, 111])('keeps truncation marker within %i tokens', (limit) => {
    for (const text of ['debug '.repeat(500), 'a '.repeat(1000), '🧩🤖漢字 '.repeat(300)]) {
      const input = new Block({id: 'src', type: 'code', content: text});
      const cut = truncateBlock(input, limit);
      expect(cut.tokens).toBeLessThanOrEqual(limit);
      expect(estimateTokens(cut.content)).toBeLessThanOrEqual(limit);
      expect(cut.content).not.toMatch(/[\uD800-\uDFFF]/u);
      expect(cut.compacted).toBe(true);
      expect(input.content).toBe(text);
    }
  });

  test('wire creation time and optional sections survive editing', () => {
    const wire = sample().toJSON();
    wire.header.created = '2024-01-01T00:00:00Z';
    wire.state = {resumable: true, step_index: 2};
    wire.capabilities = {tools: [{name: 'read_file', description: 'read'}]};
    wire.constraints = {guardrails: {max_cost_usd: 0.01}};
    wire.provenance = {source_packs: ['earlier']};
    const restored = TokenPak.fromWire(JSON.stringify(wire)).toJSON();
    expect(restored).toEqual(wire);
    expect(CompiledPack.fromObject(wire).toWirePretty()).toBe(JSON.stringify(wire, null, 2));
  });

  test('deserializing without an explicit count estimates the block', () => {
    const wire = sample().toJSON();
    delete wire.blocks[0].tokens;
    expect(CompiledPack.fromObject(wire).totalTokens).toBe(30);
  });
});

describe('selection at small and mixed limits', () => {
  test('semantic uses retrieval quality before size within an eligible tier', () => {
    const best = block('best', 10, 'medium');
    best.quality = 0.95;
    const noise = block('noise', 6, 'medium');
    noise.quality = 0.1;
    const source = [noise, best];
    expect(applyBudget(source, 10, 'semantic').blocks).toEqual([best]);
    expect(applyBudget(source, 10, 'aggressive').blocks).toEqual([noise]);
    expect(applyBudget(source, 10, 'balanced', {
      perTypeLimits: {evidence: {mode: 'semantic', max_tokens: 10}},
    }).blocks).toEqual([best]);
    expect(sortByPriority(source)).toEqual([best, noise]);
    expect(source).toEqual([noise, best]);
    noise.quality = Number.NaN;
    expect(() => applyBudget(source, 10, 'semantic')).toThrow(/quality/);
  });

  test('explicit type order and hot windows precede semantic tie-breaking', () => {
    const first = block('first', 5, 'low', 'code');
    first.quality = 0.02;
    const other = block('second', 5, 'low', 'knowledge');
    const last = block('last', 5, 'low', 'conversation');
    last.quality = 0;
    const result = applyBudget([first, other, last], 10, 'semantic', {
      priorityOrder: ['code'], perTypeLimits: {conversation: {hot_window: 1}},
    });
    expect(result.blocks).toEqual([first, last]);
  });

  test('a tiny per-block cap never leaves a marker or a heading without evidence', () => {
    const input = block('trace', 100);
    const cut = truncateBlock(input, 4);
    expect(cut.content).toBe('x'.repeat(16));
    expect(cut.toJSON().compacted).toBe(true);
    expect(input.compacted).toBe(false);
    const must = block('requirement', 1, 'critical');
    const result = applyBudget([input, must], 15, 'balanced', {budget:{per_block_max:1}});
    expect(result).toMatchObject({blocks:[must], blocksDropped:1, tokensRemoved:100});
  });

  test('applies type, whole-content and rendered limits to distinct removals', () => {
    const must = block('keep', 6, 'critical', 'instructions');
    const extras = [block('other', 20), block('middle', 12, 'low', 'code'),
      block('last', 4, 'low', 'conversation')];
    const result = applyBudget([...extras, must], 12, 'balanced',
      {perTypeLimits: {evidence: {max_tokens: 4}, instructions: {max_tokens: 1}}},
      {limit: 16, header: 'review'});
    expect(result).toMatchObject({blocks: [must], tokensRemoved: 36,
      blocksDropped: 3, violations: ['max_tokens: instructions']});
    expect(() => applyBudget([extras[0]], 1, 'balanced', {}, {limit: 10, header: 'review'}))
      .toThrow(/No context block/);
  });

  test('retains a standalone fallback budget when the policy specifies only a mode', () => {
    expect(new TokenPak().remainingBudget).toBeUndefined();
    const pack = new TokenPak({budget: 12, policy:{mode:'semantic'}}).add(block('src', 8));
    expect(TokenPak.fromWire(pack.toWire()).remainingBudget).toBe(4);
    expect(() => applyBudget([], 4, 'unknown' as never)).toThrow(/mode/);
    expect(() => applyBudget([], 4, 'balanced',
      {perTypeLimits: {code: {mode:'unknown' as never}}})).toThrow(/mode/);
  });

  test('public identifier and time helpers can be used by an editor', () => {
    expect(generateId('edit')).toMatch(/^edit_[a-f0-9]{16}$/);
    expect(sanitizeId('src/cart.ts')).toBe('src_cart.ts');
    expect(new Date(nowISO()).toISOString()).toMatch(/Z$/);
  });
});

describe('wire diagnostics', () => {
  test.each([null, false, [], 123, 'not a block', {}])('rejects malformed block %j', (item) => {
    const wire = {...sample().toJSON(), blocks: [item]};
    expect(validate(wire).valid).toBe(false);
    expect(() => TokenPak.fromWire(JSON.stringify(wire))).toThrow(/blocks\[0\]/);
    expect(() => CompiledPack.fromWire(JSON.stringify(wire))).toThrow(/blocks\[0\]/);
  });

  test.each([NaN, Infinity, -Infinity, -1, null, true, 1.5, [], {}, '5', 2 ** 53])(
    'rejects non-counts %p in blocks, limits and budgets', (n) => {
      const wire = sample().toJSON();
      const result = validate({...wire, blocks: [{...wire.blocks[0], tokens:n}],
        policies: {compaction:{max_tokens:n}, budget:{total:n, reserve_for_output:n}}});
      expect(result.errors.map(e => e.path)).toEqual(expect.arrayContaining([
        'blocks[0].tokens','policies.compaction.max_tokens','policies.budget.total',
        'policies.budget.reserve_for_output']));
      expect(() => applyBudget([], n as number)).toThrow();
      expect(() => truncateBlock(block('x',1), n as number)).toThrow();
    });

  test('supports JSON tool arguments and diagnoses malformed field names', () => {
    const raw = sample().toJSON();
    raw.capabilities = {tools: [{name: 'lookup', description: 'Find code',
      parameters: {enabled: true, options: [null, false]}}]};
    expect(validate(raw)).toEqual({valid:true, errors:[]});
    const invalid = validate({...raw, ['bad\udfff']:true});
    expect(invalid.errors.some(e => /Invalid Unicode in key/.test(e.message))).toBe(true);
  });

  test('reports all field paths including invalid text and optional sections', () => {
    const wire = sample().toJSON();
    const result = validate({...wire,
      header:{...wire.header,created:'never'},
      metadata:{...wire.metadata,task:'\ud800',tags:['a','a']},
      state: {status:'unknown'}, constraints: {guardrails: {max_cost_usd: -1}},
      blocks:[{...wire.blocks[0], quality:NaN, content:'\udfff', compacted:'no'}],
      policies:{compaction:{mode:'none'}}, invalid:true});
    expect(result.errors.map(e => e.path)).toEqual(expect.arrayContaining([
      'header.created','metadata.task','metadata.tags','state.status','constraints.guardrails.max_cost_usd',
      'blocks[0].quality','blocks[0].content','blocks[0].compacted','policies.compaction.mode','invalid',
    ]));
  });
});
