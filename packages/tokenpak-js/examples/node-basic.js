/** From packages/tokenpak-js run npm run build and then node examples/node-basic.js. */
import assert from 'node:assert/strict';
import { CompiledPack, TokenPak, validate } from '../dist/index.mjs';

const pack = new TokenPak({ metadata: { task: 'Fix empty carts', source: 'editor' } });
pack.add({ type: 'instructions', id: 'task', priority: 'critical', content: 'Keep refunds working.' });
pack.add({ type: 'code', id: 'test_cart.py', priority: 'critical', content: 'assert subtotal([]) == 0' });
pack.add({ type: 'evidence', id: 'build.log', priority: 'low', content: 'waiting for fixture\n'.repeat(80) });

const result = pack.compile({ strict: true, maxPromptTokens: 96 });
assert.ok(result.promptTokens <= 96);
assert.equal(result.report.blocksDropped, 1);
assert.ok(validate(result.toJSON()).valid);

const restored = CompiledPack.fromWire(result.toWire());
assert.equal(restored.toPrompt(), result.toPrompt());
assert.match(restored.toPrompt(), /assert subtotal/);
console.log(restored.toPrompt());
console.log({ promptTokens: result.promptTokens, content: result.report });
