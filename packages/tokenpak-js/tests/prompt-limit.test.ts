import { Block, CompiledPack, estimateTokens, TokenPak } from '../src';
import type { BudgetReport } from '../src';

function context(budget?: number) {
  return new TokenPak({id: 'prompt', budget, metadata: {task: 'Fix tests', source: 'editor'}})
    .add({type: 'instructions', id: 'rule', content: 'Retain the API.', priority: 'critical'});
}

test('compile() without options keeps the wire and prompt, and adds a receipt', () => {
  const pack = context(8).add({type: 'evidence', id: 'log', content: 'x '.repeat(40), priority: 'low'});
  const plain = pack.compile();
  const empty = pack.compile({});
  for (const result of [plain, empty]) {
    expect(result.toJSON().blocks.map(b => b.id)).toEqual(['rule']);
  }
  const expected: BudgetReport = {
    inputLimit: 8,
    originalTokens: pack.totalTokens,
    retainedTokens: pack.get('rule')!.tokens,
    tokensRemoved: pack.get('log')!.tokens,
    blocksDropped: 1,
    overBudgetBy: 0,
    violations: [],
  };
  expect(plain.report).toEqual(expected);
  expect(JSON.parse(plain.toWire())).not.toHaveProperty('report');
  expect(plain.promptTokens).toBe(estimateTokens(plain.toPrompt()));
});

test('compile() ignores arguments that are not an options object, as before', () => {
  const pack = context();
  const expected = pack.compile().toPrompt();
  for (const arg of [null, 5, 'strict', true]) {
    expect((pack.compile as (a: unknown) => CompiledPack)(arg).toPrompt()).toBe(expected);
  }
});

test('strict refuses protected blocks over the content budget', () => {
  const pack = context(2);
  const loose = pack.compile();
  expect(loose.report?.violations).toEqual(['total']);
  expect(loose.report?.overBudgetBy).toBe(pack.totalTokens - 2);
  expect(() => pack.compile({strict: true})).toThrow(/Protected blocks exceed the budget: total/);
  expect(context(pack.totalTokens).compile({strict: true}).report?.violations).toEqual([]);
  expect(context().compile({strict: true}).report?.inputLimit).toBeUndefined();
});

test('maxPromptTokens counts headers and metadata, exact at the limit', () => {
  const expected = context().toPrompt();
  const limit = estimateTokens(expected);
  const pack = context().add({type: 'evidence', id: 'trace', priority: 'low', content: 'local test log'});
  expect(pack.totalTokens).toBeLessThan(limit);
  const result = pack.compile({maxPromptTokens: limit, strict: true});
  expect(result.toPrompt()).toBe(expected);
  expect(result.promptTokens).toBe(limit);
  expect(result.report?.blocksDropped).toBe(1);
  expect(pack.blockCount).toBe(2);
  expect(() => pack.compile({maxPromptTokens: limit - 1})).toThrow(/maxPromptTokens/);
});

test('maxPromptTokens keeps the most context that fits, dropping low and late blocks first', () => {
  const pack = context();
  for (let n = 0; n < 60; n++) {
    pack.add({type: 'evidence', id: 'log' + n, priority: n % 2 ? 'low' : 'medium', content: 'local test ' + n});
  }
  const full = pack.compile();
  for (const cap of [20, 50, 132, 200, 412, full.promptTokens]) {
    const result = pack.compile({maxPromptTokens: cap});
    expect(result.promptTokens).toBeLessThanOrEqual(cap);
    expect(result.report?.blocksDropped).toBe(61 - result.blockCount);
    expect(result.toJSON().blocks[0].id).toBe('rule');
    const kept = new Set(result.toJSON().blocks.map(b => b.id));
    const dropped = pack.getBlocks().filter(b => !kept.has(b.id));
    // Every dropped low block goes before any dropped medium block.
    if (dropped.some(b => b.priority === 'medium')) {
      expect(pack.getBlocks().filter(b => b.priority === 'low').every(b => !kept.has(b.id))).toBe(true);
    }
    if (result.blockCount < 61) {
      // Restoring the last block that was dropped would not fit.
      const order = [...pack.getBlocks().filter(b => b.priority === 'low').reverse(),
        ...pack.getBlocks().filter(b => b.priority === 'medium').reverse()];
      const next = order[61 - result.blockCount - 1];
      expect(kept.has(next.id)).toBe(false);
      const again = TokenPak.fromWire(result.toWire()).add(Block.fromJSON(next.toJSON()));
      expect(estimateTokens(again.toPrompt())).toBeGreaterThan(cap);
    }
  }
});

