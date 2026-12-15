/**
 * schema.ts — TokenPak Schema Validation
 *
 * Lightweight schema validation without external dependencies.
 * Validates packs against the TokenPak v1.0 schema rules.
 */

import type { WireObject } from './compiled';
import data from './wire-rules';

export interface ValidationError {
  path: string;
  message: string;
}

export interface ValidationResult {
  valid: boolean;
  errors: ValidationError[];
}

// Only the keywords in the bundled v1.0 schema are needed. Never fetch
// schemas or resolve caller-supplied references at runtime.
interface Rule {
  $ref?: string;
  type?: string;
  required?: string[];
  properties?: Record<string, Rule>;
  additionalProperties?: boolean | Rule;
  items?: Rule;
  uniqueItems?: boolean;
  minItems?: number;
  maxItems?: number;
  enum?: string[];
  pattern?: string;
  format?: string;
  minLength?: number;
  maxLength?: number;
  minimum?: number;
  maximum?: number;
}

const schema: Rule = data;
const definitions: Record<string, Rule> = data.definitions;
const patterns = new Map<string, RegExp>();
const own = (obj: object, key: string) => Object.prototype.hasOwnProperty.call(obj, key);
const isObject = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === 'object' && Object.prototype.toString.call(v) === '[object Object]';

// Tool parameter schemas can carry arbitrary nested JSON, including shared
// references. Only ancestors of the current value indicate a cycle.
function jsonValue(value: unknown, ancestors = new Set<object>()): boolean {
  if (value === null || typeof value === 'boolean') return true;
  if (typeof value === 'string') return !/[\uD800-\uDFFF]/u.test(value);
  if (typeof value === 'number') return Number.isFinite(value);
  if (!Array.isArray(value) && !isObject(value)) return false;
  if (ancestors.has(value)) return false;
  ancestors.add(value);
  const valid = Array.isArray(value)
    ? value.every((item) => jsonValue(item, ancestors))
    : Object.entries(value).every(([k, v]) => jsonValue(k) && jsonValue(v, ancestors));
  ancestors.delete(value);
  return valid;
}

function validDateTime(text: string): boolean {
  const m = /^(\d{4})-(\d\d)-(\d\d)T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/i.exec(text);
  if (!m || !Number.isFinite(Date.parse(text))) return false;
  const days = new Date(Date.UTC(Number(m[1]), Number(m[2]), 0)).getUTCDate();
  return Number(m[3]) >= 1 && Number(m[3]) <= days;
}

/** Collect field paths instead of throwing partway through a malformed pack. */
export function validate(wire: unknown): ValidationResult {
  const errors: ValidationError[] = [];
  const fail = (path: string, message: string) => { errors.push({path, message}); };
  function check(value: unknown, rule: Rule, path: string): void {
    if (rule.$ref) rule = definitions[rule.$ref.slice('#/definitions/'.length)];
    switch (rule.type) {
      case 'object': {
        if (!isObject(value)) return fail(path, 'Expected an object');
        const child = (key: string) => path ? path + '.' + key : key;
        for (const name of rule.required ?? []) {
          if (!own(value, name)) fail(child(name), 'Required field is missing');
        }
        for (const key of Object.keys(value)) {
          if (!jsonValue(key)) fail(path, 'Invalid Unicode in key');
          if (rule.properties && own(rule.properties, key)) {
            check(value[key], rule.properties[key], child(key));
          } else if (rule.additionalProperties === false) {
            fail(child(key), 'Unknown field');
          } else if (typeof rule.additionalProperties === 'object') {
            check(value[key], rule.additionalProperties, child(key));
          } else if (!jsonValue(value[key])) {
            fail(child(key), 'Expected a JSON value');
          }
        }
        break;
      }
      case 'array': {
        if (!Array.isArray(value)) return fail(path, 'Expected an array');
        if (value.length < (rule.minItems ?? 0) || value.length > (rule.maxItems ?? Infinity)) {
          fail(path, 'Invalid item count');
        }
        if (rule.uniqueItems && new Set(value).size !== value.length) {
          fail(path, 'Duplicate values');
        }
        if (rule.items) {
          for (let i = 0; i < value.length; ++i) check(value[i], rule.items, path + '[' + i + ']');
        }
        break;
      }
      case 'string': {
        if (typeof value !== 'string') return fail(path, 'Expected a string');
        if ((path === 'metadata.task' || path === 'metadata.source') && !value.trim()) {
          fail(path, 'Expected non-empty text');
        }
        if (/[\uD800-\uDFFF]/u.test(value)) fail(path, 'Invalid Unicode');
        if (rule.enum && !rule.enum.includes(value)) fail(path, 'Unknown value');
        if (rule.minLength || rule.maxLength) {
          const length = Array.from(value).length;
          if (length < (rule.minLength ?? 0) || length > (rule.maxLength ?? Infinity)) {
            fail(path, 'Invalid length');
          }
        }
        if (rule.pattern) {
          let re = patterns.get(rule.pattern);
          if (!re) { re = new RegExp(rule.pattern); patterns.set(rule.pattern, re); }
          if (!re.test(value)) fail(path, 'Invalid format');
        }
        if (rule.format === 'date-time' && !validDateTime(value)) fail(path, 'Invalid date-time');
        if (rule.format === 'uri') {
          try {
            if (/\s/.test(value)) throw new Error();
            new URL(value);
          } catch { fail(path, 'Invalid URI'); }
        }
        break;
      }
      case 'integer':
      case 'number':
        if (typeof value !== 'number' || !Number.isFinite(value) ||
            (rule.type === 'integer' && !Number.isSafeInteger(value)) ||
            value < (rule.minimum ?? -Infinity) || value > (rule.maximum ?? Infinity)) {
          fail(path, 'Invalid ' + rule.type);
        }
        break;
      case 'boolean':
        if (typeof value !== 'boolean') fail(path, 'Expected a boolean');
        break;
    }
  }

  check(wire, schema, '');
  if (isObject(wire) && Array.isArray(wire.blocks)) {
    const seen = new Set<string>();
    for (const b of wire.blocks) {
      if (!isObject(b) || typeof b.id !== 'string') continue;
      if (seen.has(b.id)) fail('blocks', 'Duplicate block id: ' + b.id);
      seen.add(b.id);
    }
  }
  return {valid: errors.length === 0, errors};
}

export function assertWire(wire: unknown): asserts wire is WireObject {
  const {errors} = validate(wire);
  if (errors.length) {
    const {path, message} = errors[0];
    throw new TypeError((path || 'pack') + ': ' + message);
  }
}
