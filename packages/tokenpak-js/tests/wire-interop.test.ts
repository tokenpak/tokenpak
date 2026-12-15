import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { validate } from '../src';

const cases = JSON.parse(readFileSync(resolve(__dirname, '../../../tests/sdk/wire_cases.json'), 'utf8'));

test('accepts the reference coding pack', () => {
  expect(validate(cases.valid)).toEqual({valid: true, errors: []});
});

test.each(cases.invalid as [string, unknown][])('rejects malformed %s', (path, invalid) => {
  const pack = structuredClone(cases.valid);
  const parts = path.split('.');
  const name = parts.pop()!;
  let parent = pack;
  for (const key of parts) parent = parent[key];
  parent[name] = invalid;
  const result = validate(pack);
  expect(result.valid).toBe(false);
  expect(result.errors.some((error) => error.path.startsWith(path.split('.')[0]))).toBe(true);
});

test.each([NaN, Infinity, 10n, undefined, '\ud800'])('rejects invalid JSON parameters %s', (value) => {
  const pack = structuredClone(cases.valid);
  pack.capabilities.tools[0].parameters.example = value;
  expect(validate(pack).valid).toBe(false);
});

test('reports a cycle without throwing during serialization', () => {
  const pack = structuredClone(cases.valid);
  pack.capabilities.tools[0].parameters.example = pack;
  expect(validate(pack).valid).toBe(false);
});
