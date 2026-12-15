# Build a prompt in JavaScript

Use this library to decide which files, tests and logs fit before calling a model. It runs locally in Node.js or a modern browser and has no runtime dependencies.

## Try the prompt lab

This package is source-only and is not published to npm. Run these commands from the repository root.

Clean builds and tests used Windows 11 Home build 26300 with Node.js 18.20.8 / npm 9.9.4, Node.js 20.18.0 / npm 10.9.0, Node.js 22.18.0 / npm 10.9.3 and Node.js 24.18.0 / npm 11.16.0. The offline browser checks used Chromium 145, Firefox 146 and WebKit 26.

```bash
cd packages/tokenpak-js
npm ci
npm run build
node examples/node-basic.js
node examples/check-edge.js
npm test -- --runInBand
```

Open **`dist/playground.html`** directly in a browser. Select the empty cart or retry-loop example, edit a block and lower the budget. Mark the test as required. When the required blocks no longer fit, the lab shows the estimated minimum. Copy the prompt or save a validated JSON pack. The page embeds the same compiled SDK and uses no service.

## Keep the failing test

Run this as a module in `packages/tokenpak-js`. The result contains the test and instruction. The log is too large for the allowance.

```js
import { TokenPak, CompiledPack, validate } from './dist/index.mjs';

const pack = new TokenPak({ metadata: { task: 'Fix empty carts', source: 'editor' } });
pack.add({
  id: 'task', type: 'instructions', priority: 'critical',
  content: 'Keep refunds working.',
});
pack.add({
  id: 'test_cart.py', type: 'code', priority: 'critical',
  content: 'assert subtotal([]) == 0',
});
pack.add({
  id: 'build.log', type: 'evidence', priority: 'low',
  content: 'waiting for fixture\n'.repeat(80),
});

const result = pack.compile({ strict: true, maxPromptTokens: 96 });
const wire = result.toWire();
const restored = CompiledPack.fromWire(wire);
if (!validate(restored.toJSON()).valid || !restored.toPrompt().includes('subtotal')) {
  throw new Error('Missing the reproduction');
}
console.log(restored.toPrompt(), result.promptTokens, result.report);
```

Use `require('./dist/index.js')` for CommonJS and `./dist/browser.mjs` for browser modules. The build includes TypeScript declarations. For cost forecasts, reroute decisions and HTTP 402 errors see the [TypeScript proxy client](../../sdk/README.md). Both private package manifests use the name `tokenpak`. Import their built paths separately when using both in one project.

## Choose an allowance

| Setting | What it covers |
| --- | --- |
| `new TokenPak({ budget: 500 })` | Sum of content token counts, using a policy’s explicit cap when supplied |
| `policy.budget.total` and `reserve_for_output` | Context window less the reserved answer. `policy.maxTokens` can tighten this limit |
| `compile({ maxPromptTokens: 500 })` | Complete default prompt including task, source, headings and separators |
| `compile({ strict: true })` | Validate the result and fail when protected blocks violate a content or policy limit |

`maxPromptTokens` refuses a prompt that cannot fit even when strict mode is off. Without strict mode, a content-only limit can be exceeded by protected blocks. Check `report.overBudgetBy` and `report.violations`. Provider wrappers, tools, extra messages and the answer require their own space.

The estimator takes the greater of two rounded-up values, UTF-16 code units divided by four and words multiplied by 1.3. Explicit block counts determine content budgets. After editing `block.content`, call `block.recount()` or set `block.tokens` from your tokenizer. The full prompt check always measures the rendered text. Verify actual usage with your provider.

## Decide what can be dropped

| Mode | Eligible priorities in removal order |
| --- | --- |
| `lossless` | `internal` |
| `balanced` (default) | `internal`, `low` |
| `aggressive` | `internal`, `low`, `medium` |
| `semantic` | `internal`, `low`, `medium`, using the supplied `quality` to break ties within a tier |

`high` and `critical` stay protected. Within one priority, `priorityOrder` can favor specific block types. With `semantic`, set `quality` to a relevance score from 0 to 1 for every retrieved block. Lower scores go first after type preferences. The default score is 1. The SDK makes no embedding or model call. Longer blocks go first when scores tie or scoring is off, then earlier input positions. Selection retains source order. The prompt groups blocks by priority.

```js
import { TokenPak, Policy } from './dist/index.mjs';

const policy = new Policy({
  mode: 'aggressive',
  maxTokens: 400,
  budget: { total: 512, reserve_for_output: 160, per_block_max: 100 },
  priorityOrder: ['code', 'evidence'],
  perTypeLimits: { conversation: { max_tokens: 96, hot_window: 1 } },
});
const pack = new TokenPak({ policy });
pack.add({ type: 'conversation', id: 'last', content: 'Keep refunds working.' });
console.log(pack.budget, pack.compile({ strict: true }).report);
```

This leaves 352 content tokens. `hot_window` protects the newest blocks of a type. `per_block_max` can truncate eligible text within the count, including the omission marker. When the marker would take more than a quarter of the allowance, check the `compacted` flag instead. Excerpts that cannot retain a nonblank character are dropped. Keep exact code and tests protected.

For example, the larger code example below stays because the retriever scored it higher.

```js
import { TokenPak } from './dist/index.mjs';

const hits = new TokenPak({ policy: { mode: 'semantic', maxTokens: 8 } });
hits.add({ type: 'code', id: 'cart', content: 'assert subtotal([]) == 0', quality: 0.95 });
hits.add({ type: 'code', id: 'other', content: 'unrelated note', quality: 0.1 });
const selected = hits.compile({ strict: true }).toJSON().blocks;
if (selected.length !== 1 || selected[0].id !== 'cart') throw new Error('Unexpected selection');
```

## Hand off the result

- `toPrompt()` returns model input text. Use a user message for material supplied by users or external documents.
- `toJSON()` returns a detached editable object. `toWire()` and `toWirePretty()` return compact or indented JSON. The local decision report stays outside the wire.
- `CompiledPack.fromWire` validates the received snapshot. `TokenPak.fromWire` creates an editable pack that reapplies its policy on the next compilation. `TokenPak.merge` copies blocks into a new pack using the options you provide. Use unique block IDs.
- `validate(value)` returns `valid` and field-level `errors` against the bundled [v1.0 schema](../../schemas/tokenpak-v1.0.json). To validate a JSON string, parse it first.
- [The edge example](examples/vercel-edge.js) accepts a Fetch request and returns a prepared user message. It makes no model call. [The Node example](examples/node-basic.js) checks the round trip.

Licensed under [Apache-2.0](../../LICENSE).
