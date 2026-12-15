import { Block, CompiledPack, estimateTokens, TokenPak } from '../src';

function context() {
  return new TokenPak({id: 'prompt', metadata: {task: 'Fix tests', source: 'editor'}})
    .add({type:'instructions', id:'rule', content:'Retain the API.', priority:'critical'});
}

test('counts headers and metadata, preserving a complete instruction at the exact limit', () => {
  const expected = context().toPrompt();
  const limit = estimateTokens(expected);
  const pack = context()
    .add({type:'evidence', id:'trace', priority:'low', content:'local test log'});
  expect(pack.totalTokens).toBeLessThan(limit);
  const result = pack.compile({maxPromptTokens: limit, strict:true});
  expect(result.toPrompt()).toBe(expected);
  expect(result.promptTokens).toBe(limit);
  expect(result.report?.blocksDropped).toBe(1);
  expect(pack.blockCount).toBe(2);
  expect(() => pack.compile({maxPromptTokens: limit - 1})).toThrow(/maxPromptTokens/);
});

test('rendering keeps the most eligible context that fits, in priority order', () => {
  const pack = context();
  for (let n=0; n<60; n++) {
    pack.add({type:'evidence', id:'log'+n, priority:'low', content:'local test '+n});
  }
  const full = pack.compile();
  for (const cap of [50, 132, 200, 412, full.promptTokens]) {
    const result = pack.compile({maxPromptTokens:cap});
    expect(result.promptTokens).toBeLessThanOrEqual(cap);
    expect(result.report?.blocksDropped).toBe(61 - result.blockCount);
    expect(result.toJSON().blocks[0].id).toBe('rule');
    if (result.blockCount < 61) {
      const next = full.toJSON().blocks[61-result.blockCount];
      const again = TokenPak.fromWire(result.toWire()).add(next);
      expect(estimateTokens(again.toPrompt())).toBeGreaterThan(cap);
    }
  }
});

test('editing an imported pack keeps its minor version and tighter budget', () => {
  const wire = context().toJSON();
  wire.header.version = '1.4';
  expect(TokenPak.fromJSON(wire).toJSON().header.version).toBe('1.4');
  const pack = new TokenPak({budget: 20, policy: {budget: {total: 50, reserve_for_output: 10}}})
    .add({type:'code', content:'read()'});
  expect(TokenPak.fromWire(pack.toWire()).budget).toBe(pack.budget);
});

test('mutable blocks can be recounted, and merging isolates edits', () => {
  const source = context();
  const block = source.get('rule')!;
  block.content = 'Another rule. '.repeat(10);
  block.recount();
  expect(block.tokens).toBe(estimateTokens(block.content));
  const merged = TokenPak.merge([source]);
  expect(merged.toString()).toContain('blocks=1');
  merged.get('rule')!.content = 'edit';
  expect(block.content).not.toBe('edit');
});

test('an unused per-type policy still validates its counts', () => {
  const pack = context();
  const block = new Block({type:'code', id:'test', content:'run()'});
  pack.add(block);
  const wire = pack.toJSON();
  wire.policies = {compaction:{per_type_limits:{conversation:{hot_window:-1}}}};
  expect(() => TokenPak.fromJSON(wire).compile()).toThrow(/hot_window/);
});

test('a compiled prompt remains stable across edits to inputs and exports', () => {
  const pack = context();
  pack.metadata.tags = ['draft'];
  const raw = pack.toJSON();
  raw.blocks[0].provenance = {source_id: 'test.py'};
  raw.state = {resumable: true, step_index: 1};
  raw.policies = {compaction: {mode: 'balanced', per_type_limits: {code: {hot_window: 1}}}};
  const read = CompiledPack.fromObject(raw);
  const editable = TokenPak.fromJSON(raw);
  const result = editable.compile({strict:true});
  const snapshot = result.toWire();
  const prompt = result.toPrompt();
  const original = read.toWire();
  for (const edit of [raw, result.toJSON(), read.toJSON()]) {
    edit.metadata.tags!.push('edited');
    edit.blocks[0].content = 'changed';
    edit.blocks[0].provenance!.source_id = 'edit.py';
    (edit.state as {step_index: number}).step_index++;
    (edit.policies!.compaction as any).per_type_limits.code.hot_window++;
  }
  expect(editable.compile({strict:true}).toWire()).toBe(snapshot);
  editable.metadata.tags!.push('later');
  editable.policy!.perTypeLimits!.code.hot_window = 5;
  expect(result.toWire()).toBe(snapshot);
  expect(result.toPrompt()).toBe(prompt);
  expect(read.toWire()).toBe(original);
});

test.each(['a\n  ', ' \t ', '\u00a0', '  def f():\n    return "🍓"\n', '', 'a b c d e', '漢字 '.repeat(20)])(
  'the meter charges exact headers, source whitespace and words for %j', (source) => {
    const pack = new TokenPak({id:'preserve'})
      .add({type:'code', id:'src', content:source, priority:'critical'});
    const output = pack.compile();
    const size = estimateTokens(output.toPrompt());
    expect(output.toPrompt({includeMetadata:false})).toBe('## [CODE] src\n' + source);
    expect(pack.compile({maxPromptTokens:size}).promptTokens).toBe(size);
    expect(() => pack.compile({maxPromptTokens:size-1})).toThrow(/maxPromptTokens/);
  });