test('maxPromptTokens applies after the content budget', () => {
  const pack = context(10);
  pack.add({type: 'evidence', id: 'a', content: 'one two three four', priority: 'high'});
  pack.add({type: 'evidence', id: 'b', content: 'x'.repeat(200), priority: 'low'});
  const result = pack.compile({maxPromptTokens: 1000});
  expect(result.toJSON().blocks.map(b => b.id)).toEqual(['rule', 'a']);
  expect(result.report?.blocksDropped).toBe(1);
});

test.each(['a\n  ', ' \t ', ' ', '  def f():\n    return "🍓"\n', '', 'a b c d e', '漢字 '.repeat(20)])(
  'the meter measures the same text as toPrompt() for %j', (source) => {
    const pack = new TokenPak({id: 'preserve'})
      .add({type: 'code', id: 'src', content: source, priority: 'critical'});
    const size = estimateTokens(pack.compile().toPrompt());
    expect(pack.compile({maxPromptTokens: size}).promptTokens).toBe(size);
    expect(() => pack.compile({maxPromptTokens: size - 1})).toThrow(/maxPromptTokens/);
  });

test('an empty pack or a pack with only droppable context', () => {
  const none = new TokenPak({metadata: {task: 't'}});
  expect(none.compile({maxPromptTokens: 100}).blockCount).toBe(0);
  const optional = new TokenPak({metadata: {task: 't'}})
    .add({type: 'evidence', id: 'x', content: 'word '.repeat(50), priority: 'low'});
  expect(() => optional.compile({maxPromptTokens: 12})).toThrow(/No context block fits/);
});

test('unknown priorities stay protected, as in the content budget', () => {
  const pack = new TokenPak({metadata: {task: 't'}})
    .add({type: 'code', id: 'u', content: 'word '.repeat(40), priority: 'urgent' as never});
  expect(() => pack.compile({maxPromptTokens: 5})).toThrow(/Protected context/);
});

// compile() took no options before, so a value it does not accept is
// skipped and the default behavior applies, as it did then.
test.each([0, -1, 1.5, NaN, Infinity, -Infinity, 2 ** 53, '10', null, true, {}, [5]])(
  'maxPromptTokens %p is ignored, as before', (value) => {
    const pack = context().add({type: 'evidence', id: 'log', priority: 'low', content: 'x '.repeat(40)});
    const result = pack.compile({maxPromptTokens: value as never});
    expect(result.toPrompt()).toBe(pack.compile().toPrompt());
    expect(result.report?.blocksDropped).toBe(0);
  });

test.each([1, 'yes', 'true', null, {}, false])('strict %p is ignored, as before', (value) => {
  const pack = context(2);
  const result = pack.compile({strict: value as never});
  expect(result.toPrompt()).toBe(pack.compile().toPrompt());
  expect(result.report?.violations).toEqual(['total']);
});

test('the receipt is not an own property, so a compiled pack compares as before', () => {
  const compiled = context(8).compile({strict: true});
  expect(compiled.report).toBeDefined();
  expect(Object.keys(compiled)).toEqual(['_wire']);
  expect(CompiledPack.fromWire(compiled.toWire())).toStrictEqual(compiled);
  expect(JSON.parse(JSON.stringify(compiled))).toEqual(compiled.toJSON());
});

test('a receipt is not part of a deserialized pack', () => {
  const wire = context().compile().toWire();
  expect(CompiledPack.fromWire(wire).report).toBeUndefined();
  expect(new CompiledPack(JSON.parse(wire)).report).toBeUndefined();
});
