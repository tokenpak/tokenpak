/** Test the request handler entirely in memory with Node's Fetch API. */
import assert from 'node:assert/strict';
import handler from './vercel-edge.js';

async function preview(body) {
  return handler(new Request('https://example.invalid/preview', { method: 'POST', body }));
}

const question = 'Why does the empty cart fail?';
const response = await preview(JSON.stringify({
  userQuestion: question,
  messages: [
    {role: 'assistant', content: 'stale '.repeat(4000)},
    {role: 'user', content: 'Keep refunds working.'},
  ],
}));
assert.equal(response.status, 200);
const result = await response.json();
assert.equal(result.dropped, 1);
assert.ok(result.estimatedPromptTokens <= 4000);
assert.equal(result.messages[0].role, 'user');
assert.equal(result.messages[0].content.split(question).length, 2);
assert.match(result.messages[0].content, /Keep refunds/);
assert.equal((await preview('invalid')).status, 400);
assert.equal((await preview('{}')).status, 400);
assert.equal((await preview(JSON.stringify({ userQuestion: 'x'.repeat(18000) }))).status, 422);
assert.equal((await handler(new Request('https://example.invalid/preview'))).status, 405);
console.log('Context preview passed', result.estimatedPromptTokens, 'estimated tokens');
